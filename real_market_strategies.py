"""Real-market multi-strategy confluence engine.

Uses only fully closed candles. Signals require at least two independent
strategy votes in the same direction and no opposing vote.
"""
from statistics import mean


def _ema(values, period):
    if len(values) < period:
        return None
    alpha = 2.0 / (period + 1.0)
    value = sum(values[:period]) / period
    for item in values[period:]:
        value = alpha * item + (1.0 - alpha) * value
    return value


def _rsi(values, period=14):
    if len(values) < period + 1:
        return None
    changes = [values[i] - values[i - 1] for i in range(len(values) - period, len(values))]
    gains = sum(max(x, 0.0) for x in changes) / period
    losses = sum(max(-x, 0.0) for x in changes) / period
    if losses == 0:
        return 100.0
    rs = gains / losses
    return 100.0 - (100.0 / (1.0 + rs))


def _aggregate_15m(c5):
    """Aggregate consecutive 5m bars into completed UTC-aligned 15m bars."""
    buckets = {}
    for row in c5:
        stamp = int(row["time"])
        key = stamp - (stamp % 900)
        buckets.setdefault(key, []).append(row)
    result = []
    for key in sorted(buckets):
        rows = sorted(buckets[key], key=lambda x: x["time"])
        if len(rows) != 3:
            continue
        if any(int(rows[i]["time"]) != int(rows[i - 1]["time"]) + 300 for i in (1, 2)):
            continue
        result.append({
            "time": key,
            "open": float(rows[0]["open"]),
            "high": max(float(x["high"]) for x in rows),
            "low": min(float(x["low"]) for x in rows),
            "close": float(rows[-1]["close"]),
        })
    return result


def _sr_vote(c5, c1):
    """Repeatedly tested 5m support/resistance plus 1m rejection candle."""
    if len(c5) < 35 or len(c1) < 20:
        return None, None
    sample = c5[-61:-1]
    last = c1[-1]
    avg = mean(float(x["high"]) - float(x["low"]) for x in sample[-20:])
    tol = max(avg * 0.22, 1e-12)
    close = float(last["close"])
    o, h, low = float(last["open"]), float(last["high"]), float(last["low"])
    rng = max(h - low, 1e-12)
    body = abs(close - o)
    lower = min(o, close) - low
    upper = h - max(o, close)
    supports = [float(x["low"]) for x in sample]
    resistances = [float(x["high"]) for x in sample]
    support = min(supports)
    resistance = max(resistances)
    support_touches = sum(abs(x - support) <= tol for x in supports)
    resistance_touches = sum(abs(x - resistance) <= tol for x in resistances)
    if support_touches >= 2 and abs(low - support) <= tol * 1.5 and close > support and close > o and lower >= max(body, rng * 0.28):
        return "BUY", "Repeated 5m support test + bullish 1m rejection"
    if resistance_touches >= 2 and abs(h - resistance) <= tol * 1.5 and close < resistance and close < o and upper >= max(body, rng * 0.28):
        return "SELL", "Repeated 5m resistance test + bearish 1m rejection"
    return None, None


def _trend_pullback_vote(c5, c1):
    """15m EMA9/21 trend with 5m EMA20/50 pullback and 1m reclaim."""
    c15 = _aggregate_15m(c5)
    if len(c15) < 25 or len(c5) < 55 or len(c1) < 30:
        return None, None
    c15close = [float(x["close"]) for x in c15]
    e20, e50 = _ema(c15close, 9), _ema(c15close, 21)
    e20prev = _ema(c15close[:-1], 9)
    if e20 is None or e50 is None or e20prev is None:
        return None, None
    c5close = [float(x["close"]) for x in c5]
    e20_5, e50_5 = _ema(c5close, 20), _ema(c5close, 50)
    if e20_5 is None or e50_5 is None:
        return None, None
    last, prev = c1[-1], c1[-2]
    o, close = float(last["open"]), float(last["close"])
    pclose = float(prev["close"])
    if e20 > e50 and e20 > e20prev and e20_5 > e50_5:
        touched = min(float(last["low"]), float(prev["low"])) <= e20_5
        if touched and close > e20_5 and close > o and close > pclose:
            return "BUY", "15m uptrend + 5m EMA pullback + 1m reclaim"
    if e20 < e50 and e20 < e20prev and e20_5 < e50_5:
        touched = max(float(last["high"]), float(prev["high"])) >= e20_5
        if touched and close < e20_5 and close < o and close < pclose:
            return "SELL", "15m downtrend + 5m EMA pullback + 1m reclaim"
    return None, None


def _range_breakout_vote(c5, c1):
    """Tight 5m range breakout, confirmed by a fresh 1m close."""
    if len(c5) < 30 or len(c1) < 3:
        return None, None
    base = c5[-13:-1]
    last5 = c5[-1]
    widths = [float(x["high"]) - float(x["low"]) for x in base]
    avg_width = mean(widths)
    ceiling = max(float(x["high"]) for x in base)
    floor = min(float(x["low"]) for x in base)
    if avg_width <= 0 or (ceiling - floor) > avg_width * 5.0:
        return None, None
    prev, last = c1[-2], c1[-1]
    po, pc = float(prev["open"]), float(prev["close"])
    o, close = float(last["open"]), float(last["close"])
    range_close = float(last5["close"])
    if range_close > ceiling and pc <= ceiling and close > ceiling and close > o:
        return "BUY", "Tight 5m range breakout + fresh 1m close above range"
    if range_close < floor and pc >= floor and close < floor and close < o:
        return "SELL", "Tight 5m range breakdown + fresh 1m close below range"
    return None, None


def _momentum_vote(c1):
    """1m EMA crossover with RSI momentum confirmation."""
    if len(c1) < 60:
        return None, None
    closes = [float(x["close"]) for x in c1]
    e9, e21 = _ema(closes, 9), _ema(closes, 21)
    e9prev, e21prev = _ema(closes[:-1], 9), _ema(closes[:-1], 21)
    rsi = _rsi(closes, 14)
    if None in (e9, e21, e9prev, e21prev, rsi):
        return None, None
    if e9 > e21 and e9prev <= e21prev and rsi >= 52 and closes[-1] > closes[-2]:
        return "BUY", f"1m bullish EMA crossover + RSI {rsi:.1f}"
    if e9 < e21 and e9prev >= e21prev and rsi <= 48 and closes[-1] < closes[-2]:
        return "SELL", f"1m bearish EMA crossover + RSI {rsi:.1f}"
    return None, None


def strategy_real_market_confluence(c5, c1):
    """Return a directional signal only when at least two strategies agree."""
    if len(c5) < 60 or len(c1) < 60:
        return None, 0, ["Need at least 60 closed 5m and 1m candles"]
    votes = {
        "support_resistance": _sr_vote(c5, c1),
        "trend_pullback": _trend_pullback_vote(c5, c1),
        "range_breakout": _range_breakout_vote(c5, c1),
        "ema_rsi_momentum": _momentum_vote(c1),
    }
    buy = [(name, reason) for name, (direction, reason) in votes.items() if direction == "BUY"]
    sell = [(name, reason) for name, (direction, reason) in votes.items() if direction == "SELL"]
    reasons = [f"{name}: {reason}" for name, reason in votes.items() if reason]
    if len(buy) >= 2 and not sell:
        return "BUY", min(95, 70 + 10 * len(buy)), reasons + [f"{len(buy)} strategies agree on BUY"]
    if len(sell) >= 2 and not buy:
        return "SELL", min(95, 70 + 10 * len(sell)), reasons + [f"{len(sell)} strategies agree on SELL"]
    if buy and sell:
        reasons.append("Conflicting strategy votes; no trade")
    else:
        reasons.append("Fewer than two strategy confirmations; wait")
    return None, 0, reasons
