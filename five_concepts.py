"""Unified five-concept price-action engine for Quotex OTC and real markets.

No EMA, RSI, MACD, or trend indicators are used for live entries.
If provider volume is absent, candle-range activity is shown as an explicitly labelled OHLC proxy, never as true volume or tick count.
"""
from statistics import mean


def _vol(row):
    for key in ("volume", "tick_volume", "tickVolume", "vol"):
        value = row.get(key)
        try:
            number = float(value)
            if number >= 0:
                return number
        except (TypeError, ValueError):
            pass
    return None


def _zone_levels(c5):
    sample = c5[-31:-1]
    if len(sample) < 10:
        return None
    ranges = [float(x["high"]) - float(x["low"]) for x in sample]
    tolerance = max(mean(ranges[-14:]) * 0.12, 1e-12)
    price = float(c5[-1]["close"])
    lows = sorted(float(x["low"]) for x in sample if float(x["low"]) < price)
    highs = sorted(float(x["high"]) for x in sample if float(x["high"]) > price)
    support = max(lows) if lows else min(float(x["low"]) for x in sample)
    resistance = min(highs) if highs else max(float(x["high"]) for x in sample)
    return {
        "support": support, "resistance": resistance, "tolerance": tolerance,
        "support_zone": [support-tolerance/2, support+tolerance/2],
        "resistance_zone": [resistance-tolerance/2, resistance+tolerance/2],
        "stronger_support": next((x for x in lows if x < support-tolerance), None),
        "stronger_resistance": next((x for x in highs if x > resistance+tolerance), None),
    }


def analyze_five_concepts(c5, c1):
    """Return (direction, score, reasons, diagnostics) from the five requested concepts."""
    if len(c5) < 12 or len(c1) < 25:
        return None, 0, ["Need at least 12 closed 5m and 25 closed 1m candles"], {"ready": False}
    levels = _zone_levels(c5)
    if not levels:
        return None, 0, ["Insufficient 5m structure"], {"ready": False}

    last = c1[-1]
    o, h, low, close = (float(last[k]) for k in ("open", "high", "low", "close"))
    body = abs(close-o)
    candle_range = max(h-low, 1e-12)
    upper_wick = h-max(o, close)
    lower_wick = min(o, close)-low
    bullish_wick = close > o and lower_wick >= max(body*1.2, candle_range*0.25)
    bearish_wick = close < o and upper_wick >= max(body*1.2, candle_range*0.25)

    prior = c1[-21:-1]
    prior_low = min(float(x["low"]) for x in prior)
    prior_high = max(float(x["high"]) for x in prior)
    sweep_low = low < prior_low and close > prior_low and close > o
    sweep_high = h > prior_high and close < prior_high and close < o

    volumes = [_vol(x) for x in c1]
    actual_volume_ready = all(v is not None for v in volumes[-21:])
    vo = None
    histogram = None
    histogram_series = []
    volume_confirmation = False
    if actual_volume_ready:
        fast = mean(volumes[-5:])
        slow = mean(volumes[-20:])
        vo = ((fast-slow)/slow*100.0) if slow > 0 else None
        histogram = volumes[-1]
        baseline = mean(volumes[-21:-1])
        volume_confirmation = vo is not None and vo > 0 and baseline > 0 and histogram > baseline
        histogram_series = [{"value": _vol(x), "direction": "up" if float(x["close"]) >= float(x["open"]) else "down"} for x in c1[-24:]]
        data_mode = "ACTUAL PROVIDER VOLUME"
    else:
        # OHLC cannot reveal traded volume or tick count. Use candle range only
        # as a clearly labelled price-activity proxy; never call it volume.
        activity = [max(float(x["high"]) - float(x["low"]), 0.0) for x in c1]
        fast = mean(activity[-5:])
        slow = mean(activity[-20:])
        vo = ((fast-slow)/slow*100.0) if slow > 0 else None
        histogram = activity[-1]
        baseline = mean(activity[-21:-1])
        volume_confirmation = vo is not None and vo > 0 and baseline > 0 and histogram > baseline
        histogram_series = [{"value": activity[i], "direction": "up" if float(c1[i]["close"]) >= float(c1[i]["open"]) else "down"} for i in range(max(0, len(c1)-24), len(c1))]
        data_mode = "OHLC RANGE ACTIVITY PROXY — NOT VOLUME OR TICK COUNT"

    near_support = abs(low-levels["support"]) <= levels["tolerance"]*1.5
    near_resistance = abs(h-levels["resistance"]) <= levels["tolerance"]*1.5
    buy_structure = (sweep_low or (near_support and bullish_wick))
    sell_structure = (sweep_high or (near_resistance and bearish_wick))

    diagnostics = {
        "ready": True,
        "levels": levels,
        "wick": {
            "upper": upper_wick, "lower": lower_wick,
            "signal": "BULLISH REJECTION" if bullish_wick else ("BEARISH REJECTION" if bearish_wick else "NO CLEAR REJECTION")
        },
        "liquidity_sweep": "LOW SWEEP / RECLAIM" if sweep_low else ("HIGH SWEEP / REJECTION" if sweep_high else "NONE"),
        "volume_oscillator_percent": round(vo, 2) if vo is not None else None,
        "volume_histogram": histogram,
        "volume_histogram_series": histogram_series,
        "volume_confirmation": volume_confirmation,
        "volume_available": actual_volume_ready,
        "volume_data_mode": data_mode,
        "activity_proxy": not actual_volume_ready,
    }

    if not volume_confirmation:
        return None, 0, ["Volume/price-activity oscillator and histogram do not confirm expanding activity", "WAIT for confirmation"], diagnostics

    buy = buy_structure and (sweep_low or bullish_wick)
    sell = sell_structure and (sweep_high or bearish_wick)
    if buy and sell:
        return None, 0, ["Conflicting wick/liquidity signals; WAIT"], diagnostics
    if buy:
        return "BUY", 85, ["5m support zone identified", "1m bullish lower-wick rejection or sell-side liquidity sweep", "Volume/price-activity oscillator positive and latest histogram above recent average"], diagnostics
    if sell:
        return "SELL", 85, ["5m resistance zone identified", "1m bearish upper-wick rejection or buy-side liquidity sweep", "Volume Oscillator positive and latest histogram above recent average"], diagnostics
    return None, 0, ["No confirmed support/resistance reaction or liquidity sweep", "WAIT"], diagnostics
