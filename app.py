from flask import Flask, jsonify, request, render_template
import os, time, statistics, requests, secrets, threading, hmac
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from dotenv import load_dotenv
from research_strategies import compare_strategies, compare_liquidity_parameter_lab, strategy_confluence_pullback, strategy_real_market_price_action
from real_market_strategies import strategy_real_market_confluence
from five_concepts import analyze_five_concepts
from pdf_candlestick_5m import analyze_5m_candlesticks, backtest_5m
from news_calendar import check_news, refresh_calendar, status as news_status

load_dotenv()
app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(minutes=30),
)

OTC_KEY = os.getenv("OTCHARTS_API_KEY", "").strip()
TV_TOKEN = os.getenv("TV_WEBHOOK_TOKEN", "CHANGE_ME")
LIVE_DATA_ACCESS_TOKEN = os.getenv("LIVE_DATA_ACCESS_TOKEN", "").strip()

latest = {
    "signal": "NO TRADE",
    "score": 0,
    "symbol": "AUTO OTC",
    "timeframe": "5min",
    "setup": "Waiting",
    "reasons": ["Waiting for live market data"],
    "updated": 0
}
last_alert = ""

# OTCharts Lite API request budget. The provider documents 7,000 requests/day.
# The live stream should be preferred over repeatedly polling candle history.
CANDLE_CACHE = {}
DAILY_CALLS = 0
DAILY_CALLS_DATE = ""

# Leave a small safety margin below the documented 7,000-request daily quota.
DAILY_BUDGET = 6800
SCAN_RESULT_CACHE = {}

REFRESH_EVERY = {"1min": 55, "5min": 260}
OTC_SYMBOL_CACHE = {"symbols": [], "fetched_at": 0}
OTC_SYMBOL_REFRESH_SECONDS = 15 * 60
REAL_SYMBOL_CACHE = {"symbols": [], "fetched_at": 0}


def _budget_reset_if_needed():
    global DAILY_CALLS, DAILY_CALLS_DATE
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if DAILY_CALLS_DATE != today:
        DAILY_CALLS_DATE = today
        DAILY_CALLS = 0

def _cache_key(symbol, interval, venue="quotex"):
    return (venue, symbol, interval)

def _cached_candles(symbol, interval, venue="quotex"):
    item = CANDLE_CACHE.get(_cache_key(symbol, interval, venue))
    if not item:
        return None, None
    age = time.time() - item["fetched_at"]
    ttl = REFRESH_EVERY.get(interval, 20 * 60)
    if age <= ttl:
        return item["candles"], age
    return None, age

def _refresh_allowed():
    _budget_reset_if_needed()
    return DAILY_CALLS < DAILY_BUDGET

def _credit_safe_error():
    _budget_reset_if_needed()
    return (
        f"Daily data-request safety limit reached ({DAILY_CALLS}/{DAILY_BUDGET}). "
        "Cached data will be used until the next UTC day. "
        "This protects the configured OTCharts request safety budget."
    )


def f(v):
    return float(v)


def sma(values, n):
    if len(values) < n:
        return None
    return sum(f(v) for v in values[-n:]) / float(n)


def avg_range(candles):
    vals = [f(x["high"]) - f(x["low"]) for x in candles]
    return statistics.mean(vals) if vals else 0.0


def near(a, b, distance):
    return abs(a - b) <= distance


def analyze_existing(c):
    if len(c) < 40:
        return "NO TRADE", 0, "Waiting", ["Not enough candles"]

    closes = [f(x["close"]) for x in c]
    e9 = sma(closes, 9)
    e21 = sma(closes, 21)
    if e9 is None or e21 is None:
        return "NO TRADE", 0, "Waiting", ["Not enough candles"]

    last = c[-1]
    prev = c[-2]
    prev2 = c[-3]

    o = f(last["open"]); h = f(last["high"])
    l = f(last["low"]); cl = f(last["close"])
    po = f(prev["open"]); ph = f(prev["high"])
    pl = f(prev["low"]); pc = f(prev["close"])
    p2c = f(prev2["close"])

    rng = max(h - l, 1e-9)
    body = abs(cl - o)
    body_ratio = body / rng
    upper = h - max(o, cl)
    lower = min(o, cl) - l

    recent = c[-31:-1]
    support = min(f(x["low"]) for x in recent)
    resistance = max(f(x["high"]) for x in recent)
    ar = avg_range(c[-14:])
    level_dist = max(ar * 0.50, 1e-9)

    near_support = near(cl, support, level_dist)
    near_resistance = near(cl, resistance, level_dist)

    bullish_trend = e9 > e21
    bearish_trend = e9 < e21

    # 1) SUPPORT / RESISTANCE PRICE-ACTION REACTION
    bullish_rejection = (
        cl > o and lower >= max(body * 1.20, rng * 0.28)
    )
    bearish_rejection = (
        cl < o and upper >= max(body * 1.20, rng * 0.28)
    )

    sr_buy = near_support and bullish_rejection
    sr_sell = near_resistance and bearish_rejection

    # 2) CANDLE STRUCTURE: engulfing / pin-bar style
    bullish_engulf = (
        pc < po and cl > o and o <= pc and cl >= po and body_ratio >= 0.45
    )
    bearish_engulf = (
        pc > po and cl < o and o >= pc and cl <= po and body_ratio >= 0.45
    )

    bullish_pin = cl > o and lower >= rng * 0.45 and body_ratio <= 0.55
    bearish_pin = cl < o and upper >= rng * 0.45 and body_ratio <= 0.55

    candle_buy = bullish_engulf or bullish_pin
    candle_sell = bearish_engulf or bearish_pin

    # 3) FAKE BREAKOUT: wick through a recent level, then close back inside.
    pre_recent = c[-21:-2]
    prior_res = max(f(x["high"]) for x in pre_recent)
    prior_sup = min(f(x["low"]) for x in pre_recent)

    fake_break_down = (
        pl < prior_sup and pc > prior_sup
    )
    fake_break_up = (
        ph > prior_res and pc < prior_res
    )

    fake_buy = fake_break_down and cl > pc
    fake_sell = fake_break_up and cl < pc

    # 4) "TRAP" HEURISTIC:
    # A failed break followed by reversal/momentum on the current candle.
    trap_buy = fake_break_down and cl > o and cl > pc and lower > body
    trap_sell = fake_break_up and cl < o and cl < pc and upper > body

    # 5) PRICE ACTION / MOMENTUM
    bullish_momentum = cl > pc > p2c
    bearish_momentum = cl < pc < p2c

    pa_buy = bullish_momentum and body_ratio >= 0.55 and cl > o
    pa_sell = bearish_momentum and body_ratio >= 0.55 and cl < o

    # Any one clean setup can trigger a directional signal.
    # Priority: trap/fake-breakout -> S/R reaction -> candle structure -> price action.
    candidates = []

    if trap_buy:
        candidates.append(("BUY", 95, "Trap / failed-break reversal", ["Failed downside break", "Bullish reversal"]))
    if trap_sell:
        candidates.append(("SELL", 95, "Trap / failed-break reversal", ["Failed upside break", "Bearish reversal"]))

    if fake_buy:
        candidates.append(("BUY", 92, "Fake breakout", ["Break below support failed", "Price closed back up"]))
    if fake_sell:
        candidates.append(("SELL", 92, "Fake breakout", ["Break above resistance failed", "Price closed back down"]))

    if sr_buy:
        candidates.append(("BUY", 90, "Support + rejection", ["Near support", "Bullish rejection"]))
    if sr_sell:
        candidates.append(("SELL", 90, "Resistance + rejection", ["Near resistance", "Bearish rejection"]))

    if candle_buy:
        setup = "Bullish candle structure"
        why = ["Bullish engulfing"] if bullish_engulf else ["Bullish pin-bar structure"]
        candidates.append(("BUY", 88, setup, why))
    if candle_sell:
        setup = "Bearish candle structure"
        why = ["Bearish engulfing"] if bearish_engulf else ["Bearish pin-bar structure"]
        candidates.append(("SELL", 88, setup, why))

    if pa_buy:
        candidates.append(("BUY", 86, "Price action momentum", ["3-candle bullish momentum", "Strong bullish candle"]))
    if pa_sell:
        candidates.append(("SELL", 86, "Price action momentum", ["3-candle bearish momentum", "Strong bearish candle"]))

    # If opposite directions appear on the same candle, do not force a trade.
    directions = {x[0] for x in candidates}
    if len(directions) > 1:
        return "NO TRADE", 0, "Conflict", ["Opposite setups detected", "Waiting for cleaner confirmation"]

    if candidates:
        best = max(candidates, key=lambda x: x[1])
        return best[0], best[1], best[2], best[3]

    reasons = []
    if bullish_trend:
        reasons.append("Bullish trend")
    elif bearish_trend:
        reasons.append("Bearish trend")
    else:
        reasons.append("Trend unclear")
    reasons.append("No qualifying setup on current candle")
    return "NO TRADE", 0, "Waiting", reasons



def _rsi14(closes):
    if len(closes) < 15:
        return None
    changes = [closes[i] - closes[i-1] for i in range(len(closes)-14, len(closes))]
    gains = sum(max(x, 0.0) for x in changes) / 14.0
    losses = sum(max(-x, 0.0) for x in changes) / 14.0
    if losses == 0:
        return 100.0 if gains > 0 else 50.0
    rs = gains / losses
    return 100.0 - (100.0 / (1.0 + rs))


def analyze_added_setups(c):
    """Additional filters/setups; does not replace the original analyzer."""
    if len(c) < 40:
        return None
    o = [f(x["open"]) for x in c]
    h = [f(x["high"]) for x in c]
    l = [f(x["low"]) for x in c]
    cl = [f(x["close"]) for x in c]
    bodies = [abs(cl[i] - o[i]) for i in range(len(c))]
    ranges = [max(h[i] - l[i], 1e-12) for i in range(len(c))]

    # A doji disables the newly added setup checks for this candle. The
    # original strategy is still evaluated unchanged by analyze().
    last_body_ratio = bodies[-1] / ranges[-1]
    if last_body_ratio < 0.12:
        return None

    closes = cl
    rsi = _rsi14(closes)
    e9 = sma(closes, 9)
    e21 = sma(closes, 21)
    recent_high = max(h[-21:-1])
    recent_low = min(l[-21:-1])
    avg_recent_range = statistics.mean(ranges[-14:])
    tol = max(avg_recent_range * 0.15, 1e-12)

    bullish_trend = e9 > e21
    bearish_trend = e9 < e21
    # Approximate market structure using recent 10-candle halves.
    older_high = max(h[-20:-10]); newer_high = max(h[-10:])
    older_low = min(l[-20:-10]); newer_low = min(l[-10:])
    structure_up = newer_high > older_high and newer_low > older_low
    structure_down = newer_high < older_high and newer_low < older_low

    # Liquidity sweep: wick crosses a recent level, close returns inside.
    sweep_low = l[-1] < recent_low and cl[-1] > recent_low and cl[-1] > o[-1]
    sweep_high = h[-1] > recent_high and cl[-1] < recent_high and cl[-1] < o[-1]

    # Breakout then retest: breakout happened on previous candle; latest candle
    # retested the broken level and closed back in breakout direction.
    prior_resistance = max(h[-22:-2])
    prior_support = min(l[-22:-2])
    breakout_up_prev = cl[-2] > prior_resistance and cl[-2] > o[-2]
    breakout_down_prev = cl[-2] < prior_support and cl[-2] < o[-2]
    retest_buy = breakout_up_prev and l[-1] <= prior_resistance + tol and cl[-1] > prior_resistance and cl[-1] > o[-1]
    retest_sell = breakout_down_prev and h[-1] >= prior_support - tol and cl[-1] < prior_support and cl[-1] < o[-1]

    extra = []
    # Liquidity sweep + directional candle confirmation + structure/momentum.
    if sweep_low and (structure_up or bullish_trend) and (rsi is None or rsi >= 45):
        extra.append(("BUY", 94, "Liquidity sweep + bullish structure", ["Recent low swept and price closed back above it", "Bullish structure/trend confirmation", f"RSI(14): {rsi:.1f}" if rsi is not None else "RSI unavailable"]))
    if sweep_high and (structure_down or bearish_trend) and (rsi is None or rsi <= 55):
        extra.append(("SELL", 94, "Liquidity sweep + bearish structure", ["Recent high swept and price closed back below it", "Bearish structure/trend confirmation", f"RSI(14): {rsi:.1f}" if rsi is not None else "RSI unavailable"]))
    if retest_buy and (rsi is None or rsi > 50):
        extra.append(("BUY", 93, "Breakout + retest", ["Previous candle broke resistance", "Latest candle retested and held the broken level", f"RSI(14): {rsi:.1f}" if rsi is not None else "RSI unavailable"]))
    if retest_sell and (rsi is None or rsi < 50):
        extra.append(("SELL", 93, "Breakout + retest", ["Previous candle broke support", "Latest candle retested and held below the broken level", f"RSI(14): {rsi:.1f}" if rsi is not None else "RSI unavailable"]))

    # User's added five-candle pattern. Big/small are judged RELATIVELY to
    # recent candle bodies (not a fixed multiplier): first body must rank in
    # the upper quartile of recent bodies; second body is smaller and below
    # the recent median. All five pattern candles must be non-doji.
    if len(c) >= 25:
        # Pattern sequence ends at the latest closed candle:
        # big candle, smaller opposite candle, immediate breakout candle,
        # then two opposite-color candles; entry is next candle.
        i = len(c) - 5
        pattern_bodies = bodies[-5:]
        recent_body_window = sorted(bodies[-25:-5])
        median_body = statistics.median(recent_body_window) if recent_body_window else 0
        upper_quartile_rank = sorted(recent_body_window)[int(0.75 * (len(recent_body_window)-1))] if recent_body_window else 0
        no_doji = all(pattern_bodies[j] / ranges[-5+j] >= 0.12 for j in range(5))
        big_enough = pattern_bodies[0] >= upper_quartile_rank and pattern_bodies[0] > 0
        small_enough = pattern_bodies[1] < pattern_bodies[0] and pattern_bodies[1] <= median_body
        # BUY: big green, small red, immediate break above combined high,
        # then exactly two red candles. SELL is the mirror image.
        buy_pattern = (
            no_doji and big_enough and small_enough and
            cl[i] > o[i] and cl[i+1] < o[i+1] and
            h[i+1] <= h[i] and l[i+1] >= l[i] and
            h[i+2] > max(h[i], h[i+1]) and cl[i+2] > max(h[i], h[i+1]) and
            cl[i+3] < o[i+3] and cl[i+4] < o[i+4]
        )
        sell_pattern = (
            no_doji and big_enough and small_enough and
            cl[i] < o[i] and cl[i+1] > o[i+1] and
            h[i+1] <= h[i] and l[i+1] >= l[i] and
            l[i+2] < min(l[i], l[i+1]) and cl[i+2] < min(l[i], l[i+1]) and
            cl[i+3] > o[i+3] and cl[i+4] > o[i+4]
        )
        if buy_pattern:
            extra.append(("BUY", 96, "Big candle â small candle â immediate breakout pattern", ["Big green candle followed by smaller red candle", "Immediate breakout above combined high", "Next two candles were red", "No doji in the five-candle pattern"]))
        if sell_pattern:
            extra.append(("SELL", 96, "Big candle â small candle â immediate breakdown pattern", ["Big red candle followed by smaller green candle", "Immediate breakdown below combined low", "Next two candles were green", "No doji in the five-candle pattern"]))

    if not extra:
        return None
    directions = {x[0] for x in extra}
    if len(directions) > 1:
        return ("NO TRADE", 0, "Added setups conflict", ["New confirmation methods disagree; risk filter says wait"])
    return max(extra, key=lambda x: x[1])


def analyze(c):
    """Keep original logic; add extra confirmations and setup types on top."""
    old_signal, old_score, old_setup, old_reasons = analyze_existing(c)
    added = analyze_added_setups(c)
    if added is None:
        return old_signal, old_score, old_setup, old_reasons
    new_signal, new_score, new_setup, new_reasons = added
    if new_signal == "NO TRADE":
        # Doji/conflicting extra checks should prevent a forced new signal;
        # existing directional setup is still retained unless it is unclear.
        if old_signal in ("BUY", "SELL"):
            return "NO TRADE", 0, new_setup, new_reasons + [f"Original setup ({old_signal}) not taken because added risk filter disagreed"]
        return new_signal, new_score, new_setup, new_reasons
    if old_signal in ("BUY", "SELL") and old_signal != new_signal:
        return "NO TRADE", 0, "Signal conflict / risk check", [f"Original setup suggested {old_signal}", f"Added confirmations suggested {new_signal}", "Conflicting directions: no trade"]
    if old_signal == new_signal:
        return old_signal, max(old_score, new_score), f"{old_setup} + {new_setup}", old_reasons + new_reasons
    return new_signal, new_score, new_setup, new_reasons


def analyze_otc_strategy(candles_5m, candles_1m):
    """OTC-only multi-timeframe price-action strategy derived from the two supplied videos.
    Five-minute candles define trend and zones; closed one-minute candles time entries.
    A single hammer/pin bar or an unconfirmed breakout never triggers a signal.
    """
    if len(candles_5m) < 40 or len(candles_1m) < 40:
        return "NO TRADE", 0, "Insufficient multi-timeframe data", ["Need at least 40 fresh closed candles on both 5m and 1m"]

    def cols(rows, key):
        return [f(row[key]) for row in rows]

    o5, h5, l5, cl5 = (cols(candles_5m, k) for k in ("open", "high", "low", "close"))
    o1, h1, l1, cl1 = (cols(candles_1m, k) for k in ("open", "high", "low", "close"))

    ema9 = sma(cl5, 9)
    ema21 = sma(cl5, 21)
    avg5 = statistics.mean([h5[i] - l5[i] for i in range(-14, 0)])
    avg1 = statistics.mean([h1[i] - l1[i] for i in range(-14, 0)])
    if not avg5 or not avg1 or ema9 is None or ema21 is None:
        return "NO TRADE", 0, "Invalid candle ranges", ["Waiting for clean OHLC data"]

    # Three main 5m reference levels: recent support, resistance and midpoint.
    window_high = max(h5[-21:-1])
    window_low = min(l5[-21:-1])
    midpoint = (window_high + window_low) / 2.0
    tolerance = max(avg5 * 0.22, 1e-12)

    older_high, newer_high = max(h5[-11:-6]), max(h5[-6:-1])
    older_low, newer_low = min(l5[-11:-6]), min(l5[-6:-1])
    structure_up = newer_high > older_high and newer_low > older_low
    structure_down = newer_high < older_high and newer_low < older_low
    ema_gap = ema9 - ema21
    bullish = ema_gap > avg5 * 0.04 and structure_up
    bearish = ema_gap < -avg5 * 0.04 and structure_down

    # Skip weak/sideways 5m context instead of guessing inside a confusion zone.
    if not bullish and not bearish:
        return "NO TRADE", 0, "5m trend / consolidation filter", [
            "5m trend and swing structure are not aligned",
            "Wait outside the unclear consolidation zone",
            f"5m levels — support {window_low:.6g}, midpoint {midpoint:.6g}, resistance {window_high:.6g}"
        ]

    # One-minute volatility/gap guard. A sudden abnormal candle is not an entry.
    last_range = h1[-1] - l1[-1]
    gap_size = abs(o1[-1] - cl1[-2])
    if last_range > avg1 * 2.5 or gap_size > avg1 * 1.5:
        return "NO TRADE", 0, "Abnormal volatility / gap filter", [
            "Latest 1m candle or opening gap is unusually large versus recent candles",
            "Stand aside until candle ranges normalize"
        ]

    # Last fully closed 1m candle must confirm a sweep/reclaim, retest, or accepted break.
    last_o, last_h, last_l, last_c = o1[-1], h1[-1], l1[-1], cl1[-1]
    prev_o, prev_h, prev_l, prev_c = o1[-2], h1[-2], l1[-2], cl1[-2]
    micro_support = min(l1[-11:-1])
    micro_resistance = max(h1[-11:-1])
    bullish_body = last_c > last_o
    bearish_body = last_c < last_o

    sweep_support = last_l < max(window_low, micro_support) and last_c > max(window_low, micro_support) and bullish_body
    sweep_resistance = last_h > min(window_high, micro_resistance) and last_c < min(window_high, micro_resistance) and bearish_body

    # Breakout + retest requires the previous closed candle to break the 5m level
    # and the latest closed candle to retest and hold it.
    retest_buy = prev_c > window_high and prev_c > prev_o and last_l <= window_high + tolerance and last_c > window_high and bullish_body
    retest_sell = prev_c < window_low and prev_c < prev_o and last_h >= window_low - tolerance and last_c < window_low and bearish_body

    # Confirmed level failure: close through a level, not merely a wick touching it.
    breakdown_sell = prev_c >= window_low and last_c < window_low and bearish_body
    breakout_buy = prev_c <= window_high and last_c > window_high and bullish_body

    candidates = []
    if bullish and sweep_support:
        candidates.append(("BUY", 84, "5m bullish trend + 1m liquidity sweep/reclaim", [
            "5m EMA and swing structure are bullish",
            "1m wick swept support and the closed candle reclaimed the zone",
            f"5m support/resistance: {window_low:.6g} / {window_high:.6g}"
        ]))
    if bearish and sweep_resistance:
        candidates.append(("SELL", 84, "5m bearish trend + 1m liquidity sweep/rejection", [
            "5m EMA and swing structure are bearish",
            "1m wick swept resistance and the closed candle returned below the zone",
            f"5m support/resistance: {window_low:.6g} / {window_high:.6g}"
        ]))
    if bullish and retest_buy:
        candidates.append(("BUY", 82, "5m bullish breakout + 1m retest", [
            "5m trend is bullish",
            "1m retested and held the broken 5m resistance"
        ]))
    if bearish and retest_sell:
        candidates.append(("SELL", 82, "5m bearish breakdown + 1m retest", [
            "5m trend is bearish",
            "1m retested and held below the broken 5m support"
        ]))
    if bullish and breakout_buy:
        candidates.append(("BUY", 76, "5m trend + 1m confirmed level break", [
            "5m trend is bullish",
            "1m candle closed above resistance; wait for retest in future scans for stronger confirmation"
        ]))
    if bearish and breakdown_sell:
        candidates.append(("SELL", 76, "5m trend + 1m confirmed support break", [
            "5m trend is bearish",
            "1m candle closed below support; wait for retest in future scans for stronger confirmation"
        ]))

    directions = {item[0] for item in candidates}
    if len(directions) > 1:
        return "NO TRADE", 0, "Conflicting OTC confirmations", ["5m/1m setups disagree", "No entry until direction becomes clear"]
    if candidates:
        best = max(candidates, key=lambda item: item[1])
        return best[0], best[1], best[2], best[3] + ["Analysis: 5m context + latest fully closed 1m candle"]

    context = "5m bullish trend" if bullish else "5m bearish trend"
    candle_note = "1m hammer/inverted-hammer shape is not enough by itself" if (
        (last_c > last_o and min(last_o, last_c) - last_l > abs(last_c-last_o) * 1.5) or
        (last_c < last_o and last_h - max(last_o, last_c) > abs(last_c-last_o) * 1.5)
    ) else "No confirmed 1m sweep, retest, or level break"
    return "NO TRADE", 0, "Waiting for 1m confirmation", [context, candle_note, "No signal from a candle pattern alone"]


FX_TZ = ZoneInfo("America/New_York")
IST = timezone(timedelta(hours=5, minutes=30))

SCAN_PAIRS = [
    "EUR/USD", "GBP/USD", "USD/JPY", "USD/CHF",
    "AUD/USD", "USD/CAD", "NZD/USD"
]

def fx_market_open(now_utc=None):
    """Approximate global spot-FX open window: Sun 17:00 ET through Fri 17:00 ET."""
    now_utc = now_utc or datetime.now(timezone.utc)
    et = now_utc.astimezone(FX_TZ)
    wd = et.weekday()  # Mon=0 ... Sun=6

    if wd == 5:  # Saturday
        return False
    if wd == 6:  # Sunday: opens 17:00 ET
        return et.time() >= datetime.strptime("17:00", "%H:%M").time()
    if wd == 4:  # Friday: closes 17:00 ET
        return et.time() < datetime.strptime("17:00", "%H:%M").time()
    return True


def india_time_string(dt=None):
    dt = dt or datetime.now(timezone.utc)
    return dt.astimezone(IST).strftime("%d-%m-%Y %I:%M:%S %p")

def interval_seconds(interval):
    return {
        "1min": 60,
        "5min": 300,
        "15min": 900,
        "1h": 3600
    }.get(interval, 300)


def completed_candles(values, interval):
    """Normalize OTCharts Unix-time OHLC bars and retain closed, fresh candles."""
    sec = interval_seconds(interval)
    now = datetime.now(timezone.utc)
    completed = []
    for item in values:
        try:
            raw_time = item.get("time", item.get("datetime"))
            if raw_time is None:
                continue
            if isinstance(raw_time, (int, float)) or str(raw_time).strip().isdigit():
                stamp = float(raw_time)
                if stamp > 10_000_000_000:
                    stamp /= 1000.0
                dt = datetime.fromtimestamp(stamp, tz=timezone.utc)
            else:
                dt = datetime.fromisoformat(str(raw_time).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                else:
                    dt = dt.astimezone(timezone.utc)
            if dt + timedelta(seconds=sec) <= now:
                row = {"time": int(dt.timestamp()), "open": f(item["open"]), "high": f(item["high"]),
                       "low": f(item["low"]), "close": f(item["close"]), "_dt": dt}
                for volume_key in ("volume", "tick_volume", "tickVolume", "vol"):
                    if item.get(volume_key) is not None:
                        row["volume"] = f(item[volume_key])
                        break
                completed.append(row)
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    completed.sort(key=lambda row: row["_dt"])
    if not completed:
        return []
    if (now - completed[-1]["_dt"]).total_seconds() > max(sec * 3, 180):
        return []
    # Keep the UTC candle-open timestamp for complete 15m aggregation.
    return [{k: v for k, v in row.items() if k != "_dt"} for row in completed]


def normalize_otc_symbol(symbol):
    value = str(symbol or "").strip()
    if value.lower().endswith("_otc"):
        value = value[:-4]
    value = value.replace("/", "").replace(" ", "").upper()
    if len(value) != 6 or not value.isalpha():
        raise ValueError("Choose a six-letter Quotex OTC forex pair, e.g. EURUSD_otc")
    return value + "_otc"


def get_open_otc_symbols(force_refresh=False):
    """Read the live Quotex catalogue and only select broker-reported open OTC FX pairs."""
    global DAILY_CALLS
    if not OTC_KEY:
        raise RuntimeError("OTCHARTS_API_KEY is missing from Render Environment")
    cached = OTC_SYMBOL_CACHE["symbols"]
    if cached and time.time() - OTC_SYMBOL_CACHE["fetched_at"] < OTC_SYMBOL_REFRESH_SECONDS and not force_refresh:
        return cached
    if not _refresh_allowed():
        if cached:
            return cached
        raise RuntimeError(_credit_safe_error())
    response = requests.get("https://otcharts.com/v1/symbols", params={"venue": "quotex"},
        headers={"Authorization": f"Bearer {OTC_KEY}", "Accept": "application/json"}, timeout=15)
    DAILY_CALLS += 1
    response.raise_for_status()
    payload = response.json()
    body = payload.get("data", payload) if isinstance(payload, dict) else {}
    rows = body.get("symbols", []) if isinstance(body, dict) else []
    if not isinstance(rows, list):
        raise RuntimeError("Unexpected OTCharts symbols response")
    symbols = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        symbol = str(row.get("symbol", ""))
        if (row.get("isOtc") is True and row.get("open") is True
            and symbol.lower().endswith("_otc") and len(symbol[:-4]) == 6
            and symbol[:-4].isalpha()):
            symbols.append(symbol)
    if not symbols:
        raise RuntimeError("OTCharts currently reports no open Quotex OTC forex pairs")
    OTC_SYMBOL_CACHE.update({"symbols": symbols, "fetched_at": time.time()})
    return symbols


def fetch_market_candles(symbol, interval, force_refresh=False, venue="quotex"):
    """Fetch candles from the selected OTCharts book."""
    global DAILY_CALLS
    if interval not in ("1min", "5min"): raise ValueError("Only 1min and 5min are supported")
    if venue == "quotex": symbol = normalize_otc_symbol(symbol)
    elif venue == "quotex_live":
        symbol = str(symbol or "").strip().upper()
        if not symbol: raise ValueError("A Quotex live symbol is required")
    else: raise ValueError("Unsupported OTCharts book")
    _budget_reset_if_needed()
    cached, age = _cached_candles(symbol, interval, venue)
    if cached is not None and not force_refresh: return cached
    if not _refresh_allowed(): raise RuntimeError("OTCharts safety budget reached; refusing to signal from stale candles")
    if not OTC_KEY: raise RuntimeError("OTCHARTS_API_KEY is missing from Render Environment")
    response = requests.get("https://otcharts.com/v1/candles", params={"venue": venue, "symbol": symbol, "tf": str(interval_seconds(interval)), "limit": 100}, headers={"Authorization": f"Bearer {OTC_KEY}", "Accept": "application/json"}, timeout=15)
    DAILY_CALLS += 1
    response.raise_for_status()
    payload = response.json()
    body = payload.get("data", payload) if isinstance(payload, dict) else {}
    rows = body.get("candles", []) if isinstance(body, dict) else []
    if not isinstance(rows, list) or not rows: raise RuntimeError("OTCharts returned no candle rows")
    gaps = (body.get("gaps") or {}) if isinstance(body, dict) else {}
    if int(gaps.get("missingBars") or 0) > 0: raise RuntimeError(f"OTCharts history contains {gaps.get('missingBars')} missing bars; no signal generated")
    candles = completed_candles(rows, interval)
    if len(candles) < 40: raise RuntimeError(f"Only {len(candles)} fresh closed candles received; 40 are required")
    CANDLE_CACHE[_cache_key(symbol, interval, venue)] = {"candles": candles, "fetched_at": time.time()}
    return candles

def choose_scan_pairs(interval, available_symbols=None):
    symbols = available_symbols or get_open_otc_symbols()
    if not symbols:
        raise RuntimeError("No open Quotex OTC forex pairs")
    bucket = int(time.time() // interval_seconds(interval))
    slots = min(8, len(symbols))  # Scan up to 8 pairs per market per 5m bucket
    start = bucket % len(symbols)
    return [symbols[(start + i) % len(symbols)] for i in range(slots)]


def get_open_quotex_live_symbols(force_refresh=False):
    """Read open instruments from OTCharts Quotex live book."""
    global DAILY_CALLS
    cached = REAL_SYMBOL_CACHE["symbols"]
    if cached and time.time() - REAL_SYMBOL_CACHE["fetched_at"] < OTC_SYMBOL_REFRESH_SECONDS and not force_refresh: return cached
    if not OTC_KEY: raise RuntimeError("OTCHARTS_API_KEY is missing from Render Environment")
    if not _refresh_allowed():
        if cached: return cached
        raise RuntimeError(_credit_safe_error())
    response = requests.get("https://otcharts.com/v1/symbols", params={"venue": "quotex_live"}, headers={"Authorization": f"Bearer {OTC_KEY}", "Accept": "application/json"}, timeout=15)
    DAILY_CALLS += 1
    response.raise_for_status()
    payload = response.json()
    body = payload.get("data", payload) if isinstance(payload, dict) else {}
    rows = body.get("symbols", []) if isinstance(body, dict) else []
    if not isinstance(rows, list): raise RuntimeError("Unexpected OTCharts Quotex live symbols response")
    symbols = [str(row.get("symbol", "")).strip() for row in rows if isinstance(row, dict) and row.get("isOtc") is False and row.get("open") is True and row.get("symbol")]
    if not symbols: raise RuntimeError("OTCharts currently reports no open Quotex real-market instruments")
    REAL_SYMBOL_CACHE.update({"symbols": symbols, "fetched_at": time.time()})
    return symbols
@app.get("/")
def home():
    response = app.make_response(render_template("index.html"))
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@app.get("/api/live")
def live():
    global latest
    interval = request.args.get("interval", "5min")
    if interval not in ("1min", "5min"):
        interval = "5min"
    try:
        available = get_open_otc_symbols()
        symbol = normalize_otc_symbol(request.args.get("symbol") or available[0])
        if symbol not in available:
            return jsonify({"error": "This Quotex OTC pair is not currently reported open by OTCharts"}), 400
        candles = fetch_market_candles(symbol, interval)
        signal, score, setup, reasons = analyze(candles)
        latest = {"signal": signal, "score": score, "symbol": symbol, "timeframe": interval,
            "setup": setup, "reasons": reasons + ["OTCharts Quotex OTC: latest fully closed candle"],
            "updated": time.time(), "price": candles[-1]["close"], "market": "QUOTEX OTC",
            "otc": True, "signal_time_ist": india_time_string(), "timezone": "UTC+05:30"}
        return jsonify(latest)
    except Exception as e:
        return jsonify({"error": str(e), "market": "QUOTEX OTC", "otc": True}), 502



def aggregate_closed_5m_from_1m(candles):
    """Build completed 5m OHLC bars from contiguous closed 1m candles."""
    groups = {}
    for row in candles:
        stamp = int(row["time"])
        bucket = (stamp // 300) * 300
        groups.setdefault(bucket, []).append(row)
    result = []
    for bucket, rows in sorted(groups.items()):
        rows = sorted(rows, key=lambda x: int(x["time"]))
        if len(rows) != 5 or [int(x["time"]) for x in rows] != [bucket+i*60 for i in range(5)]:
            continue
        if bucket + 300 > int(time.time()):
            continue
        aggregated = {
            "time": bucket, "open": float(rows[0]["open"]),
            "high": max(float(x["high"]) for x in rows),
            "low": min(float(x["low"]) for x in rows),
            "close": float(rows[-1]["close"])
        }
        if all(x.get("volume") is not None for x in rows):
            aggregated["volume"] = sum(float(x["volume"]) for x in rows)
        result.append(aggregated)
    return result


@app.get("/api/scan")
def scan():
    """Scan every open Quotex real-market instrument on the selected timeframe; signal-only."""
    # Candidate engine is fixed to closed 5m candles and 5m expiry.
    interval = "5min"
    market = request.args.get("market", "real").lower()
    if market == "otc":
        # Separate OTC test lane: same PDF 5m engine and 5m expiry as Real Market.
        # Scan up to eight OTC symbols per 5m bucket; keep OTC isolated from Real Market.
        bucket = int(time.time() // 300)
        cache_key = ("otc", "5min", bucket)
        if cache_key in SCAN_RESULT_CACHE:
            return jsonify(SCAN_RESULT_CACHE[cache_key])
        try:
            symbols = get_open_otc_symbols()
            active_pairs = choose_scan_pairs("5min", symbols)
        except Exception as e:
            return jsonify({"error": str(e), "market": "QUOTEX OTC",
                "scanned_pairs": [], "signals": [], "pair_status": [],
                "message": "OTC catalogue unavailable; no signals generated."}), 502
        rows, snapshots, errors = [], [], []
        for symbol in active_pairs:
            try:
                candles_5m = fetch_market_candles(symbol, "5min", venue="quotex")
                direction, score, reasons = analyze_5m_candlesticks(candles_5m)
                signal = direction if direction in ("BUY", "SELL") else "NO TRADE"
                row = {"symbol": symbol, "signal": signal, "score": score if signal != "NO TRADE" else 0,
                    "close_price": candles_5m[-1]["close"], "timeframe": "5min",
                    "expiry": "5 MINUTES", "reasons": reasons, "error": None}
                rows.append(row)
                snapshots.append({"symbol": symbol, "captured_at_utc": datetime.now(timezone.utc).isoformat(),
                    "price": candles_5m[-1]["close"], "candles_1m": [],
                    "candles_5m": candles_5m[-24:], "signal": signal, "score": row["score"]})
            except Exception as exc:
                row = {"symbol": symbol, "signal": "DATA ERROR", "score": 0,
                    "reasons": ["OTC candle data unavailable"], "error": str(exc)}
                rows.append(row); errors.append({"symbol": symbol, "error": str(exc)})
        signals = sorted([x for x in rows if x["signal"] in ("BUY", "SELL")],
                         key=lambda x: x["score"], reverse=True)
        result = {"market": "QUOTEX OTC", "otc": True, "market_open": True,
            "interval": "5min", "expiry": "5 MINUTES",
            "scanned_pairs": active_pairs, "active_pairs_this_scan": active_pairs,
            "signals": signals, "all_signal_count": len(signals),
            "pair_status": rows, "errors": errors, "pair_errors": errors,
            "count": len(signals), "display_limit": len(signals),
            "signal_basis": "LATEST FULLY CLOSED 5M CANDLES",
            "message": f"PDF 5m engine checked up to 8 rotating OTC pair(s); {len(active_pairs)} available this scan.",
            "live_snapshot": {"captured_at_utc": datetime.now(timezone.utc).isoformat(),
                "pairs": snapshots},
            "execution": "MANUAL_SIGNAL_ONLY",
            "api_budget": {"local_calls_today": DAILY_CALLS, "local_daily_budget": DAILY_BUDGET}}
        SCAN_RESULT_CACHE[cache_key] = result
        return jsonify(result)

    if False:  # Legacy OTC scanner disabled
        # Manual all-open-pair OTC scan; manual-only to respect the provider daily request budget.
        cache_key = ("otc_all", interval, int(time.time() // 55))
        if cache_key in SCAN_RESULT_CACHE:
            return jsonify(SCAN_RESULT_CACHE[cache_key])
        try:
            symbols = get_open_otc_symbols()
        except Exception as e:
            return jsonify({"error": str(e), "market": "QUOTEX OTC", "scanned_pairs": [], "signals": [], "pair_status": [], "message": "OTC catalogue unavailable; no signals generated."}), 502

        def scan_one_otc(symbol):
            try:
                candles_1m = fetch_market_candles(symbol, "1min", venue="quotex")
                candles_5m = fetch_market_candles(symbol, "5min", venue="quotex")
                if len(candles_1m) < 40 or len(candles_5m) < 40:
                    raise RuntimeError("Need at least 40 fresh closed candles on both 1m and 5m")
                trigger = candles_1m if interval == "1min" else candles_5m
                direction, score, setup, reasons = analyze_otc_strategy(candles_5m, trigger)
                volume_ok = False
                try:
                    volumes = [float(row["volume"]) for row in trigger[-21:]]
                    long_now = statistics.mean(volumes[-20:])
                    long_prev = statistics.mean(volumes[:-1][-20:])
                    if len(volumes) == 21 and long_now > 0 and long_prev > 0:
                        vo_now = (statistics.mean(volumes[-5:]) - long_now) / long_now
                        vo_prev = (statistics.mean(volumes[-6:-1]) - long_prev) / long_prev
                        volume_ok = vo_now > 0 and vo_now > vo_prev
                except (KeyError, TypeError, ValueError, ZeroDivisionError):
                    volume_ok = False
                if direction in ("BUY", "SELL") and not volume_ok:
                    direction, score = "NO TRADE", 0
                signal = direction if direction in ("BUY", "SELL") else "NO TRADE"
                return {"symbol": symbol, "signal": signal, "score": score if signal != "NO TRADE" else 0,
                        "close_price": trigger[-1]["close"], "setup": setup, "reasons": reasons,
                        "timeframe": interval, "expiry": "1 MINUTE" if interval == "1min" else "5 MINUTES",
                        "closed_candle_time": trigger[-1]["time"], "error": None}
            except Exception as exc:
                return {"symbol": symbol, "signal": "DATA ERROR", "score": 0, "reasons": ["Data unavailable"], "error": str(exc)}

        from concurrent.futures import ThreadPoolExecutor, as_completed
        rows = []
        with ThreadPoolExecutor(max_workers=5) as pool:
            futures = [pool.submit(scan_one_otc, symbol) for symbol in symbols]
            for future in as_completed(futures):
                rows.append(future.result())
        rows.sort(key=lambda item: item["symbol"])
        signals = [row for row in rows if row["signal"] in ("BUY", "SELL")]
        signals.sort(key=lambda item: item["score"], reverse=True)
        errors = [{"symbol": row["symbol"], "error": row["error"]} for row in rows if row.get("error")]
        response = {"market": "QUOTEX OTC", "otc": True, "market_open": True, "interval": interval,
                    "scanned_pairs": symbols, "active_pairs_this_scan": symbols, "signals": signals,
                    "all_signal_count": len(signals), "pair_status": rows, "errors": errors, "pair_errors": errors,
                    "count": len(signals), "display_limit": len(signals), "signal_basis": "LATEST FULLY CLOSED CANDLES",
                    "expiry": "1 MINUTE" if interval == "1min" else "5 MINUTES",
                    "execution": "MANUAL_QUOTEX_ONLY", "scan_mode": "MANUAL_ALL_OPEN_OTC_PAIRS",
                    "message": f"Scanned {len(symbols)} open OTC pairs. {len(signals)} directional signal(s); others are NO TRADE or data unavailable.",
                    "current_time_ist": india_time_string(), "timezone": "UTC+05:30",
                    "api_budget": {"local_calls_today": DAILY_CALLS, "local_daily_budget": DAILY_BUDGET}}
        SCAN_RESULT_CACHE[cache_key] = response
        return jsonify(response)

    if market != "real":
        return jsonify({"error": "Only Real Market scanning is enabled."}), 400

    venue = "quotex_live"
    market_label = "QUOTEX REAL MARKET"
    # Real Market only: scan every open instrument returned by the live catalogue.
    # Fixed 5m analysis and 5m expiry; do not fetch 1m candles.
    now_bucket = int(time.time() // 300)
    cache_key = (market, interval, now_bucket)
    if cache_key in SCAN_RESULT_CACHE:
        return jsonify(SCAN_RESULT_CACHE[cache_key])

    try:
        symbols = get_open_quotex_live_symbols()
        if not symbols:
            raise RuntimeError("OTCharts reports no open Real Market instruments.");
        active_pairs = choose_scan_pairs("5min", symbols)
    except Exception as e:
        return jsonify({
            "market": market_label, "market_open": False, "otc": False,
            "interval": interval, "scanned_pairs": [], "signals": [], "pair_status": [],
            "errors": [{"error": str(e)}], "count": 0,
            "message": market_label + " symbols unavailable; no signal generated.",
            "execution": "MANUAL_QUOTEX_ONLY", "current_time_ist": india_time_string()
        }), 502

    results, pair_status, errors, live_snapshots = [], [], [], []
    for symbol in active_pairs:
        try:
            candles_5m = fetch_market_candles(symbol, "5min", venue=venue)
            if len(candles_5m) < 30:
                raise RuntimeError("Need at least 30 fully closed 5-minute candles.")
            direction, score, reasons = analyze_5m_candlesticks(candles_5m)
            diagnostics = [{"pattern": reason} for reason in reasons]
            candles_1m = []
            price = candles_5m[-1]["close"]

            if market == "real":
                news = check_news(symbol)
                if news.get("blocked"):
                    direction, score = None, 0
                    reasons = [news.get("reason", "Forex Factory news blackout")]
                else:
                    reasons = list(reasons or []) + ["Forex Factory high/medium impact news filter: CLEAR"]

            signal = direction if direction in ("BUY", "SELL") else "NO TRADE"
            reasons = list(reasons or []) + [
                "OTCharts " + market_label + ": latest fully CLOSED " + interval + " candles"
            ]
            snapshot = {
                "symbol": symbol, "captured_at_utc": datetime.now(timezone.utc).isoformat(),
                "price": price, "candles_1m": candles_1m[-24:],
                "candles_5m": candles_5m[-24:], "concepts": diagnostics,
                "signal": signal, "score": score if signal in ("BUY", "SELL") else 0
            }
            live_snapshots.append(snapshot)
            pair_status.append({
                "symbol": symbol, "signal": signal, "score": score if signal != "NO TRADE" else 0,
                "close_price": price, "closed_candle_time": (candles_1m if interval == "1min" else candles_5m)[-1]["time"],
                "reasons": reasons, "concepts": diagnostics
            })
            if signal in ("BUY", "SELL"):
                results.append({
                    "signal": signal, "score": score, "symbol": symbol,
                    "timeframe": interval, "interval": interval, "reasons": reasons,
                    "price": price, "close_price": price,
                    "closed_candle_time": (candles_1m if interval == "1min" else candles_5m)[-1]["time"],
                    "updated": time.time(), "signal_time_ist": india_time_string(),
                    "entry": "NEXT " + ("1-MINUTE" if interval == "1min" else "5-MINUTE") + " CANDLE",
                    "expiry": "1 MINUTE" if interval == "1min" else "5 MINUTES",
                    "execution": "MANUAL_QUOTEX_ONLY", "timezone": "UTC+05:30",
                    "market": market_label, "analysis_timeframe": interval,
                    "concepts": diagnostics
                })
        except Exception as e:
            errors.append({"symbol": symbol, "error": str(e)})
            pair_status.append({"symbol": symbol, "signal": "NO TRADE", "score": 0,
                                "reasons": ["Data unavailable: " + str(e)]})

    results.sort(key=lambda row: row.get("score", 0), reverse=True)
    top_result = results[:1]
    message = (
        f"{len(active_pairs)} Real Market pairs scanned (maximum 8). Strongest qualifying setup selected."
        if top_result else
        ("Data unavailable for one or more pairs; check errors below." if errors
         else f"{len(active_pairs)} Real Market pairs scanned (maximum 8). No qualifying setup — NO TRADE.")
    )
    response = {
        "market": market_label, "market_open": True, "otc": False,
        "interval": interval, "scanned_pairs": active_pairs,
        "active_pairs_this_scan": active_pairs, "signals": top_result,
        "all_signal_count": len(results), "pair_status": pair_status,
        "errors": errors, "pair_errors": errors, "count": len(top_result),
        "current_time_ist": india_time_string(), "timezone": "UTC+05:30",
        "display_limit": 1, "signal_basis": "LATEST FULLY CLOSED " + interval + " CANDLE",
        "entry": "NEXT 1-MINUTE CANDLE" if interval == "1min" else "NEXT 5-MINUTE CANDLE",
        "expiry": "1 MINUTE" if interval == "1min" else "5 MINUTES",
        "analysis_timeframe": interval, "one_signal_per_closed_candle": True,
        "scan_cadence_seconds": 300,
        "live_snapshot": {
            "captured_at_utc": datetime.now(timezone.utc).isoformat(),
            "venue": venue, "intervals": ["5min"], "pairs": live_snapshots
        },
        "api_budget": {"local_calls_today": DAILY_CALLS, "local_daily_budget": DAILY_BUDGET},
        "message": message
    }
    SCAN_RESULT_CACHE[cache_key] = response
    if len(SCAN_RESULT_CACHE) > 100:
        for old_key in sorted(SCAN_RESULT_CACHE, key=lambda k: k[-1])[:-50]:
            SCAN_RESULT_CACHE.pop(old_key, None)
    return jsonify(response)


def parse_historical_candles(rows, interval):
    """Keep timestamps for historical replay; unlike live candles, history need not be fresh."""
    sec = interval_seconds(interval)
    now_ts = int(datetime.now(timezone.utc).timestamp())
    parsed = []
    for item in rows if isinstance(rows, list) else []:
        try:
            raw = item.get("time", item.get("datetime"))
            if raw is None:
                continue
            if isinstance(raw, (int, float)) or str(raw).strip().isdigit():
                stamp = float(raw)
                if stamp > 10_000_000_000:
                    stamp /= 1000.0
                stamp = int(stamp)
            else:
                dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                stamp = int(dt.timestamp())
            # Never include the currently forming candle in a historical replay.
            if stamp + sec > now_ts:
                continue
            row = {"time": stamp, "open": f(item["open"]), "high": f(item["high"]),
                   "low": f(item["low"]), "close": f(item["close"])}
            for volume_key in ("volume", "tick_volume", "tickVolume", "vol"):
                if item.get(volume_key) is not None:
                    row["volume"] = f(item[volume_key])
                    break
            parsed.append(row)
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    parsed.sort(key=lambda x: x["time"])
    # De-duplicate timestamps and reject malformed OHLC bars.
    unique = {}
    for row in parsed:
        if row["high"] >= max(row["open"], row["close"], row["low"]) and row["low"] <= min(row["open"], row["close"], row["high"]):
            unique[row["time"]] = row
    return [unique[t] for t in sorted(unique)]


def fetch_otc_history(symbol, interval, limit=5000):
    """One historical request per timeframe; never poll history on a timer."""
    global DAILY_CALLS
    if not OTC_KEY:
        raise RuntimeError("OTCHARTS_API_KEY is missing from Render Environment")
    if not _refresh_allowed():
        raise RuntimeError(_credit_safe_error())
    response = requests.get(
        "https://otcharts.com/v1/candles",
        params={"venue": "quotex", "symbol": normalize_otc_symbol(symbol),
                "tf": str(interval_seconds(interval)), "limit": min(max(int(limit), 100), 5000)},
        headers={"Authorization": f"Bearer {OTC_KEY}", "Accept": "application/json"},
        timeout=30
    )
    DAILY_CALLS += 1
    response.raise_for_status()
    payload = response.json()
    body = payload.get("data", payload) if isinstance(payload, dict) else {}
    rows = body.get("candles", []) if isinstance(body, dict) else []
    if not isinstance(rows, list):
        raise RuntimeError("OTCharts returned an unexpected historical-candles response")
    candles = parse_historical_candles(rows, interval)
    if len(candles) < 80:
        raise RuntimeError(f"Only {len(candles)} historical {interval} candles received; at least 80 are needed")
    return candles, (body.get("gaps") or {}) if isinstance(body, dict) else {}


def run_otc_backtest(candles_5m, candles_1m):
    """Walk-forward replay: each decision sees only candles closed at that moment."""
    trades = []
    wins = losses = ties = 0
    for i in range(40, len(candles_1m) - 1):
        decision_close_time = candles_1m[i]["time"] + 60
        closed_5m = [bar for bar in candles_5m if bar["time"] + 300 <= decision_close_time]
        if len(closed_5m) < 40:
            continue
        signal, score, setup, reasons = analyze_otc_strategy(closed_5m[-100:], candles_1m[max(0, i-99):i+1])
        if signal not in ("BUY", "SELL"):
            continue
        entry_bar = candles_1m[i+1]
        # Skip a missing-minute gap; it is not a valid one-minute expiry candle.
        if entry_bar["time"] != candles_1m[i]["time"] + 60:
            continue
        entry = entry_bar["open"]
        exit_price = entry_bar["close"]
        if exit_price == entry:
            outcome = "TIE"
            ties += 1
        elif (signal == "BUY" and exit_price > entry) or (signal == "SELL" and exit_price < entry):
            outcome = "WIN"
            wins += 1
        else:
            outcome = "LOSS"
            losses += 1
        trades.append({
            "signal_time": datetime.fromtimestamp(candles_1m[i]["time"], timezone.utc).isoformat(),
            "symbol": "OTC",
            "signal": signal, "score": score, "setup": setup,
            "entry": entry, "exit": exit_price, "outcome": outcome
        })
    decisive = wins + losses
    return {
        "total_signals": len(trades), "wins": wins, "losses": losses, "ties": ties,
        "win_rate": round((wins / decisive) * 100, 2) if decisive else 0,
        "max_consecutive_losses": max_consecutive_losses(trades),
        "trades": trades[-200:]
    }



def fetch_real_history(symbol, interval, limit=5000):
    """Fetch historical Quotex real-market candles for price-action replay."""
    global DAILY_CALLS
    symbol = str(symbol or "").strip().upper()
    if not symbol:
        raise ValueError("Choose a real-market symbol, e.g. EURUSD")
    if not OTC_KEY:
        raise RuntimeError("OTCHARTS_API_KEY is missing from Render Environment")
    if not _refresh_allowed():
        raise RuntimeError(_credit_safe_error())
    response = requests.get(
        "https://otcharts.com/v1/candles",
        params={"venue": "quotex_live", "symbol": symbol,
                "tf": str(interval_seconds(interval)), "limit": min(max(int(limit), 100), 5000)},
        headers={"Authorization": f"Bearer {OTC_KEY}", "Accept": "application/json"},
        timeout=30
    )
    DAILY_CALLS += 1
    response.raise_for_status()
    payload = response.json()
    body = payload.get("data", payload) if isinstance(payload, dict) else {}
    rows = body.get("candles", []) if isinstance(body, dict) else []
    candles = parse_historical_candles(rows, interval)
    if len(candles) < 80:
        raise RuntimeError(f"Only {len(candles)} historical real-market {interval} candles received; at least 80 are required")
    return candles, (body.get("gaps") or {}) if isinstance(body, dict) else {}


def run_real_price_action_backtest(candles_5m, candles_1m):
    """Walk-forward replay of the live multi-strategy confluence engine."""
    trades = []
    if len(candles_1m) < 100 or len(candles_5m) < 60:
        raise RuntimeError("Insufficient history for multi-strategy replay")
    five_pointer = 0
    closed5 = []
    start_ts, end_ts = candles_1m[0]["time"], candles_1m[-1]["time"]
    span = max(1, end_ts - start_ts)
    for i in range(59, len(candles_1m) - 5):
        decision_close = candles_1m[i]["time"] + 60
        while five_pointer < len(candles_5m) and candles_5m[five_pointer]["time"] + 300 <= decision_close:
            closed5.append(candles_5m[five_pointer])
            five_pointer += 1
        if len(closed5) < 60:
            continue
        if not all(candles_1m[j]["time"] == candles_1m[j - 1]["time"] + 60 for j in range(i + 1, i + 6)):
            continue
        direction, score, reasons = strategy_real_market_confluence(
            closed5[-180:], candles_1m[max(0, i - 119):i + 1]
        )
        if direction not in ("BUY", "SELL"):
            continue
        entry_bar, exit_bar = candles_1m[i + 1], candles_1m[i + 5]
        entry, exit_price = entry_bar["open"], exit_bar["close"]
        outcome = "TIE" if exit_price == entry else (
            "WIN" if ((direction == "BUY" and exit_price > entry) or (direction == "SELL" and exit_price < entry)) else "LOSS"
        )
        position = (candles_1m[i]["time"] - start_ts) / span
        split = "development" if position < .60 else ("validation" if position < .80 else "test")
        trades.append({
            "signal_time_utc": datetime.fromtimestamp(candles_1m[i]["time"], timezone.utc).isoformat(),
            "direction": direction, "score": score, "entry": entry, "exit": exit_price,
            "outcome": outcome, "split": split, "setup": "Multi-strategy confluence", "reasons": reasons,
        })
    def metrics(rows):
        wins = sum(x["outcome"] == "WIN" for x in rows)
        losses = sum(x["outcome"] == "LOSS" for x in rows)
        ties = sum(x["outcome"] == "TIE" for x in rows)
        decisive = wins + losses
        return {
            "trades": len(rows), "wins": wins, "losses": losses, "ties": ties,
            "win_rate_ex_ties_percent": round(100 * wins / decisive, 2) if decisive else None,
            "estimated_net_per_unit_stake_at_92pct_payout": round(wins * .92 - losses, 4),
        }
    return {
        "total_trades": len(trades), "overall": metrics(trades),
        "splits": {name: metrics([x for x in trades if x["split"] == name]) for name in ("development", "validation", "test")},
        "max_consecutive_losses": max_consecutive_losses(trades), "trades": trades[-200:],
        "note": "Multi-strategy confluence replay; live Forex Factory news filter is not included in historical results. Candle-close approximation; spread/slippage/news not modeled."
    }


@app.get("/api/assistant/snapshot")
def assistant_public_snapshot():
    """Public read-only view of the most recent dashboard scan; never calls OTCharts."""
    now = time.time()
    candidates = [
        (key, value) for key, value in SCAN_RESULT_CACHE.items()
        if isinstance(key, tuple) and len(key) >= 3 and key[0] == "real"
        and isinstance(value, dict) and isinstance(value.get("live_snapshot"), dict)
        and value.get("live_snapshot", {}).get("pairs")
    ]
    if not candidates:
        return jsonify({"ok": False, "status": "waiting", "error": "No cached real-market scan yet. Keep the bot dashboard open and wait for the next auto-scan."}), 503

    key, scan = max(candidates, key=lambda item: item[0][-1])
    age_seconds = max(0, now - float(key[-1]) * 60)
    if age_seconds > 150:
        return jsonify({"ok": False, "status": "stale", "age_seconds": round(age_seconds),
                        "error": "Cached scan is older than 150 seconds. Keep the dashboard open for a fresh scan."}), 503

    snapshot = scan["live_snapshot"]
    pair = snapshot["pairs"][-1]
    status = next((row for row in scan.get("pair_status", [])
                   if row.get("symbol") == pair.get("symbol")), {})
    payload = {
        "ok": True,
        "source": "cached_dashboard_scan",
        "market": "QUOTEX REAL MARKET",
        "venue": snapshot.get("venue", "quotex_live"),
        "captured_at_utc": pair.get("captured_at_utc") or snapshot.get("captured_at_utc"),
        "age_seconds": round(age_seconds, 1),
        "symbol": pair.get("symbol"),
        "price": pair.get("price"),
        "intervals": snapshot.get("intervals", ["1min", "5min"]),
        "candles_1m": pair.get("candles_1m", []),
        "candles_5m": pair.get("candles_5m", []),
        "signal": status.get("signal", "NO TRADE"),
        "score": status.get("score", 0),
        "setup": status.get("setup", "Waiting"),
        "reasons": status.get("reasons", []),
        "entry": scan.get("entry", "NEXT 1-MINUTE CANDLE"),
        "expiry": scan.get("expiry", "5 MINUTES"),
        "execution": "MANUAL_QUOTEX_ONLY",
        "note": "Read-only cached scan. This endpoint does not call OTCharts or expose credentials."
    }
    response = jsonify(payload)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


@app.get("/api/assistant/live")
def assistant_live_feed():
    """Read-only, token-protected fresh Quotex real-market snapshot for the assistant."""
    supplied = request.args.get("access_token", "")
    if not LIVE_DATA_ACCESS_TOKEN or not hmac.compare_digest(supplied, LIVE_DATA_ACCESS_TOKEN):
        return jsonify({"ok": False, "error": "unauthorized"}), 401

    symbol = str(request.args.get("symbol", "")).strip().upper()
    try:
        symbols = get_open_quotex_live_symbols()
        if symbol:
            if symbol not in symbols:
                return jsonify({"ok": False, "error": "Symbol is not currently open on Quotex real market", "symbol": symbol}), 400
        else:
            # Rotate one open instrument per minute, matching the dashboard scan model.
            bucket = int(time.time() // 60)
            symbol = symbols[bucket % len(symbols)]

        candles_5m = fetch_market_candles(symbol, "5min", force_refresh=True, venue="quotex_live")
        if len(candles_5m) < 30:
            raise RuntimeError("Need at least 30 fully closed 5-minute candles.")
        news = check_news(symbol)
        if news.get("blocked"):
            signal, score, setup = "NO TRADE", 0, "Forex Factory news blackout"
            reasons = [news.get("reason", "News blackout active")]
        else:
            signal, score, reasons = analyze_5m_candlesticks(candles_5m)
            setup = "PDF candlestick confirmation" if signal in ("BUY", "SELL") else "Waiting for confirmation"
            reasons = list(reasons or []) + ["Forex Factory high/medium impact news filter: CLEAR"]

        captured = datetime.now(timezone.utc).isoformat()
        payload = {
            "ok": True,
            "market": "QUOTEX REAL MARKET",
            "venue": "quotex_live",
            "symbol": symbol,
            "captured_at_utc": captured,
            "price": candles_5m[-1]["close"],
            "intervals": ["5min"],
            "candles_5m": candles_5m[-30:],
            "signal": signal if signal in ("BUY", "SELL") else "NO TRADE",
            "score": score,
            "setup": setup,
            "reasons": reasons,
            "news": {"blocked": bool(news.get("blocked")), "reason": news.get("reason", "")},
            "entry": "NEXT 5-MINUTE CANDLE",
            "expiry": "5 MINUTES",
            "execution": "MANUAL_QUOTEX_ONLY",
            "api_budget": {"local_calls_today": DAILY_CALLS, "local_daily_budget": DAILY_BUDGET}
        }
        response = jsonify(payload)
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        return response
    except Exception as e:
        response = jsonify({"ok": False, "error": str(e), "market": "QUOTEX REAL MARKET"})
        response.status_code = 502
        response.headers["Cache-Control"] = "no-store"
        return response


@app.get("/api/news/status")
def forex_factory_news_status():
    refresh_calendar()
    return jsonify(news_status())


@app.get("/api/backtest/real")
def real_price_action_backtest():
    symbol=request.args.get("symbol","EURUSD").strip().upper()
    try:
        limit=min(max(int(request.args.get("limit","5000")),100),5000)
        candles5,gaps5=fetch_real_history(symbol,"5min",limit)
        result=backtest_5m(candles5)
        if "error" in result:
            return jsonify({"ok":False,"error":result["error"],"market":"QUOTEX REAL MARKET"}),422
        result.update({"ok":True,"market":"QUOTEX REAL MARKET","symbol":symbol,
            "strategy":"PDF-based Japanese candlestick patterns; strict confirmation",
            "timeframe":"5 minutes",
            "expiry":"5 minutes (next 5m candle open to its close)",
            "candles":{"5min":len(candles5)},
            "history_start_utc":datetime.fromtimestamp(candles5[0]["time"],timezone.utc).isoformat(),
            "history_end_utc":datetime.fromtimestamp(candles5[-1]["time"],timezone.utc).isoformat(),
            "provider_gaps":{"5min":gaps5},
            "payout_used":None,
            "note":"Research-only candle replay; no payout assumed. Validate with untouched test split before any live use."})
        return jsonify(result)
    except (ValueError,RuntimeError,requests.RequestException) as e:
        return jsonify({"ok":False,"error":str(e),"market":"QUOTEX REAL MARKET"}),502


def max_consecutive_losses(trades):
    longest = current = 0
    for trade in trades:
        if trade["outcome"] == "LOSS":
            current += 1
            longest = max(longest, current)
        else:
            current = 0
    return longest


@app.get("/api/backtest/otc")
def otc_backtest():
    symbol = request.args.get("symbol", "EURUSD_otc")
    try:
        symbol = normalize_otc_symbol(symbol)
        limit = min(max(int(request.args.get("limit", "5000")), 100), 5000)
        candles5, gaps5 = fetch_otc_history(symbol, "5min", limit)
        result = backtest_5m(candles5)
        if "error" in result:
            return jsonify({"ok": False, "error": result["error"], "market": "QUOTEX OTC"}), 422
        result.update({"ok": True, "market": "QUOTEX OTC", "symbol": symbol,
            "strategy": "Same PDF-based Japanese candlestick engine as Real Market",
            "timeframe": "5 minutes", "expiry": "5 minutes (next 5m candle open to close)",
            "candles": {"5min": len(candles5)},
            "history_start_utc": datetime.fromtimestamp(candles5[0]["time"], timezone.utc).isoformat(),
            "history_end_utc": datetime.fromtimestamp(candles5[-1]["time"], timezone.utc).isoformat(),
            "provider_gaps": {"5min": gaps5}, "api_requests_used": 1, "payout_used": None,
            "note": "OTC results are kept separate from Real Market. Candle-only research replay; no payout assumed."})
        for trade in result["trades"]:
            trade["symbol"] = symbol
        return jsonify(result)
    except (ValueError, RuntimeError, requests.RequestException) as e:
        return jsonify({"ok": False, "error": str(e), "market": "QUOTEX OTC"}), 502


@app.post("/api/tradingview")
def tradingview():
    if request.headers.get("X-Bot-Token") != TV_TOKEN:
        return jsonify({"error": "unauthorized"}), 401

    global latest
    payload = request.get_json(silent=True) or {}
    latest.update(payload)
    latest["updated"] = time.time()
    return jsonify({"ok": True})


@app.get("/api/latest")
def get_latest():
    return jsonify(latest)
@app.get("/api/otcharts/health")
def otcharts_health():
    """Safe live-feed diagnostic: exposes counts and timestamps, never the API key."""
    key = os.getenv("OTCHARTS_API_KEY", "").strip()
    if not key:
        return jsonify({"ok": False, "error": "OTCHARTS_API_KEY missing"}), 500
    symbol = request.args.get("symbol", "USDNGN_otc")
    tf = request.args.get("tf", "60")
    if tf not in ("60", "300"):
        return jsonify({"ok": False, "error": "Use tf=60 or tf=300"}), 400
    try:
        headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
        sr = requests.get("https://otcharts.com/v1/symbols",
            params={"venue": "quotex"}, headers=headers, timeout=15)
        sr.raise_for_status()
        sp = sr.json()
        symbol_body = sp.get("data", sp) if isinstance(sp, dict) else {}
        symbol_rows = symbol_body.get("symbols", []) if isinstance(symbol_body, dict) else []
        selected = next((x for x in symbol_rows if isinstance(x, dict) and x.get("symbol") == symbol), None)
        cr = requests.get("https://otcharts.com/v1/candles",
            params={"venue": "quotex", "symbol": symbol, "tf": tf, "limit": 100},
            headers=headers, timeout=15)
        cr.raise_for_status()
        cp = cr.json()
        candle_body = cp.get("data", cp) if isinstance(cp, dict) else {}
        rows = candle_body.get("candles", []) if isinstance(candle_body, dict) else []
        interval = "1min" if tf == "60" else "5min"
        closed = completed_candles(rows if isinstance(rows, list) else [], interval)
        gaps = candle_body.get("gaps", {}) if isinstance(candle_body, dict) else {}
        return jsonify({
            "ok": bool(selected and selected.get("isOtc") is True and selected.get("open") is True),
            "venue": "quotex", "symbol": symbol, "tf_seconds": int(tf),
            "symbol_found": selected is not None,
            "is_otc": selected.get("isOtc") if selected else None,
            "broker_reports_open": selected.get("open") if selected else None,
            "raw_candles": len(rows) if isinstance(rows, list) else 0,
            "closed_fresh_candles": len(closed), "minimum_required": 40,
            "latest_closed_close": closed[-1]["close"] if closed else None,
            "latest_closed_candle_available": bool(closed),
            "gaps": gaps,
            "ready_for_signal_analysis": bool(selected and selected.get("isOtc") is True
                and selected.get("open") is True and len(closed) >= 40
                and not int((gaps or {}).get("missingBars") or 0)),
            "api_status": {"symbols": sr.status_code, "candles": cr.status_code}
        })
    except requests.RequestException as e:
        return jsonify({"ok": False, "error": type(e).__name__, "details": str(e)}), 502
    except (ValueError, TypeError, KeyError) as e:
        return jsonify({"ok": False, "error": "Unexpected OTCharts response", "details": str(e)}), 502


@app.get("/api/otcharts/test")
def otcharts_test():
    key = os.getenv("OTCHARTS_API_KEY", "").strip()

    if not key:
        return jsonify({
            "ok": False,
            "error": "OTCHARTS_API_KEY missing"
        }), 500

    try:
        response = requests.get(
            "https://otcharts.com/v1/venues",
            headers={
                "Authorization": f"Bearer {key}",
                "Accept": "application/json"
            },
            timeout=20
        )

        try:
            data = response.json()
        except ValueError:
            data = {"message": response.text[:500]}

        return jsonify({
            "ok": response.ok,
            "status": response.status_code,
            "data": data
        }), response.status_code

    except requests.RequestException as e:
        return jsonify({
            "ok": False,
            "error": type(e).__name__,
            "details": str(e)
        }), 502

@app.get("/api/otcharts/symbols")
def otcharts_symbols():
    key = os.getenv("OTCHARTS_API_KEY", "").strip()

    if not key:
        return jsonify({"ok": False, "error": "OTCHARTS_API_KEY missing"}), 500

    try:
        r = requests.get(
            "https://otcharts.com/v1/symbols",
            params={"venue": "quotex"},
            headers={
                "Authorization": f"Bearer {key}",
                "Accept": "application/json"
            },
            timeout=15
        )

        try:
            data = r.json()
        except ValueError:
            data = {"error": "Non-JSON response"}

        return jsonify({
            "ok": r.ok,
            "status": r.status_code,
            "data": data
        }), r.status_code

    except requests.RequestException:
        return jsonify({
            "ok": False,
            "error": "OTCharts connection failed"
        }), 502
@app.get("/api/otcharts/candles")
def otcharts_candles():
    key = os.getenv("OTCHARTS_API_KEY", "").strip()

    if not key:
        return jsonify({"ok": False, "error": "API key missing"}), 500

    symbol = request.args.get("symbol", "USDNGN_otc")
    tf = request.args.get("tf", "60")

    if tf not in ("60", "300"):
        return jsonify({"ok": False, "error": "Use tf=60 or tf=300"}), 400

    try:
        r = requests.get(
            "https://otcharts.com/v1/candles",
            params={
                "venue": "quotex",
                "symbol": symbol,
                "tf": tf,
                "limit": 100
            },
            headers={
                "Authorization": f"Bearer {key}",
                "Accept": "application/json"
            },
            timeout=15
        )

        try:
            data = r.json()
        except ValueError:
            data = {"error": "Invalid API response"}

        return jsonify({
            "ok": r.ok,
            "status": r.status_code,
            "data": data
        }), r.status_code

    except requests.RequestException:
        return jsonify({"ok": False, "error": "Connection failed"}), 502
@app.get("/api/otcharts/quotex-live-symbols")
def otcharts_quotex_live_symbols():
    """Diagnostic only: inspect the separate Quotex live book without changing OTC signals."""
    key = os.getenv("OTCHARTS_API_KEY", "").strip()
    if not key:
        return jsonify({"ok": False, "error": "OTCHARTS_API_KEY missing"}), 500
    try:
        r = requests.get(
            "https://otcharts.com/v1/symbols",
            params={"venue": "quotex_live"},
            headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
            timeout=15
        )
        try:
            data = r.json()
        except ValueError:
            data = {"error": "Non-JSON response", "body": r.text[:500]}
        return jsonify({"ok": r.ok, "status": r.status_code, "venue": "quotex_live", "data": data}), r.status_code
    except requests.RequestException as e:
        return jsonify({"ok": False, "error": type(e).__name__, "details": str(e)}), 502


@app.get("/api/otcharts/quotex-live-candles")
def otcharts_quotex_live_candles():
    """Diagnostic only: fetch candles from Quotex live book; does not generate signals."""
    key = os.getenv("OTCHARTS_API_KEY", "").strip()
    if not key:
        return jsonify({"ok": False, "error": "OTCHARTS_API_KEY missing"}), 500
    symbol = request.args.get("symbol", "").strip()
    tf = request.args.get("tf", "60")
    if not symbol:
        return jsonify({"ok": False, "error": "Provide symbol exactly as returned by the live symbols endpoint"}), 400
    if tf not in ("60", "300"):
        return jsonify({"ok": False, "error": "Use tf=60 or tf=300"}), 400
    try:
        r = requests.get(
            "https://otcharts.com/v1/candles",
            params={"venue": "quotex_live", "symbol": symbol, "tf": tf, "limit": 100},
            headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
            timeout=15
        )
        try:
            data = r.json()
        except ValueError:
            data = {"error": "Non-JSON response", "body": r.text[:500]}
        return jsonify({"ok": r.ok, "status": r.status_code, "venue": "quotex_live", "symbol": symbol, "data": data}), r.status_code
    except requests.RequestException as e:
        return jsonify({"ok": False, "error": type(e).__name__, "details": str(e)}), 502



# ---------------- OTC RESEARCH BACKTEST (isolated from live signal engine) ----------------
OTC_RESEARCH_CACHE = {"created_at": 0, "result": None}
OTC_RESEARCH_CACHE_TTL = 6 * 60 * 60


def _research_parse_payout(value):
    """Return a numeric percentage only when the provider value is unambiguous."""
    if value is None:
        return None
    try:
        if isinstance(value, str):
            cleaned = value.strip().replace("%", "").replace(",", ".")
            if not cleaned:
                return None
            number = float(cleaned)
        else:
            number = float(value)
        return number if 1 <= number <= 100 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _research_find_gaps(candles, interval_seconds_value):
    """Detect timestamp gaps independently of provider-supplied gap metadata."""
    gaps = []
    for previous, current in zip(candles, candles[1:]):
        delta = int(current["time"]) - int(previous["time"])
        if delta != interval_seconds_value:
            gaps.append({
                "after_utc": datetime.fromtimestamp(previous["time"], timezone.utc).isoformat(),
                "before_utc": datetime.fromtimestamp(current["time"], timezone.utc).isoformat(),
                "missing_bars_estimate": max(0, delta // interval_seconds_value - 1)
            })
    return gaps


def _research_trade_metrics(trades, payout_percent=None):
    wins = sum(1 for t in trades if t["outcome"] == "WIN")
    losses = sum(1 for t in trades if t["outcome"] == "LOSS")
    ties = sum(1 for t in trades if t["outcome"] == "TIE")
    decisive = wins + losses
    win_rate = round(wins * 100.0 / decisive, 2) if decisive else None
    payout = _research_parse_payout(payout_percent)
    breakeven = round(100.0 / (1.0 + payout / 100.0), 2) if payout is not None else None
    expected_value = round((wins * payout / 100.0 - losses) / len(trades), 4) if payout is not None and trades else None
    return {
        "trades": len(trades), "wins": wins, "losses": losses, "ties": ties,
        "win_rate_ex_ties_percent": win_rate,
        "max_consecutive_losses": max_consecutive_losses(trades),
        "payout_percent": payout, "breakeven_win_rate_percent": breakeven,
        "estimated_net_return_per_unit_stake": expected_value
    }


def _research_replay_pair(candles_5m, candles_1m, symbol, payout):
    """Walk-forward replay; signal is evaluated at each closed 1m bar."""
    signals = []
    if len(candles_1m) < 80 or len(candles_5m) < 40:
        return {"error": "Insufficient history", "candles_1m": len(candles_1m), "candles_5m": len(candles_5m)}

    start_ts = candles_1m[0]["time"]
    end_ts = candles_1m[-1]["time"]
    span = max(1, end_ts - start_ts)
    five_min_pointer = 0
    closed_5m = []
    for i in range(39, len(candles_1m) - 5):
        decision_close = candles_1m[i]["time"] + 60
        while five_min_pointer < len(candles_5m) and candles_5m[five_min_pointer]["time"] + 300 <= decision_close:
            closed_5m.append(candles_5m[five_min_pointer])
            five_min_pointer += 1
        if len(closed_5m) < 40:
            continue
        # Require exact minute continuity from decision to the 5m expiry close.
        contiguous = all(candles_1m[j]["time"] == candles_1m[j-1]["time"] + 60 for j in range(i+1, i+6))
        if not contiguous:
            continue
        signal, score, setup, reasons = analyze_otc_strategy(closed_5m[-100:], candles_1m[max(0, i-99):i+1])
        if signal not in ("BUY", "SELL"):
            continue
        entry = candles_1m[i+1]["open"]
        signal_ts = candles_1m[i]["time"]
        split_position = (signal_ts - start_ts) / span
        split = "development" if split_position < 0.60 else ("validation" if split_position < 0.80 else "test")
        row = {
            "signal_time_utc": datetime.fromtimestamp(signal_ts, timezone.utc).isoformat(),
            "symbol": symbol, "direction": signal, "score": score, "setup": setup,
            "entry": entry, "split": split, "outcomes": {}
        }
        for expiry_name, exit_index in (("1m", i+1), ("5m", i+5)):
            exit_price = candles_1m[exit_index]["close"]
            if exit_price == entry:
                outcome = "TIE"
            elif (signal == "BUY" and exit_price > entry) or (signal == "SELL" and exit_price < entry):
                outcome = "WIN"
            else:
                outcome = "LOSS"
            row["outcomes"][expiry_name] = {
                "outcome": outcome, "exit": exit_price,
                "entry_time_utc": datetime.fromtimestamp(candles_1m[i+1]["time"], timezone.utc).isoformat(),
                "expiry_close_time_utc": datetime.fromtimestamp(candles_1m[exit_index]["time"] + 60, timezone.utc).isoformat()
            }
        signals.append(row)

    summaries = {}
    for expiry_name in ("1m", "5m"):
        signal_trades = []
        executable_trades = []
        busy_until = -1
        # Keep indices so execution-level simulation only takes one active trade per pair.
        signal_by_timestamp = {
            int(datetime.fromisoformat(row["signal_time_utc"]).timestamp()): row
            for row in signals
        }
        for index, bar in enumerate(candles_1m):
            row = signal_by_timestamp.get(int(bar["time"]))
            if row is None:
                continue
            outcome = row["outcomes"][expiry_name]["outcome"]
            signal_dt = datetime.fromisoformat(row["signal_time_utc"])
            hour = signal_dt.hour
            session = "Asia" if 0 <= hour < 7 else ("London" if 7 <= hour < 13 else ("New York" if 13 <= hour < 21 else "Rollover"))
            trade = {"outcome": outcome, "setup": row["setup"], "split": row["split"], "session": session}
            signal_trades.append(trade)
            expiry_index = index + (1 if expiry_name == "1m" else 5)
            # A new signal at the previous trade's expiry close can enter the next candle.
            if index >= busy_until:
                executable_trades.append(trade)
                busy_until = expiry_index

        split_metrics = {}
        for split_name in ("development", "validation", "test"):
            split_metrics[split_name] = {
                "signal_level": _research_trade_metrics([t for t in signal_trades if t["split"] == split_name], payout),
                "one_active_trade_per_pair": _research_trade_metrics([t for t in executable_trades if t["split"] == split_name], payout)
            }
        session_metrics = {}
        for session_name in ("Asia", "London", "New York", "Rollover"):
            session_metrics[session_name] = {
                "signal_level": _research_trade_metrics([t for t in signal_trades if t["session"] == session_name], payout),
                "one_active_trade_per_pair": _research_trade_metrics([t for t in executable_trades if t["session"] == session_name], payout)
            }
        summaries[expiry_name] = {
            "signal_level": _research_trade_metrics(signal_trades, payout),
            "one_active_trade_per_pair": _research_trade_metrics(executable_trades, payout),
            "chronological_splits": split_metrics,
            "session_metrics_utc": session_metrics
        }
    return {
        "candles_1m": len(candles_1m), "candles_5m": len(candles_5m),
        "history_start_utc": datetime.fromtimestamp(start_ts, timezone.utc).isoformat(),
        "history_end_utc": datetime.fromtimestamp(end_ts, timezone.utc).isoformat(),
        "signals": len(signals), "results": summaries,
        "sample_trades": signals[-25:]
    }



# Research jobs run in a background thread so browser/proxy request timeouts do not
# terminate long all-symbol audits. Jobs are in-memory and tied to this web process.
OTC_RESEARCH_JOBS = {}
OTC_RESEARCH_JOBS_LOCK = threading.Lock()


def _research_token_valid():
    expected = os.getenv("OTC_RESEARCH_TOKEN", "").strip()
    supplied = request.headers.get("X-Research-Token", "").strip()
    return bool(expected and supplied and secrets.compare_digest(supplied, expected))


def _research_job_worker(job_id, token):
    try:
        with app.test_request_context(
            "/api/research/otc",
            headers={"X-Research-Token": token}
        ):
            response = app.make_response(otc_research_backtest())
            payload = response.get_json(silent=True) or {"ok": False, "error": "Invalid research response"}
            with OTC_RESEARCH_JOBS_LOCK:
                OTC_RESEARCH_JOBS[job_id].update({
                    "status": "completed" if response.status_code < 400 and payload.get("ok") else "failed",
                    "result": payload,
                    "http_status": response.status_code,
                    "finished_at": time.time()
                })
    except Exception as exc:
        with OTC_RESEARCH_JOBS_LOCK:
            if job_id in OTC_RESEARCH_JOBS:
                OTC_RESEARCH_JOBS[job_id].update({
                    "status": "failed",
                    "result": {"ok": False, "error": type(exc).__name__ + ": " + str(exc)[:240]},
                    "finished_at": time.time()
                })


@app.post("/api/research/otc")
def start_otc_research():
    if os.getenv("OTC_RESEARCH_ENABLED", "").strip().lower() != "true":
        return jsonify({"ok": False, "error": "Research endpoint is disabled"}), 404
    if not _research_token_valid():
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    if OTC_RESEARCH_CACHE["result"] and time.time() - OTC_RESEARCH_CACHE["created_at"] < OTC_RESEARCH_CACHE_TTL:
        return jsonify({"ok": True, "status": "completed", "result": OTC_RESEARCH_CACHE["result"], "cached": True})
    with OTC_RESEARCH_JOBS_LOCK:
        for existing_id, job in OTC_RESEARCH_JOBS.items():
            if job.get("status") == "running":
                return jsonify({"ok": True, "status": "running", "job_id": existing_id, "message": "Research is already running"})
        job_id = secrets.token_urlsafe(18)
        OTC_RESEARCH_JOBS[job_id] = {"status": "running", "created_at": time.time(), "result": None}
    threading.Thread(target=_research_job_worker, args=(job_id, request.headers.get("X-Research-Token", "").strip()), daemon=True).start()
    return jsonify({"ok": True, "status": "running", "job_id": job_id}), 202


@app.get("/api/research/otc")
def get_otc_research_status():
    if os.getenv("OTC_RESEARCH_ENABLED", "").strip().lower() != "true":
        return jsonify({"ok": False, "error": "Research endpoint is disabled"}), 404
    if not _research_token_valid():
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    job_id = request.args.get("job_id", "").strip()
    if not job_id:
        if OTC_RESEARCH_CACHE["result"] and time.time() - OTC_RESEARCH_CACHE["created_at"] < OTC_RESEARCH_CACHE_TTL:
            return jsonify({"ok": True, "status": "completed", "result": OTC_RESEARCH_CACHE["result"], "cached": True})
        return jsonify({"ok": False, "error": "Provide job_id"}), 400
    with OTC_RESEARCH_JOBS_LOCK:
        job = OTC_RESEARCH_JOBS.get(job_id)
        if not job:
            return jsonify({"ok": False, "error": "Research job not found; start a new run"}), 404
        return jsonify({"ok": True, "status": job["status"], "result": job.get("result")})




def _aggregate_pair_session_report(included_pairs):
    """Aggregate executable V1 pair and UTC session results for 5m expiry."""
    pair_rows = []
    session_rows = {name: [] for name in ("Asia", "London", "New York", "Rollover")}
    for pair in included_pairs:
        metric = pair.get("results", {}).get("5m", {}).get("one_active_trade_per_pair", {})
        pair_rows.append({"symbol": pair.get("symbol"), **metric})
        for name, modes in pair.get("results", {}).get("5m", {}).get("session_metrics_utc", {}).items():
            if modes.get("one_active_trade_per_pair"):
                session_rows.setdefault(name, []).append(modes["one_active_trade_per_pair"])

    def combine(items):
        wins=sum(int(x.get("wins",0) or 0) for x in items)
        losses=sum(int(x.get("losses",0) or 0) for x in items)
        ties=sum(int(x.get("ties",0) or 0) for x in items)
        trades=sum(int(x.get("trades",0) or 0) for x in items)
        decisive=wins+losses
        return {"trades":trades,"wins":wins,"losses":losses,"ties":ties,
                "win_rate_ex_ties_percent":round(100*wins/decisive,2) if decisive else None}
    pair_rows.sort(key=lambda x: (x.get("win_rate_ex_ties_percent") is not None,
                                  x.get("win_rate_ex_ties_percent") or -1,
                                  x.get("trades",0)), reverse=True)
    return {"expiry":"5m","execution_mode":"one_active_trade_per_pair",
            "best_pairs":pair_rows[:10],"worst_pairs":list(reversed(pair_rows[-10:])),
            "utc_sessions":{name:combine(rows) for name,rows in session_rows.items()}}


def _aggregate_strategy_results(included_pairs):
    """Pool strategy outcomes across pairs, expiry, execution mode and walk-forward split."""
    names = ("ema_trend_confirmation", "breakout_retest", "liquidity_sweep_reclaim", "confluence_pullback_v1")
    expiries = ("1m", "5m")
    modes = ("signal_level", "one_active_trade_per_pair")

    def combine(metrics_list):
        keys = ("trades", "wins", "losses", "ties")
        totals = {key: sum(int(m.get(key, 0) or 0) for m in metrics_list) for key in keys}
        decisive = totals["wins"] + totals["losses"]
        totals["win_rate_ex_ties_percent"] = round(100 * totals["wins"] / decisive, 2) if decisive else None
        totals["max_pair_consecutive_losses"] = max(
            (int(m.get("max_consecutive_losses", 0) or 0) for m in metrics_list), default=0
        )
        totals["pairs_with_trades"] = sum(1 for m in metrics_list if int(m.get("trades", 0) or 0) > 0)
        return totals

    output = {}
    for name in names:
        output[name] = {}
        for expiry in expiries:
            output[name][expiry] = {}
            for mode in modes:
                overall = []
                for pair in included_pairs:
                    comparison = pair.get("strategy_comparison", {}).get(name, {})
                    metric = comparison.get(expiry, {}).get(mode)
                    if metric:
                        overall.append(metric)
                output[name][expiry][mode] = combine(overall)
                output[name][expiry]["chronological_splits"] = {}
                for split in ("development", "validation", "test"):
                    split_metrics = []
                    for pair in included_pairs:
                        comparison = pair.get("strategy_comparison", {}).get(name, {})
                        metric = comparison.get(expiry, {}).get("splits", {}).get(split, {}).get(mode)
                        if metric:
                            split_metrics.append(metric)
                    output[name][expiry]["chronological_splits"].setdefault(split, {})
                    output[name][expiry]["chronological_splits"][split][mode] = combine(split_metrics)
    return output



def _aggregate_liquidity_parameter_lab(included_pairs):
    """Pool candidates and select strictly on development split."""
    pooled = {}
    for pair in included_pairs:
        for key, candidate in pair.get("liquidity_parameter_lab", {}).items():
            item = pooled.setdefault(key, {"parameters": candidate.get("parameters", {}),
                                           "development": [], "validation": [], "test": []})
            for split in ("development", "validation", "test"):
                if candidate.get(split):
                    item[split].append(candidate[split])
    def combine(items):
        trades=sum(x.get("trades",0) for x in items); wins=sum(x.get("wins",0) for x in items)
        losses=sum(x.get("losses",0) for x in items); ties=sum(x.get("ties",0) for x in items)
        decisive=wins+losses
        weighted=[(x["estimated_net_return_per_unit_stake"],x["trades"]) for x in items
                  if x.get("estimated_net_return_per_unit_stake") is not None and x.get("trades",0)]
        net=sum(v*n for v,n in weighted)/sum(n for _,n in weighted) if weighted else None
        return {"trades":trades,"wins":wins,"losses":losses,"ties":ties,
                "win_rate_ex_ties_percent":round(100*wins/decisive,2) if decisive else None,
                "estimated_net_return_per_unit_stake":round(net,4) if net is not None else None}
    for candidate in pooled.values():
        for split in ("development","validation","test"):
            candidate[split]=combine(candidate[split])
    eligible=[(key,val) for key,val in pooled.items()
              if val["development"]["trades"]>=100 and
              val["development"]["estimated_net_return_per_unit_stake"] is not None]
    selected=max(eligible,key=lambda x:x[1]["development"]["estimated_net_return_per_unit_stake"]) if eligible else None
    validation_minimum_trades = 30
    validation_passed = bool(selected and
        selected[1]["validation"]["trades"] >= validation_minimum_trades and
        selected[1]["validation"]["estimated_net_return_per_unit_stake"] is not None and
        selected[1]["validation"]["estimated_net_return_per_unit_stake"] > 0)
    return {"selection_basis":"Development split only; validation and test were not used for parameter selection",
            "minimum_development_trades":100,
            "validation_gate":{"minimum_trades":validation_minimum_trades,
                               "requires_positive_validation_net_return":True,
                               "passed":validation_passed},
            "status":"VALIDATION_PASSED — research candidate only" if validation_passed else "REJECTED — validation gate failed",
            "selected_candidate":({"id":selected[0],"parameters":selected[1]["parameters"],
                                   "development":selected[1]["development"],
                                   "validation":selected[1]["validation"],"test":selected[1]["test"]}
                                  if selected else None),
            "candidates":pooled}


def otc_research_backtest():
    """Read-only research endpoint. Does not alter live scanner or existing strategy."""
    global DAILY_CALLS
    try:
        # Keep this expensive route disabled on public deployments unless explicitly enabled.
        if os.getenv("OTC_RESEARCH_ENABLED", "").strip().lower() != "true":
            return jsonify({"ok": False, "error": "Research endpoint is disabled"}), 404
        research_token = os.getenv("OTC_RESEARCH_TOKEN", "").strip()
        supplied_token = request.headers.get("X-Research-Token", "").strip()
        if not research_token or not supplied_token or not secrets.compare_digest(supplied_token, research_token):
            return jsonify({"ok": False, "error": "Unauthorized"}), 401
        if OTC_RESEARCH_CACHE["result"] and time.time() - OTC_RESEARCH_CACHE["created_at"] < OTC_RESEARCH_CACHE_TTL:
            return jsonify(OTC_RESEARCH_CACHE["result"])
        if not OTC_KEY:
            return jsonify({"ok": False, "error": "OTCHARTS_API_KEY missing"}), 500
        if not _refresh_allowed():
            return jsonify({"ok": False, "error": _credit_safe_error()}), 429

        # Include every provider-listed OTC instrument supported by the existing six-letter symbol parser,
        # regardless of current open/closed status. Unsupported non-six-letter symbols are reported as skipped.
        response = requests.get("https://otcharts.com/v1/symbols",
            params={"venue": "quotex"},
            headers={"Authorization": f"Bearer {OTC_KEY}", "Accept": "application/json"}, timeout=20)
        DAILY_CALLS += 1
        response.raise_for_status()
        payload = response.json()
        body = payload.get("data", payload) if isinstance(payload, dict) else {}
        rows = body.get("symbols", []) if isinstance(body, dict) else []
        if not isinstance(rows, list):
            raise RuntimeError("Unexpected OTCharts symbols response")

        eligible = []
        skipped = []
        for row in rows:
            if not isinstance(row, dict) or row.get("isOtc") is not True:
                continue
            raw_symbol = str(row.get("symbol", "")).strip()
            try:
                normalized = normalize_otc_symbol(raw_symbol)
                eligible.append({"symbol": normalized, "payout": row.get("payout"), "open": row.get("open") is True})
            except ValueError:
                skipped.append({"symbol": raw_symbol, "reason": "Not supported by current six-letter symbol parser"})
        # Protect the provider request budget before starting a multi-symbol audit.
        required_calls = len(eligible) * 2
        if DAILY_CALLS + required_calls > DAILY_BUDGET:
            return jsonify({"ok": False, "error": "Insufficient remaining daily OTCharts request budget for the full audit",
                "eligible_symbols": len(eligible), "estimated_requests": required_calls,
                "calls_used": DAILY_CALLS, "daily_budget": DAILY_BUDGET}), 429

        included, excluded = [], []
        for item in eligible:
            symbol = item["symbol"]
            try:
                c1, g1 = fetch_otc_history(symbol, "1min", 5000)
                c5, g5 = fetch_otc_history(symbol, "5min", 5000)
                # Only audit 5m continuity over the period relevant to the 1m replay,
                # retaining up to 100 earlier 5m bars for indicator warm-up.
                warmup_start = c1[0]["time"] - (300 * 100)
                c5_relevant = [bar for bar in c5 if warmup_start <= bar["time"] <= c1[-1]["time"]]
                actual_gaps_1m = _research_find_gaps(c1, 60)
                actual_gaps_5m = _research_find_gaps(c5_relevant, 300)
                provider_missing_1m = int((g1 or {}).get("missingBars") or 0)
                provider_missing_5m = int((g5 or {}).get("missingBars") or 0)
                if provider_missing_1m > 0 or provider_missing_5m > 0 or actual_gaps_1m or actual_gaps_5m:
                    excluded.append({"symbol": symbol, "reason": "Historical candle gaps detected; excluded to avoid biased replay",
                        "provider_gaps_1m": g1, "provider_gaps_5m": g5,
                        "timestamp_gap_count_1m": len(actual_gaps_1m), "timestamp_gap_count_5m": len(actual_gaps_5m),
                        "sample_timestamp_gaps_1m": actual_gaps_1m[:5], "sample_timestamp_gaps_5m": actual_gaps_5m[:5],
                        "candles_1m": len(c1), "candles_5m_relevant": len(c5_relevant)})
                    continue
                pair_result = _research_replay_pair(c5_relevant, c1, symbol, item.get("payout"))
                if not pair_result.get("error"):
                    pair_result["strategy_comparison"] = compare_strategies(
                        c5_relevant, c1, item.get("payout")
                    )
                    pair_result["liquidity_parameter_lab"] = compare_liquidity_parameter_lab(
                        c5_relevant, c1, item.get("payout")
                    )
                if pair_result.get("error"):
                    excluded.append({"symbol": symbol, "reason": pair_result["error"],
                        "candles_1m": pair_result.get("candles_1m"), "candles_5m": pair_result.get("candles_5m")})
                    continue
                included.append({"symbol": symbol, "provider_reports_open": item["open"],
                    "provider_payout_percent": _research_parse_payout(item.get("payout")), **pair_result})
            except Exception as exc:
                excluded.append({"symbol": symbol, "reason": type(exc).__name__ + ": " + str(exc)[:240]})

        aggregate = {}
        for expiry_name in ("1m", "5m"):
            for mode in ("signal_level", "one_active_trade_per_pair"):
                counts = {"trades": 0, "wins": 0, "losses": 0, "ties": 0}
                for pair in included:
                    m = pair["results"][expiry_name][mode]
                    for key in counts:
                        counts[key] += m[key]
                decisive = counts["wins"] + counts["losses"]
                counts["win_rate_ex_ties_percent"] = round(counts["wins"] * 100.0 / decisive, 2) if decisive else None
                aggregate.setdefault(expiry_name, {})[mode] = counts

        pair_session_report = _aggregate_pair_session_report(included)
        strategy_aggregate = _aggregate_strategy_results(included)
        liquidity_parameter_lab = _aggregate_liquidity_parameter_lab(included)

        result = {
            "ok": True, "market": "QUOTEX OTC", "strategy": "Frozen Version 1: 5m context + closed 1m confirmation",
            "expiry_definitions": {"1m": "Next 1m candle open to its close", "5m": "Next 1m candle open to the close of the fifth complete 1m candle"},
            "symbols_listed_otc": sum(1 for r in rows if isinstance(r, dict) and r.get("isOtc") is True),
            "eligible_symbols": len(eligible), "included_pairs": len(included), "excluded_pairs": excluded,
            "unsupported_symbols": skipped, "aggregate": aggregate,
            "pair_session_report": pair_session_report,
            "strategy_comparison_aggregate": strategy_aggregate,
            "liquidity_parameter_lab": liquidity_parameter_lab, "pairs": included,
            "api_requests_used_this_run": DAILY_CALLS, "daily_api_budget": DAILY_BUDGET,
            "cache_ttl_seconds": OTC_RESEARCH_CACHE_TTL,
            "important_note": "Historical candle-close results are an approximation of Quotex settlement. Payout-adjusted estimates use the provider's listed payout and are not guarantees."
        }
        OTC_RESEARCH_CACHE.update({"created_at": time.time(), "result": result})
        return jsonify(result)
    except (ValueError, RuntimeError, requests.RequestException) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)