"""Dual-timeframe confirmation engine: existing 11 checks + PDF candle patterns.

Each timeframe is evaluated independently. A signal requires >=5 distinct,
same-direction confirmations on BOTH 1m and 5m. Extra indicators such as
volume oscillator/histogram, MACD and Bollinger are not used as votes.
"""
from five_concepts import analyze_five_concepts
from pdf_candlestick_5m import detect_patterns

MIN_CONFIRMATIONS = 5
EXISTING_KEYS = (
    "support_resistance", "ema_9_21", "engulfing", "pin_bar",
    "fake_breakout", "trap_setup", "momentum_3_candle", "rsi_14",
    "liquidity_sweep", "breakout_retest", "five_candle_pattern",
)
# Engulfing is already one of the existing 11 checks, so PDF engulfing
# variants do not add a second vote for the same candle event.
PDF_DEDUP = {"Bullish Engulfing", "Bearish Engulfing"}


def _strong_sr_vote(bars):
    """Use the timeframe's own closed candles to identify nearby S/R rejection."""
    if len(bars) < 25:
        return None
    sample = bars[-25:-1]
    support = min(float(x["low"]) for x in sample)
    resistance = max(float(x["high"]) for x in sample)
    avg_range = sum(float(x["high"]) - float(x["low"]) for x in sample[-14:]) / 14
    tolerance = max(avg_range * 0.12, 1e-12)
    last = bars[-1]
    o, h, low, close = (float(last[k]) for k in ("open", "high", "low", "close"))
    body = abs(close - o)
    rng = max(h - low, 1e-12)
    lower = min(o, close) - low
    upper = h - max(o, close)
    near_support = min(abs(low-support), abs(close-support)) <= tolerance * 2
    near_resistance = min(abs(h-resistance), abs(close-resistance)) <= tolerance * 2
    if near_support and close > o and lower >= max(body * 0.8, rng * 0.18):
        return "BUY"
    if near_resistance and close < o and upper >= max(body * 0.8, rng * 0.18):
        return "SELL"
    return None


def analyze_timeframe(bars):
    """Return one timeframe's independently confirmed direction and diagnostics."""
    if len(bars) < 30:
        return {"direction": None, "confirmations": 0, "required": MIN_CONFIRMATIONS,
                "reason": "Need at least 30 fully closed candles", "votes": {}}
    # Existing strategy implementation supplies the eleven individually
    # inspectable votes. Pass the same timeframe as both inputs so S/R and
    # all candle/indicator checks are calculated on this timeframe, not mixed.
    _, _, _, diag = analyze_five_concepts(bars, bars)
    alignment = (diag or {}).get("strategy_alignment", {})
    votes = {}
    for key in EXISTING_KEYS:
        state = alignment.get(key, {})
        direction = "BUY" if state.get("buy") else ("SELL" if state.get("sell") else None)
        votes[key] = direction

    # Explicitly calculate S/R from this timeframe's own bars (not a higher TF).
    votes["support_resistance"] = _strong_sr_vote(bars)

    patterns = detect_patterns(bars)
    pdf_votes = []
    for pattern in patterns:
        name, direction = pattern.get("pattern"), pattern.get("direction")
        if direction not in ("BUY", "SELL") or name in PDF_DEDUP:
            continue
        pdf_votes.append((name, direction))
    # Each unique PDF pattern counts once. Avoid double counting identical
    # pattern names if detector variants ever emit duplicates.
    seen = set()
    for name, direction in pdf_votes:
        if name not in seen:
            votes["pdf:" + name] = direction
            seen.add(name)

    buy = [name for name, direction in votes.items() if direction == "BUY"]
    sell = [name for name, direction in votes.items() if direction == "SELL"]
    direction = None
    if len(buy) >= MIN_CONFIRMATIONS and not sell:
        direction = "BUY"
    elif len(sell) >= MIN_CONFIRMATIONS and not buy:
        direction = "SELL"
    reason = ("Confirmed " + direction if direction else
              "Conflicting directions; NO TRADE" if buy and sell else
              "Fewer than 5 aligned confirmations")
    return {
        "direction": direction,
        "confirmations": max(len(buy), len(sell)),
        "buy_confirmations": len(buy),
        "sell_confirmations": len(sell),
        "required": MIN_CONFIRMATIONS,
        "votes": votes,
        "buy_votes": buy,
        "sell_votes": sell,
        "pdf_patterns": [{"pattern": n, "direction": d} for n, d in pdf_votes],
        "support_resistance": votes["support_resistance"],
        "reason": reason,
    }


def analyze_dual_timeframe(candles_1m, candles_5m):
    """Require >=5 confirmations separately on 1m and 5m, same direction."""
    one = analyze_timeframe(candles_1m)
    five = analyze_timeframe(candles_5m)
    d1, d5 = one["direction"], five["direction"]
    direction = d1 if d1 in ("BUY", "SELL") and d1 == d5 else None
    reasons = [
        "1m: " + one["reason"] + f" ({one['confirmations']}/5 minimum)",
        "5m: " + five["reason"] + f" ({five['confirmations']}/5 minimum)",
    ]
    if d1 and d5 and d1 != d5:
        reasons.append("1m and 5m directions conflict; NO TRADE")
    elif direction:
        reasons.append("Both timeframes independently confirm " + direction)
    else:
        reasons.append("Both timeframes must independently reach 5 confirmations in the same direction")
    score = min(99, 50 + min(one["confirmations"], 11) * 2 + min(five["confirmations"], 11) * 2) if direction else 0
    return direction, score, reasons, {"1min": one, "5min": five}
