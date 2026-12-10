#!/usr/bin/env python3
"""Auto-trader for the Trade Desk: acts on the verification agent's flags in your Alpaca account.

THIS PLACES REAL ORDERS when ALPACA_PAPER is false. It does nothing unless you switch it on.

Kill switch: the AUTOTRADE repository variable (or secret).
  off        (default, also when unset or anything unrecognised)  no orders at all
  sell-only  no new buys; exits below still run
  sell-all   (also "no", "stop", "close") no buys, cancel every open order and sell EVERY position in
             the account at the next run while the market is open, so it is all cash to withdraw
  on         buys and exits

Level 0 master switch: the weekly time machine (backtest.py) replays the last ~6 months with these
rules. If it would have lost money, or there is no valid result, no new buys (exits still run).

Buying (only while the US market is open):
  * only stocks the agent marks "buy": 4 or 5 of 5 green, time machine and data-is-real green,
    nothing red, and that you don't already hold
  * only operating companies (funds/ETFs skipped unless AUTOTRADE_ALLOW_ETF=true)
  * LOOP: each buy uses AUTOTRADE_SLOT_PCT (8.33%) of the cash available at that moment, then the
    next buy-ready stock gets 8.33% of what is left, and so on (cash only, never margin), until no
    stock is buy-ready, the order would be under AUTOTRADE_MIN_ORDER ($5), or AUTOTRADE_MAX_POSITIONS
    (12) are held. $1,000 -> $83.30, $76.36, $70.00, ... up to 12 stocks.
  * never buys back a stock it sold today
  * no buys on a day the account is down AUTOTRADE_DAILY_LOSS_PCT (default 5%) or more
  * no buys in the last AUTOTRADE_NO_BUY_MINUTES (default 60 with same-day selling, else 30) before the close

Exits (only on positions the auto-trader bought itself; your manual positions are never touched):
  * 2 or fewer of 5 green, or the stock's time machine turns red -> sell all
  * 3 of 5 green               -> sell half, once (not again within 3 days)
  * SELL LINE = 5% below the highest price since buying, never below 5% under the buy price
    (bought 100 -> line 95; rises to 200 -> line 190). Price at or under the line -> sell all.
    EVENING: in the last AUTOTRADE_FLATTEN_MINUTES (30) before the close, every position up less than
    AUTOTRADE_KEEP_OVERNIGHT_PCT (5%) from its buy price is sold; positions up 5%+ stay overnight
    and keep their sell line. No buys in the last 60 minutes. A position that closed under +5% but
    is still held at the next open (missed evening run) is sold at once. Take-profit is off.
  * The sell line is also kept as a REAL stop order at Alpaca: right after a
    buy fills, a sell-stop is placed on the line and raised every run as the price climbs, so Alpaca's own
    servers sell within seconds instead of waiting for the next GitHub run. Alpaca only accepts
    these as day orders for fractional shares, so they are renewed at the first run each day.
  * bad day: down BAD_DAY_PCT (3%) today and not 5 of 5 green -> sell all
  * up   TAKE_PROFIT_PCT -> sell all (off by default)
  * exits run the same day; on a live account under $25,000 that has used its 3 day trades,
    same-day exits wait (Alpaca's pattern-day-trader rule would reject them)

Every order is written to a trade journal (journal.json) with everything known at the moment
it was placed; journal_report.py turns that into Excel and PDF.

Usage: python3 autotrader.py OUT.json --agent agent.json [--previous URL_OR_PATH]
           [--journal journal.json --journal-previous URL_OR_PATH]
"""
import argparse
import datetime as dt
import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

KEY = os.environ.get("ALPACA_API_KEY", "").strip()
SECRET = os.environ.get("ALPACA_SECRET_KEY", "").strip()
PAPER = os.environ.get("ALPACA_PAPER", "true").strip().lower() != "false"
TRADE = "https://paper-api.alpaca.markets" if PAPER else "https://api.alpaca.markets"

MODE = os.environ.get("AUTOTRADE", "off").strip().lower()
MODE = {"no": "sell-all", "stop": "sell-all", "close": "sell-all", "sell-all": "sell-all"}.get(MODE, MODE)
MODE = MODE if MODE in ("on", "sell-only", "sell-all") else "off"
SLOTS = max(1, int(os.environ.get("AUTOTRADE_SLOTS", "12") or 12))
STOP_LOSS_PCT = float(os.environ.get("AUTOTRADE_STOP_LOSS_PCT", "5") or 5)
TRAIL_ARM_PCT = float(os.environ.get("AUTOTRADE_TRAIL_ARM_PCT", "1") or 0)   # once up this much, the tight peak line applies
TRAIL_PCT = float(os.environ.get("AUTOTRADE_TRAIL_PCT", "5") or 5)
BAD_DAY_PCT = float(os.environ.get("AUTOTRADE_BAD_DAY_PCT", "3") or 3)
PEAKS = {}            # best price seen per owned symbol (trailing stop); loaded/saved via --state
GROUPS = {}           # risk group per owned symbol, this run
TAKE_PROFIT_PCT = float(os.environ.get("AUTOTRADE_TAKE_PROFIT_PCT", "0") or 0)   # 0 = off: let winners run
FLATTEN = os.environ.get("AUTOTRADE_FLATTEN", "true").strip().lower() != "false"   # sell everything before the close
FLATTEN_MINUTES = float(os.environ.get("AUTOTRADE_FLATTEN_MINUTES", "30") or 30)
KEEP_OVERNIGHT_PCT = float(os.environ.get("AUTOTRADE_KEEP_OVERNIGHT_PCT", "5") or 5)   # evening: keep only positions up this much
SLOT_PCT = float(os.environ.get("AUTOTRADE_SLOT_PCT", "8.33") or 8.33)                    # each buy = this % of ...
# ... the whole account (equity: 12 equal slots of 8.33% use all the money) or of the cash still left (cash)
# split (default): each run the free cash is split into AUTOTRADE_SLOTS (12) equal parts of SLOT_PCT, one per new
# stock, so the money from one sale buys 12 new companies; account: SLOT_PCT of the whole account per stock;
# cash: SLOT_PCT of the cash still left, again and again
SLOT_OF = {"cash": "cash", "account": "account"}.get(os.environ.get("AUTOTRADE_SLOT_OF", "account").strip().lower(), "split")
MAX_POSITIONS = max(1, int(os.environ.get("AUTOTRADE_MAX_POSITIONS", "12") or 12))
MIN_ORDER = float(os.environ.get("AUTOTRADE_MIN_ORDER", "5") or 5)
BUY_MIN_GREENS = int(os.environ.get("AUTOTRADE_BUY_MIN_GREENS", "4") or 4)        # 5 = buy only 5/5 green
DAILY_LOSS_PCT = float(os.environ.get("AUTOTRADE_DAILY_LOSS_PCT", "5") or 5)
# Daily target: once the account is up this much today, sell everything and buy nothing more until tomorrow (0 = off)
DAILY_TARGET_PCT = float(os.environ.get("AUTOTRADE_DAILY_TARGET_PCT", "20") or 0)
NO_BUY_MINUTES = float(os.environ.get("AUTOTRADE_NO_BUY_MINUTES", "60" if FLATTEN else "30") or 30)
ALLOW_ETF = os.environ.get("AUTOTRADE_ALLOW_ETF", "false").strip().lower() == "true"
# Safety switch (the time machine master switch): on = buy only when the 6-month replay made money,
# off = buy without it, auto (default) = off on a paper account, on for real money.
SAFETY_SETTING = os.environ.get("AUTOTRADE_SAFETY_SWITCH", "auto").strip().lower()
SAFETY_ON = SAFETY_SETTING == "on" or (SAFETY_SETTING not in ("on", "off") and not PAPER)
MAX_AGENT_AGE_MIN = 30
TAG = "tdagent-"
STOP_TAG = TAG + "stop-"
WD_RULES = {"line": ("sell line (watchdog)", "price reached its sell line"),
            "signal": ("2 or fewer green (watchdog)", "high risk and the checks say sell"),
            "evening": (f"evening under {KEEP_OVERNIGHT_PCT:g}% (watchdog)", f"evening rule, under +{KEEP_OVERNIGHT_PCT:g}% before the close"),
            "tp": ("take profit (watchdog)", "price reached the take-profit target"),
            "time": ("scalp time limit (watchdog)", "scalp position reached its time limit"),
            "overnight": ("overnight catch-up (watchdog)", f"held overnight under +{KEEP_OVERNIGHT_PCT:g}%, sold at the open")}
FUND_WORDS = re.compile(r"\b(ETF|ETN|FUND|TRUST|ISHARES|SPDR|PROSHARES|DIREXION|VANGUARD|INVESCO QQQ|SELECT SECTOR|ULTRA|INVERSE|2X|3X|LEVERAGED)\b", re.I)


def call(method, path, params=None, body=None):
    url = TRADE + path + ("?" + urllib.parse.urlencode(params) if params else "")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "APCA-API-KEY-ID": KEY, "APCA-API-SECRET-KEY": SECRET,
        "Accept": "application/json", "Content-Type": "application/json"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read().decode()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 2:
                time.sleep(3 + attempt * 3)
                continue
            msg = e.read().decode()[:300]
            raise RuntimeError(f"{method} {path} -> HTTP {e.code}: {msg}")


def num(x, d=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return d


def load(src):
    if not src:
        return {}
    try:
        if src.startswith("http"):
            with urllib.request.urlopen(src, timeout=20) as r:
                return json.loads(r.read().decode())
        with open(src) as f:
            return json.load(f)
    except Exception:
        return {}


def et_today():
    # US Eastern date without tz database: UTC-4 (EDT) / UTC-5 (EST); a few hours' error near midnight is harmless here
    now = dt.datetime.now(dt.timezone.utc)
    return (now - dt.timedelta(hours=4)).date().isoformat()


JOURNAL = []          # new journal entries made this run


def iso_utc(x):
    return dt.datetime.fromisoformat(x.replace("Z", "+00:00")) if x else None


def refresh_journal(entries):
    """Fill in fills for orders that weren't final last time (read-only)."""
    final = {"filled", "canceled", "expired", "rejected", "replaced", "done_for_day"}
    for e in entries:
        if not e.get("order_id"):
            continue
        if e.get("status") in final and (e.get("status") != "filled" or e.get("filled_at_utc")):
            continue
        try:
            o = call("GET", f"/v2/orders/{e['order_id']}")
        except Exception:
            continue
        e.update(status=o.get("status"), submitted_at_utc=o.get("submitted_at") or e.get("submitted_at_utc"),
                 filled_at_utc=o.get("filled_at"), filled_qty=num(o.get("filled_qty")) or None,
                 filled_avg_price=num(o.get("filled_avg_price")) or None)
        if e.get("filled_qty") and e.get("filled_avg_price"):
            e["filled_value"] = round(e["filled_qty"] * e["filled_avg_price"], 2)
    return entries


def fetch_orders(days):
    """All orders of the last `days` days, newest first (pages of 500; stop orders add many)."""
    after = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    out, until = [], None
    for _ in range(12):
        p = {"status": "all", "limit": 500, "direction": "desc", "after": after}
        if until:
            p["until"] = until
        page = call("GET", "/v2/orders", p)
        out += [o for o in page if o.get("id") not in {x.get("id") for x in out[-500:]}]
        if len(page) < 500:
            break
        until = page[-1].get("submitted_at")
    return out


LINE_PCT = {"safe": float(os.environ.get("AUTOTRADE_LINE_SAFE_PCT", "5") or 5),
            "low": float(os.environ.get("AUTOTRADE_LINE_LOW_PCT", "5") or 5),
            "high": float(os.environ.get("AUTOTRADE_LINE_HIGH_PCT", "5") or 5)}
# Don't buy back a stock within this many days of selling it (stops buy/sell/buy churn on the same names)
REBUY_COOLDOWN_DAYS = float(os.environ.get("AUTOTRADE_REBUY_COOLDOWN_DAYS", "3") or 0)

# ---- STYLE: swing (default, hold for days) or scalp (minutes, small targets, bigger trades after wins)
# AUTOTRADE_STYLE=scalp: same stock picks, cash only (no margin), but
#   * take profit at +AUTOTRADE_SCALP_TP_PCT (1%), stop at -AUTOTRADE_SCALP_SL_PCT (0.7%), trailing once up
#   * sell after AUTOTRADE_SCALP_MAX_HOLD_MIN (60) minutes whatever the result; everything sold before the close
#   * a stock may be bought again AUTOTRADE_SCALP_COOLDOWN_MIN (30) minutes after it was sold
#   * WIN STREAK: each win in a row makes the next trade AUTOTRADE_STREAK_STEP_PCT (25%) bigger, up to
#     AUTOTRADE_STREAK_MAX_MULT (2x) the normal slot; any loss resets it to normal
#   * AUTOTRADE_SCALP_MAX_LOSSES (3) losses in a row today -> no more buys until tomorrow
#   * the weekly time machine uses daily prices and can't replay minute trades, so it doesn't gate scalp buys;
#     the losing-streak pause and the daily loss limit do instead
STYLE = "scalp" if os.environ.get("AUTOTRADE_STYLE", "swing").strip().lower() == "scalp" else "swing"
SCALP = STYLE == "scalp"
SCALP_TP_PCT = float(os.environ.get("AUTOTRADE_SCALP_TP_PCT", "1") or 1)
SCALP_SL_PCT = float(os.environ.get("AUTOTRADE_SCALP_SL_PCT", "0.7") or 0.7)
SCALP_MAX_HOLD_MIN = float(os.environ.get("AUTOTRADE_SCALP_MAX_HOLD_MIN", "60") or 0)
SCALP_COOLDOWN_MIN = float(os.environ.get("AUTOTRADE_SCALP_COOLDOWN_MIN", "30") or 0)
SCALP_MAX_LOSSES = int(os.environ.get("AUTOTRADE_SCALP_MAX_LOSSES", "3") or 0)
STREAK_STEP_PCT = float(os.environ.get("AUTOTRADE_STREAK_STEP_PCT", "25") or 0)
STREAK_MAX_MULT = max(1.0, float(os.environ.get("AUTOTRADE_STREAK_MAX_MULT", "2") or 1))

# ---- ADAPTIVE (scalp style only; AUTOTRADE_ADAPTIVE=off turns all three off)
# 1. Each stock gets its own target and stop from its typical hourly move (median high-low range of its
#    regular-hours 1-hour bars over the last week): target = AUTOTRADE_SCALP_TP_MULT x move (1.0),
#    stop = AUTOTRADE_SCALP_SL_MULT x move (1.0), kept between 0.4-3% and 0.3-2%. Stocks that move less than
#    AUTOTRADE_SCALP_MIN_MOVE_PCT (0.5%) an hour aren't scalped: the target can't beat the costs.
# 2. The bot picks its own style: if the last AUTOTRADE_ADAPT_TRADES (20) scalp trades lost money overall it
#    trades swing (hold for days) instead. It retries scalp once no scalp trade has happened for
#    AUTOTRADE_ADAPT_RETRY_DAYS (4) days, judging only the trades made after that break.
# 3. No scalp buys in the first AUTOTRADE_SCALP_SKIP_OPEN_MIN (30) minutes after the open or the last
#    60 minutes before the close (the open swings most, and the close forces every sale).
ADAPTIVE = os.environ.get("AUTOTRADE_ADAPTIVE", "on").strip().lower() != "off"
SCALP_TP_MULT = float(os.environ.get("AUTOTRADE_SCALP_TP_MULT", "1") or 1)
SCALP_SL_MULT = float(os.environ.get("AUTOTRADE_SCALP_SL_MULT", "1") or 1)
SCALP_MIN_MOVE_PCT = float(os.environ.get("AUTOTRADE_SCALP_MIN_MOVE_PCT", "0.5") or 0)
ADAPT_TRADES = max(1, int(os.environ.get("AUTOTRADE_ADAPT_TRADES", "20") or 20))
ADAPT_RETRY_DAYS = float(os.environ.get("AUTOTRADE_ADAPT_RETRY_DAYS", "4") or 4)
SCALP_SKIP_OPEN_MIN = float(os.environ.get("AUTOTRADE_SCALP_SKIP_OPEN_MIN", "30") or 0)
CONFIG_STYLE = STYLE
DATA = "https://data.alpaca.markets"
MOVES = {}            # symbol -> typical hourly move in %, this run
MOVES_AT = {}         # symbol -> when it was measured
_BASE = dict(STOP_LOSS_PCT=STOP_LOSS_PCT, TRAIL_PCT=TRAIL_PCT, TRAIL_ARM_PCT=TRAIL_ARM_PCT, LINE_PCT=dict(LINE_PCT),
             TAKE_PROFIT_PCT=TAKE_PROFIT_PCT, FLATTEN=FLATTEN, KEEP_OVERNIGHT_PCT=KEEP_OVERNIGHT_PCT,
             BAD_DAY_PCT=BAD_DAY_PCT, NO_BUY_MINUTES=NO_BUY_MINUTES)


def apply_style(style):
    """Switch every rule that differs between swing and scalp (used at start-up and by the adaptive switch)."""
    global STYLE, SCALP, STOP_LOSS_PCT, TRAIL_PCT, TRAIL_ARM_PCT, LINE_PCT, TAKE_PROFIT_PCT, FLATTEN
    global KEEP_OVERNIGHT_PCT, BAD_DAY_PCT, NO_BUY_MINUTES
    STYLE, SCALP = style, style == "scalp"
    b = _BASE
    STOP_LOSS_PCT, TRAIL_PCT, TRAIL_ARM_PCT, LINE_PCT = b["STOP_LOSS_PCT"], b["TRAIL_PCT"], b["TRAIL_ARM_PCT"], dict(b["LINE_PCT"])
    TAKE_PROFIT_PCT, FLATTEN, KEEP_OVERNIGHT_PCT = b["TAKE_PROFIT_PCT"], b["FLATTEN"], b["KEEP_OVERNIGHT_PCT"]
    BAD_DAY_PCT, NO_BUY_MINUTES = b["BAD_DAY_PCT"], b["NO_BUY_MINUTES"]
    if SCALP:
        STOP_LOSS_PCT = TRAIL_PCT = SCALP_SL_PCT   # fallback when a stock's own move isn't known
        TRAIL_ARM_PCT = SCALP_SL_PCT / 2          # once up half the stop distance, the line trails the high
        LINE_PCT = {k: SCALP_SL_PCT for k in LINE_PCT}
        TAKE_PROFIT_PCT = SCALP_TP_PCT
        FLATTEN = True
        KEEP_OVERNIGHT_PCT = 1e9                  # nothing is kept overnight
        BAD_DAY_PCT = 1e9                         # the tight stop already covers it
        NO_BUY_MINUTES = max(NO_BUY_MINUTES, 60)


apply_style(STYLE)


def data_get(path, params):
    req = urllib.request.Request(DATA + path + "?" + urllib.parse.urlencode(params), headers={
        "APCA-API-KEY-ID": KEY, "APCA-API-SECRET-KEY": SECRET, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def et_now():
    try:
        from zoneinfo import ZoneInfo
        return dt.datetime.now(ZoneInfo("America/New_York"))
    except Exception:
        return dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=5)


def load_moves(symbols, max_age_min=30):
    """Typical hourly move (%) per stock: median high-low range of regular-hours 1-hour bars, last 7 days."""
    now = dt.datetime.now(dt.timezone.utc)
    need = sorted({s for s in symbols if s and "/" not in s
                   and (s not in MOVES or (now - MOVES_AT[s]).total_seconds() > max_age_min * 60)})
    for i in range(0, len(need), 50):
        batch, ranges, token = need[i:i + 50], {}, None
        try:
            for _ in range(20):
                p = {"symbols": ",".join(batch), "timeframe": "1Hour", "feed": "iex", "limit": 10000,
                     "start": (now - dt.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")}
                if token:
                    p["page_token"] = token
                d = data_get("/v2/stocks/bars", p)
                for sym, bars in (d.get("bars") or {}).items():
                    for b in bars:
                        try:
                            from zoneinfo import ZoneInfo
                            h = iso_utc(b["t"]).astimezone(ZoneInfo("America/New_York")).hour
                        except Exception:
                            h = (iso_utc(b["t"]) - dt.timedelta(hours=5)).hour
                        if 10 <= h <= 15 and num(b.get("o")) > 0:      # regular hours, without the wild first bar
                            ranges.setdefault(sym, []).append((num(b["h"]) - num(b["l"])) / num(b["o"]) * 100)
                token = d.get("next_page_token")
                if not token:
                    break
        except Exception as e:
            print(f"autotrader: hourly bars unavailable ({str(e)[:100]}); fixed scalp levels used")
            continue
        for sym in batch:
            r = sorted(ranges.get(sym, []))[-30:] if ranges.get(sym) else []
            if len(r) >= 5:
                MOVES[sym], MOVES_AT[sym] = r[len(r) // 2], now


def levels(sym):
    """(take-profit %, stop %, hourly move % or None) for a scalp position."""
    m = MOVES.get(sym)
    if not (SCALP and ADAPTIVE and m):
        return TAKE_PROFIT_PCT, None, None
    return (round(min(3.0, max(0.4, m * SCALP_TP_MULT)), 2), round(min(2.0, max(0.3, m * SCALP_SL_MULT)), 2), round(m, 2))


def line_for(sym, entry, peak, group):
    """The sell line for a held stock: its own scalp stop when known, else its risk group's line."""
    tp, sl, _ = levels(sym)
    if sl:
        return stop_line(entry, peak, sl, floor_pct=sl, arm_pct=sl / 2), sl
    return stop_line(entry, peak, LINE_PCT[group]), LINE_PCT[group]


SCALP_MARK = re.compile(r"^" + re.escape(TAG) + r"buy-.+-s\d+$")


def decide_style(orders, now=None):
    """Adaptive style: (style, reason). Scalp round trips are the buys marked -s and the sells that close them."""
    if not (ADAPTIVE and CONFIG_STYLE == "scalp"):
        return CONFIG_STYLE, None
    now = now or dt.datetime.now(dt.timezone.utc)
    fills = sorted((o for o in orders if (o.get("client_order_id") or "").startswith(TAG)
                    and o.get("status") in ("filled", "partially_filled") and o.get("filled_at")),
                   key=lambda o: o["filled_at"])
    lots, res, last_buy = {}, [], {}
    for o in fills:
        q, px, s = num(o.get("filled_qty")), num(o.get("filled_avg_price")), o["symbol"]
        lot = lots.setdefault(s, [0.0, 0.0, False])
        if o.get("side") == "buy":
            last_buy[s] = iso_utc(o["filled_at"])
            lot[0] += q
            lot[1] += q * px
            lot[2] = lot[2] or bool(SCALP_MARK.match(o.get("client_order_id") or ""))
        elif lot[0] > 0:
            avg, take = lot[1] / lot[0], min(q, lot[0])
            if lot[2] and not bug_sell(o, last_buy.get(s)):
                res.append((iso_utc(o["filled_at"]), take * (px - avg)))
            lot[0] -= take
            lot[1] = avg * lot[0]
            if lot[0] <= 1e-9:
                lots[s] = [0.0, 0.0, False]
    if not res:
        return "scalp", "no scalp trades yet"
    if (now - res[-1][0]).days >= ADAPT_RETRY_DAYS:
        return "scalp", f"retrying scalp: no scalp trade for {ADAPT_RETRY_DAYS:g}+ days"
    start = 0
    for i in range(1, len(res)):               # judge only the trades since the last break of RETRY days
        if (res[i][0] - res[i - 1][0]).days >= ADAPT_RETRY_DAYS:
            start = i
    last = res[start:][-ADAPT_TRADES:]
    pnl = sum(x for _, x in last)
    if len(last) >= ADAPT_TRADES and pnl < 0:
        return "swing", f"the last {len(last)} scalp trades lost ${-pnl:,.2f}, so the bot holds for days instead"
    return "scalp", f"last {len(last)} scalp trade(s): {'+' if pnl >= 0 else '-'}${abs(pnl):,.2f}"


def bug_sell(o, last_buy_at):
    """A watchdog time-limit sell before the time limit could be reached: the stale-history bug fixed on
    2026-11-20 (a long-running old watchdog kept doing it). It says nothing about the strategy, so it's left out."""
    cid = o.get("client_order_id") or ""
    if not cid.startswith(TAG + "wd-time-") or not last_buy_at or not o.get("filled_at"):
        return False
    return (iso_utc(o["filled_at"]) - last_buy_at).total_seconds() / 60 < SCALP_MAX_HOLD_MIN - 1


def streaks(orders):
    """(wins in a row, losses in a row today) from the auto-trader's own filled round trips, newest last.
    A sell counts as a win when it filled above the average price of the buys before it."""
    fills = sorted((o for o in orders if (o.get("client_order_id") or "").startswith(TAG)
                    and o.get("status") in ("filled", "partially_filled") and o.get("filled_at")),
                   key=lambda o: o["filled_at"])
    # with the adaptive scalp style only tagged scalp trades count (older/bug-era trades don't trip the pause)
    tagged_only = ADAPTIVE and CONFIG_STYLE == "scalp"
    cost, results, last_buy = {}, [], {}
    for o in fills:
        q, px = num(o.get("filled_qty")), num(o.get("filled_avg_price"))
        s = o["symbol"]
        if o.get("side") == "buy":
            last_buy[s] = iso_utc(o["filled_at"])
            c = cost.get(s, [0.0, 0.0, False])
            cost[s] = [c[0] + q, c[1] + q * px, c[2] or bool(SCALP_MARK.match(o.get("client_order_id") or ""))]
        elif s in cost and cost[s][0] > 0:
            avg = cost[s][1] / cost[s][0]
            if (cost[s][2] or not tagged_only) and not bug_sell(o, last_buy.get(s)):
                results.append((o["filled_at"][:10], px > avg))
            left = max(0.0, cost[s][0] - q)
            cost[s] = [left, avg * left, cost[s][2] if left > 1e-9 else False]
    wins = 0
    for _, won in reversed(results):
        if not won:
            break
        wins += 1
    today, losses = et_today(), 0
    for day, won in reversed(results):
        if won or day != today:
            break
        losses += 1
    return wins, losses
GROUP_LABEL = {"safe": "Safe", "low": "Low risk", "high": "High risk"}


def stop_line(entry, peak=None, pct=None, floor_pct=None, arm_pct=None):
    """The sell line: pct (5% for every group by default) below the highest price since buying,
    never lower than STOP_LOSS_PCT under the buy price. Bought 100, high 200, safe -> 190."""
    pct = TRAIL_PCT if pct is None else pct
    px = entry * (1 - (STOP_LOSS_PCT if floor_pct is None else floor_pct) / 100)
    if peak is None:
        peak = entry
    if peak >= entry * (1 + (TRAIL_ARM_PCT if arm_pct is None else arm_pct) / 100):
        px = max(px, peak * (1 - pct / 100))
    return round(px, 2) if px >= 1 else round(px, 4)


def stop_price(entry, peak=None, pct=None):
    return stop_line(entry, peak, pct)


def risk_group(statuses, price, entry, peak, day_pct, vol_pct):
    """Sort a held stock into safe / low / high risk. statuses: dict check -> status (may be empty).
    Returns (group, reasons)."""
    st = {k: v for k, v in (statuses or {}).items() if v}
    greens = sum(1 for v in st.values() if v == "ok")
    plpc = (price / entry - 1) * 100 if entry else 0
    safe_line = stop_line(entry, peak, LINE_PCT["safe"]) if entry else 0
    cushion = (price / safe_line - 1) * 100 if safe_line else 99
    high = []
    if any(v == "alert" for v in st.values()):
        high.append("a red check: " + ", ".join(k for k, v in st.items() if v == "alert"))
    if st and greens <= 3:
        high.append(f"only {greens} of 5 green")
    if day_pct is not None and day_pct <= -2:
        high.append(f"down {abs(day_pct):.1f}% today")
    if vol_pct is not None and vol_pct >= 4:
        high.append(f"wild swings (±{vol_pct:.1f}% a day)")
    # Being close to the line is shown on the dashboard but doesn't change the group: a tighter line
    # there would sell the stock before its own line is reached.
    if high:
        return "high", high
    if st and greens == 5 and (vol_pct is None or vol_pct < 2.5) and plpc >= 0 and (day_pct is None or day_pct > -1):
        return "safe", [f"5 of 5 green, calm (±{vol_pct:.1f}% a day)" if vol_pct is not None else "5 of 5 green",
                        f"{plpc:+.1f}% from the buy price"]
    why = []
    if st and greens < 5:
        why.append(f"{greens} of 5 green")
    if vol_pct is not None and vol_pct >= 2.5:
        why.append(f"swings ±{vol_pct:.1f}% a day")
    if plpc < 0:
        why.append(f"{plpc:+.1f}% from the buy price")
    if day_pct is not None and day_pct <= -1:
        why.append(f"down {abs(day_pct):.1f}% today")
    return "low", why or ["not every check is clearly green yet"]


def group_inputs(sym, board, detail):
    """Statuses and daily swing for a symbol from the agent's latest results."""
    b, d = board.get(sym) or {}, detail.get(sym) or {}
    ch = d.get("checks") or {}
    st = {"time machine": b.get("history") or (ch.get("history") or {}).get("status"),
          "data": b.get("price_check") or (ch.get("price") or {}).get("status"),
          "organic": b.get("organic") or (ch.get("organic") or {}).get("status"),
          "prediction": b.get("prediction") or (ch.get("prediction") or {}).get("status"),
          "news": b.get("news") or (ch.get("news") or {}).get("status")}
    if st.get("news") == "skip":
        st["news"] = "watch"
    vol = ((ch.get("organic") or {}).get("stats") or {}).get("daily_vol_pct")
    return st, vol


def run(agent, previous, backtest=None):
    now = dt.datetime.now(dt.timezone.utc)
    out = {"generated_at": now.isoformat(timespec="seconds"), "mode": MODE, "paper": PAPER,
           "rules": {"slots": SLOTS, "slot_pct": SLOT_PCT, "stop_loss_pct": STOP_LOSS_PCT,
                     "trail_arm_pct": TRAIL_ARM_PCT, "trail_pct": TRAIL_PCT, "bad_day_pct": BAD_DAY_PCT,
                     "take_profit_pct": TAKE_PROFIT_PCT, "daily_loss_pct": DAILY_LOSS_PCT, "daily_target_pct": DAILY_TARGET_PCT, "allow_etf": ALLOW_ETF,
                     "no_buy_minutes_before_close": NO_BUY_MINUTES,
                     "sell_all_before_close": FLATTEN, "sell_all_minutes_before_close": FLATTEN_MINUTES,
                     "keep_overnight_pct": KEEP_OVERNIGHT_PCT, "buy_pct_of_cash": SLOT_PCT, "slot_of": SLOT_OF, "max_positions": MAX_POSITIONS,
                     "min_order": MIN_ORDER, "line_pct": LINE_PCT, "buy_min_greens": BUY_MIN_GREENS, "style": STYLE,
                     "scalp": {"tp_pct": SCALP_TP_PCT, "sl_pct": SCALP_SL_PCT, "max_hold_min": SCALP_MAX_HOLD_MIN,
                               "cooldown_min": SCALP_COOLDOWN_MIN, "max_losses": SCALP_MAX_LOSSES,
                               "streak_step_pct": STREAK_STEP_PCT, "streak_max_mult": STREAK_MAX_MULT} if SCALP else None},
           "actions": [], "notes": []}
    history = previous.get("history", [])
    if MODE == "off":
        out["notes"].append("Switched off. No orders placed. Set AUTOTRADE to on (or sell-only) to start.")
        out["history"] = history
        return out

    account = call("GET", "/v2/account")
    clock = call("GET", "/v2/clock")
    positions = {p["symbol"]: p for p in call("GET", "/v2/positions")}
    orders = fetch_orders(180)
    style, style_why = decide_style(orders, now)
    apply_style(style)
    out["rules"].update(style=STYLE, configured_style=CONFIG_STYLE, adaptive=ADAPTIVE, take_profit_pct=TAKE_PROFIT_PCT,
                        sell_all_before_close=FLATTEN, line_pct=LINE_PCT, no_buy_minutes_before_close=NO_BUY_MINUTES)
    out["style"] = {"now": STYLE, "configured": CONFIG_STYLE, "why": style_why}
    if style_why:
        out["notes"].append(f"Style: {STYLE.upper()} ({style_why}).")
    equity, cash = num(account.get("equity")), num(account.get("cash"))
    last_equity = num(account.get("last_equity"), equity)
    out["account"] = {"equity": equity, "cash": cash}
    out["market_open"] = bool(clock.get("is_open"))

    if account.get("trading_blocked") or account.get("account_blocked"):
        out["notes"].append("Alpaca reports trading is blocked on this account. Nothing placed.")
        out["history"] = history
        return out
    if not clock.get("is_open"):
        out["notes"].append(f"Market closed. Next open {clock.get('next_open', '?')}. Orders wait until then.")
        if MODE == "sell-all":
            out["notes"].append(f"SELL-ALL is on: {len(positions)} position(s) will be sold when the market opens.")
        out["history"] = history
        return out
    day_pct = (equity / last_equity - 1) * 100 if last_equity else 0
    out["day_pct"] = round(day_pct, 2)
    if DAILY_TARGET_PCT and day_pct >= DAILY_TARGET_PCT and MODE != "off":
        out["notes"].append(f"Daily target reached: the account is up {day_pct:.1f}% today (target +{DAILY_TARGET_PCT:g}%). "
                            "Selling everything and buying nothing more until tomorrow.")
        return sell_everything(out, positions, history, equity, cash, why="Daily target reached")
    if MODE == "sell-all":
        return sell_everything(out, positions, history, equity, cash)
    age = (now - dt.datetime.fromisoformat(agent.get("generated_at", "1970-01-01T00:00:00+00:00"))).total_seconds() / 60
    if agent.get("error") or not agent.get("board") or age > MAX_AGENT_AGE_MIN:
        out["notes"].append("The verification agent's results are missing, failed or stale. No orders this run.")
        out["history"] = history
        return out

    minutes_left = None
    try:
        minutes_left = (iso_utc(clock["next_close"]) - iso_utc(clock["timestamp"])).total_seconds() / 60
    except Exception:
        pass
    closing = minutes_left is not None and minutes_left <= NO_BUY_MINUTES
    flatten_now = FLATTEN and minutes_left is not None and minutes_left <= FLATTEN_MINUTES
    out["minutes_to_close"] = round(minutes_left) if minutes_left is not None else None
    pdt_limited = (not PAPER and equity < 25000 and int(num(account.get("daytrade_count"))) >= 3)

    today = et_today()
    is_stop = lambda o: (o.get("client_order_id") or "").startswith(STOP_TAG)
    mine = [o for o in orders if (o.get("client_order_id") or "").startswith(TAG)]
    owned = {o["symbol"] for o in mine if o.get("side") == "buy" and o.get("status") in ("filled", "partially_filled")}
    owned &= set(positions)
    OPEN = ("new", "accepted", "pending_new", "partially_filled", "held")
    open_syms = {o["symbol"] for o in orders if o.get("status") in OPEN and not is_stop(o)}
    open_stops = {}
    for o in orders:
        if o.get("status") in OPEN and is_stop(o):
            open_stops.setdefault(o["symbol"], []).append(o)
    bought_today = {o["symbol"] for o in mine if o.get("side") == "buy" and (o.get("filled_at") or "")[:10] == today}
    sold_today = {o["symbol"] for o in mine if o.get("side") == "sell" and (o.get("filled_at") or o.get("submitted_at") or "")[:10] == today}
    trimmed_recently = {o["symbol"] for o in mine if o.get("side") == "sell" and o.get("status") == "filled" and not is_stop(o)
                        and (now - dt.datetime.fromisoformat(o["filled_at"].replace("Z", "+00:00"))).days < 3}
    sold_recently = {o["symbol"] for o in mine if o.get("side") == "sell" and o.get("status") == "filled" and o.get("filled_at")
                     and (now - iso_utc(o["filled_at"])).total_seconds()
                     < (SCALP_COOLDOWN_MIN * 60 if SCALP else REBUY_COOLDOWN_DAYS * 86400)}
    bought_at = {}
    for o in mine:
        if o.get("side") == "buy" and o.get("status") in ("filled", "partially_filled") and o.get("filled_at"):
            t = iso_utc(o["filled_at"])
            bought_at[o["symbol"]] = max(bought_at.get(o["symbol"], t), t)
    win_streak, loss_streak = streaks(mine)
    out["streak"] = {"wins_in_a_row": win_streak, "losses_in_a_row_today": loss_streak}

    cols = agent.get("board_columns", [])
    board = {r[cols.index("symbol")]: dict(zip(cols, r)) for r in agent.get("board", [])}
    detail = {d["symbol"]: d for d in agent.get("symbols", [])}
    if SCALP and ADAPTIVE:
        load_moves(set(owned) | {s.get("symbol") for s in agent.get("symbols", []) if s.get("signal") == "buy"})
        out["hourly_moves"] = {k: round(v, 2) for k, v in sorted(MOVES.items())}
    et = et_now()
    since_open = (et.hour * 60 + et.minute) - (9 * 60 + 30)

    def context(sym, side, reason, rule, asset=None):
        d, b, pos = detail.get(sym) or {}, board.get(sym) or {}, positions.get(sym) or {}
        ch = d.get("checks") or {}
        c1, c2, c3, c4 = (ch.get(k) or {} for k in ("price", "organic", "prediction", "news"))
        heads = c4.get("headlines") or []
        return {
            "side": side, "symbol": sym, "reason": reason, "rule": rule, "mode": "paper" if PAPER else "live",
            "company": (asset or {}).get("name") or pos.get("symbol"), "exchange": (asset or {}).get("exchange") or pos.get("exchange"),
            "asset_class": (asset or {}).get("class") or pos.get("asset_class") or "us_equity",
            "fractionable": (asset or {}).get("fractionable"),
            "account_equity_before": equity, "account_cash_before": cash, "slot_pct": SLOT_PCT,
            "price_at_decision": d.get("price") or b.get("price") or num(pos.get("current_price")) or None,
            "move_today_pct": d.get("move_today_pct", b.get("move_today_pct")),
            "agent_run_at": agent.get("generated_at"), "agent_rank": d.get("rank"),
            "greens": d.get("greens", b.get("greens")), "agent_signal": d.get("signal", b.get("signal")),
            "check1_data_status": c1.get("status", b.get("price_check")), "check1_spread_pct": c1.get("spread_pct"), "check1_summary": c1.get("summary"),
            "check2_organic_status": c2.get("status", b.get("organic")), "check2_score": c2.get("score", b.get("organic_score")),
            "check2_flags": "; ".join(f.get("text", "") for f in c2.get("flags") or []) or None,
            "check3_prediction_status": c3.get("status", b.get("prediction")), "check3_call": c3.get("call"),
            "check3_target": c3.get("target"), "check3_low": c3.get("low"), "check3_high": c3.get("high"),
            "check3_due": c3.get("due"), "check3_confidence": c3.get("confidence"),
            "check4_news_status": c4.get("status", b.get("news")), "check4_headlines": c4.get("count"),
            "check4_top_headline": heads[0]["headline"] if heads else None,
            "check5_history_status": (ch.get("history") or {}).get("status", b.get("history")),
            "check5_hit_rate": (ch.get("history") or {}).get("hit_rate", b.get("tm_hit_rate")),
            "check5_signals": (ch.get("history") or {}).get("n", b.get("tm_n")),
            "check5_avg_fwd_pct": (ch.get("history") or {}).get("avg_fwd_pct"),
            "check5_summary": (ch.get("history") or {}).get("summary"),
            "master_switch_return_pct": (backtest or {}).get("total_return_pct"),
            "position_qty_before": num(pos.get("qty")) or None, "position_avg_entry": num(pos.get("avg_entry_price")) or None,
            "position_plpc_before": round(num(pos.get("unrealized_plpc")) * 100, 2) if pos else None,
        }

    def cancel_stops(sym):
        """A stop order reserves the shares; cancel it before selling or replacing it."""
        ids = [o["id"] for o in open_stops.pop(sym, [])]
        for oid in ids:
            try:
                call("DELETE", f"/v2/orders/{oid}")
            except Exception:
                pass
        for oid in ids:
            for _ in range(10):
                try:
                    if call("GET", f"/v2/orders/{oid}").get("status") in ("canceled", "filled", "expired", "rejected"):
                        break
                except Exception:
                    break
                time.sleep(0.5)
        return len(ids)

    def place(sym, side, reason, notional=None, qty=None, rule=None, asset=None):
        if side == "sell":
            cancel_stops(sym)
        body = {"symbol": sym, "side": side, "type": "market", "time_in_force": "day",
                "client_order_id": f"{TAG}{side}-{sym}-{'s' if SCALP and side == 'buy' else ''}{int(time.time()*1000)}"[:48]}
        if notional is not None:
            body["notional"] = f"{notional:.2f}"
        else:
            body["qty"] = f"{qty:.9f}".rstrip("0").rstrip(".")
        act = {"time": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "symbol": sym, "side": side,
               "notional": body.get("notional"), "qty": body.get("qty"), "reason": reason}
        entry = context(sym, side, reason, rule, asset)
        entry.update(client_order_id=body["client_order_id"], order_type="market", time_in_force="day",
                     qty_requested=num(body.get("qty")) or None, notional_requested=num(body.get("notional")) or None,
                     decided_at_utc=act["time"])
        try:
            o = call("POST", "/v2/orders", body=body)
            act.update(status=o.get("status"), order_id=o.get("id"))
            entry.update(order_id=o.get("id"), status=o.get("status"), submitted_at_utc=o.get("submitted_at"),
                         filled_at_utc=o.get("filled_at"), filled_qty=num(o.get("filled_qty")) or None,
                         filled_avg_price=num(o.get("filled_avg_price")) or None)
        except Exception as e:
            act.update(status="rejected", error=str(e)[:200])
            entry.update(status="rejected", error=str(e)[:200])
        out["actions"].append(act)
        JOURNAL.append(entry)
        return act

    # ---- exits first (they free cash and slots)
    for sym in sorted(owned):
        if sym in open_syms:
            continue
        if sym in bought_today and pdt_limited and not flatten_now:
            out["notes"].append(f"{sym}: exit waits until tomorrow, the account has used its 3 day trades (under $25k rule).")
            continue
        p = positions[sym]
        qty, plpc = num(p.get("qty")), num(p.get("unrealized_plpc")) * 100
        price, entry = num(p.get("current_price")), num(p.get("avg_entry_price"))
        day = num(p.get("change_today")) * 100
        peak = max(num(PEAKS.get(sym)), price, entry)
        PEAKS[sym] = peak
        peak_gain = (peak / entry - 1) * 100 if entry else 0
        drop_from_peak = (1 - price / peak) * 100 if peak else 0
        b = board.get(sym)
        greens = b["greens"] if b else None
        sig = b.get("signal") if b else None
        st_in, vol = group_inputs(sym, board, detail)
        group, why = risk_group(st_in, price, entry, peak, day, vol)
        line, line_pct = line_for(sym, entry, peak, group) if entry else (None, LINE_PCT[group])
        tp_pct, sl_pct, move = levels(sym)
        GROUPS[sym] = {"symbol": sym, "group": group, "label": GROUP_LABEL[group], "reasons": why, "price": price,
                       "entry": round(entry, 4), "highest": round(peak, 4), "line": line, "line_pct": line_pct,
                       "take_profit_pct": tp_pct or None, "hourly_move_pct": move,
                       "plpc": round(plpc, 2), "day_pct": round(day, 2), "to_line_pct": round((price / line - 1) * 100, 2) if line else None}
        trailing = line is not None and line > entry * (1 - (sl_pct or STOP_LOSS_PCT) / 100) + 1e-9
        last_close = num(p.get("lastday_price"))
        closed_pl = (last_close / entry - 1) * 100 if last_close and entry else None
        if flatten_now and plpc < KEEP_OVERNIGHT_PCT:
            place(sym, "sell", f"Evening: {plpc:+.1f}% from the buy price (under +{KEEP_OVERNIGHT_PCT:g}%), sold "
                               f"{round(minutes_left)} min before the close", qty=qty, rule=f"evening under {KEEP_OVERNIGHT_PCT:g}%")
        elif flatten_now:
            out["notes"].append(f"{sym} is up {plpc:+.1f}% (+{KEEP_OVERNIGHT_PCT:g}% or more): kept overnight with its sell line at ${line:,.2f}.")
        elif (FLATTEN and sym not in bought_today and closed_pl is not None and closed_pl < KEEP_OVERNIGHT_PCT
              and not (line is not None and price > line and plpc >= KEEP_OVERNIGHT_PCT)):
            place(sym, "sell", f"Held overnight at {closed_pl:+.1f}% although the evening rule sells under +{KEEP_OVERNIGHT_PCT:g}% "
                               f"(the evening run was missed): sold at the first run, now {plpc:+.1f}%", qty=qty, rule="overnight catch-up")
        elif line is not None and price <= line and trailing:
            place(sym, "sell", f"{GROUP_LABEL[group]} sell line ({line_pct:g}%): highest ${peak:,.2f}, fell {drop_from_peak:.1f}% to ${price:,.2f} "
                               f"(line ${line:,.2f}), {plpc:+.1f}% from the buy price", qty=qty, rule="trailing stop")
        elif line is not None and price <= line:
            place(sym, "sell", f"{GROUP_LABEL[group]} sell line: down {abs(plpc):.1f}% from the buy price (line ${line:,.2f})", qty=qty, rule="stop-loss")
        elif day <= -BAD_DAY_PCT and plpc <= -BAD_DAY_PCT and greens != 5:
            # both the day AND our own position must be down: a stock bought after it had already fallen
            # isn't sold just because of the drop that happened before we bought it
            place(sym, "sell", f"Bad day: down {abs(day):.1f}% today, {plpc:+.1f}% from the buy price, only "
                               f"{greens if greens is not None else '?'} of 5 green", qty=qty, rule="bad day")
        elif tp_pct and tp_pct > 0 and plpc >= tp_pct:
            place(sym, "sell", f"Take profit: up {plpc:.2f}% from entry (target +{tp_pct:g}%"
                               + (f", {SCALP_TP_MULT:g}x its {move:g}% hourly move)" if move else ")"), qty=qty, rule="take-profit")
        elif SCALP and SCALP_MAX_HOLD_MIN and sym in bought_at and (now - bought_at[sym]).total_seconds() / 60 >= SCALP_MAX_HOLD_MIN:
            held = (now - bought_at[sym]).total_seconds() / 60
            place(sym, "sell", f"Scalp time limit: held {held:.0f} min (limit {SCALP_MAX_HOLD_MIN:g}), {plpc:+.2f}%", qty=qty, rule="scalp time limit")
        elif sym in bought_today:
            pass   # signal exits wait a day: the checks flip on intraday noise; the sell line still protects it
        elif b and b.get("history") == "alert":
            place(sym, "sell", "Time machine turned red: this stock usually fell after looking green", qty=qty, rule="time machine red")
        elif sig == "sell":
            place(sym, "sell", f"Only {greens} of 5 green", qty=qty, rule="2 or fewer green")
        elif sig == "start_selling" and sym not in trimmed_recently:
            half = math.floor(qty / 2 * 1e9) / 1e9 if p.get("asset_class") == "crypto" or qty != int(qty) else math.floor(qty / 2)
            if half > 0:
                place(sym, "sell", "3 of 5 green: start selling (half)", qty=half, rule="3 green: sell half")

    # ---- buys
    bt = backtest or {}
    bt_age = None
    try:
        bt_age = (now - dt.datetime.fromisoformat(bt["generated_at"])).days
    except Exception:
        pass
    test_passed = bool(bt.get("buys_allowed")) and bt_age is not None and bt_age <= 10
    # Scalp can't be replayed by the daily time machine, so with the safety switch on it gets no buys at all:
    # only rules the 6-month replay actually tested may trade.
    out["master_switch"] = {"buys_allowed": (test_passed and not SCALP) or not SAFETY_ON, "test_passed": test_passed,
                            "safety_switch": "on" if SAFETY_ON else "off", "setting": SAFETY_SETTING,
                            "total_return_pct": bt.get("total_return_pct"), "generated_at": bt.get("generated_at")}
    if SCALP and SAFETY_ON:
        out["notes"].append("Scalp style is untested by the time machine, so buying is paused. "
                            "Set AUTOTRADE_STYLE=swing, or turn the safety switch off to scalp anyway.")
    if not SAFETY_ON and not test_passed:
        out["notes"].append(f"Safety switch OFF ({SAFETY_SETTING}): buying even though the 6-month replay returned "
                            f"{bt.get('total_return_pct')}%.")
    if MODE != "on":
        out["notes"].append("Sell-only: exits run, no new buys.")
    elif not out["master_switch"]["buys_allowed"]:
        why = ("there is no recent time-machine result" if bt_age is None or bt_age > 10 or bt.get("buys_allowed") is None
               else f"the time machine says these rules would have returned {bt.get('total_return_pct')}% over the last 6 months")
        out["notes"].append(f"Master switch: buying paused because {why}. Exits still run.")
    elif SCALP and SCALP_MAX_LOSSES and loss_streak >= SCALP_MAX_LOSSES:
        out["notes"].append(f"Scalp: {loss_streak} losing trades in a row today. No new buys until tomorrow.")
    elif closing:
        out["notes"].append(f"{round(minutes_left)} min to the close: no new buys, sells only.")
    elif SCALP and ADAPTIVE and 0 <= since_open < SCALP_SKIP_OPEN_MIN:
        out["notes"].append(f"Scalp: {since_open} min after the open, prices swing most now. Buying starts "
                            f"{SCALP_SKIP_OPEN_MIN:g} min after the open.")
    elif last_equity and (equity / last_equity - 1) * 100 <= -DAILY_LOSS_PCT:
        out["notes"].append(f"Account down {(equity/last_equity-1)*100:.1f}% today. No new buys until tomorrow.")
    else:
        free = MAX_POSITIONS - len(owned)
        if FLATTEN and not PAPER and equity < 25000:
            budget = max(0, 3 - int(num(account.get("daytrade_count"))) - len(bought_today))
            if budget < free:
                out["notes"].append(f"Live account under $25,000: selling the same day makes every buy a day trade, and Alpaca allows "
                                    f"3 per 5 days. Buying at most {budget} today.")
            free = min(free, budget)
        spend = cash
        cash_at_start = cash
        if SLOT_OF == "split":
            free = min(free, SLOTS)              # at most 12 new stocks per run, each 1/12 of the free cash
        candidates = [s for s in agent.get("symbols", []) if s.get("signal") == "buy" and (s.get("greens") or 0) >= BUY_MIN_GREENS]
        candidates.sort(key=lambda s: s.get("rank") or 999)
        bought, skipped_calm = 0, []
        for c in candidates:
            if bought >= free:
                break
            sym = c["symbol"]
            if sym in positions or sym in open_syms or (sym in sold_today and not SCALP) or board.get(sym, {}).get("signal") != "buy":
                continue
            if sym in sold_recently:
                continue   # sold within AUTOTRADE_REBUY_COOLDOWN_DAYS
            if SCALP and ADAPTIVE and SCALP_MIN_MOVE_PCT:
                m = MOVES.get(sym)
                if (m is None and MOVES) or (m is not None and m < SCALP_MIN_MOVE_PCT):   # no data at all: fixed levels
                    skipped_calm.append(f"{sym} {m:.2f}%" if m is not None else f"{sym} ?")
                    continue
            try:
                asset = call("GET", f"/v2/assets/{urllib.parse.quote(sym)}")
            except Exception:
                continue
            if not asset.get("tradable"):
                continue
            if not ALLOW_ETF and FUND_WORDS.search(asset.get("name") or ""):
                out["notes"].append(f"Skipped {sym}: looks like a fund ({asset.get('name')}).")
                continue
            base = {"account": equity, "split": cash_at_start}.get(SLOT_OF, spend)
            what = {"account": "account", "split": "free cash split 12 ways"}.get(SLOT_OF, "cash left")
            mult = min(STREAK_MAX_MULT, (1 + STREAK_STEP_PCT / 100) ** win_streak) if SCALP else 1.0
            amount = math.floor(min(base * SLOT_PCT / 100 * mult, spend) * 100) / 100   # cash only, never margin
            if amount < MIN_ORDER:
                out["notes"].append(f"Next order would be ${amount:.2f} ({SLOT_PCT:g}% of the {what}, "
                                    f"${spend:,.2f} cash left), under the ${MIN_ORDER:g} minimum. Stopped buying.")
                break
            if asset.get("fractionable"):
                act = place(sym, "buy", f"{c.get('greens')} of 5 green, time machine green, rank #{c.get('rank')}, "
                                        f"{SLOT_PCT:g}% of the ${base:,.2f} {what}"
                                        + (f", x{mult:.2f} after {win_streak} win(s) in a row" if mult > 1 else ""), notional=amount, rule="4+/5 green", asset=asset)
            else:
                price = num(c.get("price"))
                shares = math.floor(amount / price) if price else 0
                if shares < 1:
                    out["notes"].append(f"Skipped {sym}: not fractionable and one share costs more than a slot.")
                    continue
                amount = shares * price
                act = place(sym, "buy", f"{c.get('greens')} of 5 green, time machine green, rank #{c.get('rank')}, {shares} whole share(s)", qty=shares, rule="4+/5 green", asset=asset)
            if act.get("status") != "rejected":
                spend -= amount
                bought += 1
        if skipped_calm:
            out["notes"].append(f"Scalp: skipped stocks that move less than {SCALP_MIN_MOVE_PCT:g}% an hour "
                                f"(target can't beat the costs): {', '.join(skipped_calm[:15])}.")
        if not candidates:
            out["notes"].append("No stock is buy-ready right now. Nothing to buy.")
        elif bought == 0 and free <= 0:
            out["notes"].append(f"Holding the maximum of {MAX_POSITIONS} stocks.")

    protect = set()
    # ---- protective stop orders at Alpaca: exactly STOP_LOSS_PCT below the average buy price
    time.sleep(3)   # give this run's market orders a moment to fill
    try:
        pos_now = {p["symbol"]: p for p in call("GET", "/v2/positions")}
        recent = call("GET", "/v2/orders", {"status": "all", "limit": 200, "direction": "desc",
                                             "after": (now - dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")})
        just_bought = {o["symbol"] for o in recent if (o.get("client_order_id") or "").startswith(TAG + "buy-")
                       and o.get("status") in ("filled", "partially_filled")}
        busy = {o["symbol"] for o in recent if o.get("status") in OPEN and not is_stop(o)}
        protect = (owned | just_bought) & set(pos_now)
        stops = []
        for sym in sorted(protect):
            p = pos_now[sym]
            if p.get("asset_class") == "crypto" or sym in busy:
                continue
            qty, entry, price = num(p.get("qty")), num(p.get("avg_entry_price")), num(p.get("current_price"))
            if qty <= 0 or not entry:
                continue
            PEAKS[sym] = max(num(PEAKS.get(sym)), price, entry)
            g = GROUPS.get(sym, {}).get("group") or "low"
            sp, _ = line_for(sym, entry, PEAKS[sym], g)
            if price and price <= sp:
                continue   # already below the line; the exit rules above handle it
            if flatten_now:
                continue   # being sold before the close
            have = open_stops.get(sym, [])
            if len(have) == 1 and abs(num(have[0].get("qty")) - qty) < 1e-6 and num(have[0].get("stop_price")) >= sp - 0.005:
                sp = num(have[0].get("stop_price"))   # never lower a stop (the every-minute watchdog may have raised it)
                stops.append(f"{sym} {sp:g}")
                continue
            if pdt_limited and sym in (bought_today | just_bought):
                out["notes"].append(f"{sym}: Alpaca stop order waits until tomorrow (3 day trades used, under $25k rule).")
                continue
            cancel_stops(sym)
            body = {"symbol": sym, "side": "sell", "type": "stop", "stop_price": f"{sp}", "time_in_force": "day",
                    "qty": f"{qty:.9f}".rstrip("0").rstrip("."), "client_order_id": f"{STOP_TAG}{sym}-{int(time.time()*1000)}"[:48]}
            try:
                o = call("POST", "/v2/orders", body=body)
                stops.append(f"{sym} {sp:g}")
                out.setdefault("stop_orders", []).append({"symbol": sym, "stop_price": sp, "entry": round(entry, 4),
                                                          "highest": round(PEAKS[sym], 4), "qty": qty, "status": o.get("status")})
            except Exception as e:
                out["notes"].append(f"Alpaca refused the stop order for {sym}: {str(e)[:120]}. The 5-minute check still applies.")
        for sym in list(open_stops):          # stops left on positions that are gone
            if sym not in pos_now:
                cancel_stops(sym)
        out["protective_stops"] = stops
        if stops:
            out["notes"].append(f"Alpaca stop orders on each stock's sell line (safe {LINE_PCT['safe']:g}%, low risk {LINE_PCT['low']:g}%, high risk {LINE_PCT['high']:g}% below the highest price) in place: {', '.join(stops)}.")
    except Exception as e:
        out["notes"].append(f"Couldn't check the Alpaca stop orders: {str(e)[:150]}")

    for sym in list(PEAKS):
        if sym not in owned and sym not in protect:
            PEAKS.pop(sym)
    out["owned"] = sorted(owned)
    out["groups"] = sorted(GROUPS.values(), key=lambda g: ({"high": 0, "low": 1, "safe": 2}[g["group"]], g["symbol"]))
    out["history"] = (history + out["actions"])[-300:]
    if not out["actions"]:
        out["notes"].append("No orders needed this run.")
    return out


def sell_everything(out, positions, history, equity, cash, why="SELL-ALL switch"):
    """AUTOTRADE = sell-all (or the daily target): cancel every open order, then sell every position."""
    if not positions:
        out["history"] = history
        return out
    out["notes"].append(f"{why}: no buys. Cancelling every open order and selling every position.")
    try:
        call("DELETE", "/v2/orders")
        time.sleep(2)
    except Exception as e:
        out["notes"].append(f"Couldn't cancel the open orders: {str(e)[:150]}")
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    for sym in sorted(positions):
        p = positions[sym]
        qty = num(p.get("qty"))
        if not qty:
            continue
        side = "sell" if qty > 0 else "buy"
        body = {"symbol": sym, "side": side, "type": "market",
                "time_in_force": "gtc" if p.get("asset_class") == "crypto" else "day",
                "qty": f"{abs(qty):.9f}".rstrip("0").rstrip("."),
                "client_order_id": f"{TAG}{side}-{sym}-{int(time.time()*1000)}"[:48]}
        reason = f"{why}: closing the whole position ({num(p.get('unrealized_plpc')) * 100:+.1f}%)"
        act = {"time": now_iso, "symbol": sym, "side": side, "qty": body["qty"], "reason": reason}
        entry = {"side": side, "symbol": sym, "reason": reason, "rule": why.lower(), "mode": "paper" if PAPER else "live",
                 "client_order_id": body["client_order_id"], "order_type": "market", "time_in_force": body["time_in_force"],
                 "qty_requested": abs(qty), "decided_at_utc": now_iso, "account_equity_before": equity,
                 "account_cash_before": cash, "position_avg_entry": num(p.get("avg_entry_price")) or None,
                 "position_plpc_before": round(num(p.get("unrealized_plpc")) * 100, 2),
                 "price_at_decision": num(p.get("current_price")) or None}
        try:
            o = call("POST", "/v2/orders", body=body)
            act.update(status=o.get("status"), order_id=o.get("id"))
            entry.update(status=o.get("status"), order_id=o.get("id"), submitted_at_utc=o.get("submitted_at"))
        except Exception as e:
            act.update(status="rejected", error=str(e)[:200])
            entry.update(status="rejected", error=str(e)[:200])
        out["actions"].append(act)
        JOURNAL.append(entry)
    PEAKS.clear()
    out["history"] = (history + out["actions"])[-300:]
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--agent", required=True)
    ap.add_argument("--previous")
    ap.add_argument("--journal")
    ap.add_argument("--journal-previous")
    ap.add_argument("--state", help="JSON file that keeps trailing-stop peaks between runs")
    ap.add_argument("--backtest", help="the weekly time machine result (master switch)")
    a = ap.parse_args()
    if a.state:
        PEAKS.update(load(a.state).get("peaks", {}))
    previous = load(a.previous)
    agent = load(a.agent)
    if not (KEY and SECRET):
        out = {"generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "mode": MODE,
               "notes": ["Alpaca keys missing."], "actions": [], "history": previous.get("history", [])}
    else:
        try:
            out = run(agent, previous, load(a.backtest))
        except Exception as e:
            out = {"generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "mode": MODE,
                   "error": f"{type(e).__name__}: {e}"[:300], "actions": [], "notes": [], "history": previous.get("history", [])}
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    with open(a.out, "w") as f:
        json.dump(out, f, separators=(",", ":"))
    if a.state:
        with open(a.state, "w") as f:
            json.dump({"updated_at": out.get("generated_at"), "peaks": PEAKS}, f, indent=1)
    if a.journal:
        prev = load(a.journal_previous).get("entries", [])
        entries = prev + JOURNAL
        if KEY and SECRET:
            try:
                known = {e.get("order_id") for e in entries}
                since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=365)).strftime("%Y-%m-%dT%H:%M:%SZ")
                for o in reversed(fetch_orders(365)):
                    cid = o.get("client_order_id") or ""
                    if cid.startswith(STOP_TAG) and o.get("status") not in ("filled", "partially_filled"):
                        continue   # renewed every day; only a triggered stop is a trade
                    if cid.startswith(TAG) and o.get("id") not in known:
                        entries.append({"side": o.get("side"), "symbol": o.get("symbol"), "order_id": o.get("id"),
                                        "client_order_id": o.get("client_order_id"), "status": o.get("status"),
                                        "order_type": o.get("type"), "time_in_force": o.get("time_in_force"),
                                        "submitted_at_utc": o.get("submitted_at"), "decided_at_utc": o.get("submitted_at"),
                                        "qty_requested": num(o.get("qty")) or None, "notional_requested": num(o.get("notional")) or None,
                                        "mode": "paper" if PAPER else "live",
                                        "rule": ("stop-loss (Alpaca order)" if cid.startswith(STOP_TAG) else
                                                 WD_RULES.get(cid[len(TAG) + 3:].split("-")[0], ("watchdog", ""))[0] if cid.startswith(TAG + "wd-") else None),
                                        "reason": (f"Alpaca stop order triggered at {o.get('stop_price')} (the stock's sell line)"
                                                   if cid.startswith(STOP_TAG) else
                                                   "Every-minute watchdog: " + WD_RULES.get(cid[len(TAG) + 3:].split("-")[0], ("", "sold"))[1]
                                                   if cid.startswith(TAG + "wd-") else
                                                   "Recovered from Alpaca order history (details at decision time not available)")})
                entries.sort(key=lambda e: e.get("decided_at_utc") or e.get("submitted_at_utc") or "")
                refresh_journal(entries)
            except Exception as e:
                out.setdefault("notes", []).append(f"Journal refresh failed: {e}"[:200])
        for i, e in enumerate(entries, 1):
            e["journal_no"] = i
        with open(a.journal, "w") as f:
            json.dump({"generated_at": out.get("generated_at"), "entries": entries}, f, separators=(",", ":"))
    print(f"autotrader mode={out.get('mode')} actions={len(out.get('actions', []))} "
          f"notes={out.get('notes')} error={out.get('error')}")


if __name__ == "__main__":
    main()
