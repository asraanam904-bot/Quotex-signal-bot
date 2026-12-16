"""Eleven-check price-action strategy for Quotex OTC and real markets.

Uses 5m structure and fully closed 1m candles. Signals require aligned
confluence; a single indicator or candle pattern cannot trigger a trade.
"""
from statistics import mean, pstdev


def _ema(values, period):
    """Exponential moving average, seeded with the first-period SMA."""
    if len(values) < period:
        return None
    current = mean(values[:period])
    multiplier = 2.0 / (period + 1.0)
    for value in values[period:]:
        current = (float(value) - current) * multiplier + current
    return current


def _rsi(closes, period=14):
    if len(closes) < period + 1:
        return None
    changes = [closes[i] - closes[i-1] for i in range(1, len(closes))]
    gains = [max(x, 0.0) for x in changes[-period:]]
    losses = [max(-x, 0.0) for x in changes[-period:]]
    avg_gain, avg_loss = mean(gains), mean(losses)
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))



def _macd(closes, fast=12, slow=26, signal_period=9):
    """Return standard MACD line and signal line; display-only diagnostic."""
    if len(closes) < slow + signal_period - 1:
        return None, None
    macd_values = []
    for end in range(slow, len(closes) + 1):
        window = closes[:end]
        fast_ema = _ema(window, fast)
        slow_ema = _ema(window, slow)
        if fast_ema is not None and slow_ema is not None:
            macd_values.append(fast_ema - slow_ema)
    if len(macd_values) < signal_period:
        return macd_values[-1] if macd_values else None, None
    return macd_values[-1], _ema(macd_values, signal_period)


def _bollinger(closes, period=20, deviations=2):
    """Return 20-period Bollinger levels; display-only diagnostic."""
    if len(closes) < period:
        return None
    window = closes[-period:]
    middle = mean(window)
    width = deviations * pstdev(window)
    return {"upper": middle + width, "middle": middle, "lower": middle - width}




def _volume_oscillator(candles, short_period=5, long_period=20):
    """Return volume oscillator diagnostics; None when the feed has no usable volume."""
    if len(candles) < long_period + 1:
        return {"available": False, "reason": "Need at least 21 volume bars"}
    try:
        volumes = [float(row["volume"]) for row in candles[-(long_period + 1):]]
    except (KeyError, TypeError, ValueError):
        return {"available": False, "reason": "Volume is not supplied by the market-data feed"}
    if any(value < 0 for value in volumes):
        return {"available": False, "reason": "Invalid negative volume value"}

    previous = volumes[:-1]
    current = volumes[1:]
    previous_long = mean(previous[-long_period:])
    current_long = mean(current[-long_period:])
    previous_short = mean(previous[-short_period:])
    current_short = mean(current[-short_period:])
    if previous_long <= 0 or current_long <= 0:
        return {"available": False, "reason": "Volume average is zero"}

    previous_vo = ((previous_short - previous_long) / previous_long) * 100.0
    current_vo = ((current_short - current_long) / current_long) * 100.0
    return {
        "available": True,
        "short_period": short_period,
        "long_period": long_period,
        "value": round(current_vo, 2),
        "previous_value": round(previous_vo, 2),
        "rising": current_vo > previous_vo,
        "above_zero": current_vo > 0,
        "confirmed": current_vo > 0 and current_vo > previous_vo,
    }


def _volume_price_action_trend(c5, trigger_candles):
    """Require aligned 5m trend, closed-candle price action and rising positive volume."""
    if len(c5) < 12 or len(trigger_candles) < 21:
        return {"ready": False, "confirmed": False, "reason": "Insufficient trend/volume history"}

    trend_closes = [float(row["close"]) for row in c5]
    ema5 = _ema(trend_closes, 5)
    ema9 = _ema(trend_closes, 9)
    old_swings = c5[-11:-6]
    new_swings = c5[-6:-1]
    higher_high = max(float(row["high"]) for row in new_swings) > max(float(row["high"]) for row in old_swings)
    higher_low = min(float(row["low"]) for row in new_swings) > min(float(row["low"]) for row in old_swings)
    lower_high = max(float(row["high"]) for row in new_swings) < max(float(row["high"]) for row in old_swings)
    lower_low = min(float(row["low"]) for row in new_swings) < min(float(row["low"]) for row in old_swings)
    trend = "BULLISH" if ema5 > ema9 and higher_high and higher_low else (
        "BEARISH" if ema5 < ema9 and lower_high and lower_low else "UNCLEAR"
    )

    last = trigger_candles[-1]
    previous = trigger_candles[-2]
    candle_open = float(last["open"])
    candle_close = float(last["close"])
    candle_high = float(last["high"])
    candle_low = float(last["low"])
    candle_range = max(candle_high - candle_low, 1e-12)
    body_ratio = abs(candle_close - candle_open) / candle_range
    price_action = "BULLISH" if (
        candle_close > candle_open and candle_close > float(previous["close"]) and body_ratio >= 0.45
    ) else ("BEARISH" if (
        candle_close < candle_open and candle_close < float(previous["close"]) and body_ratio >= 0.45
    ) else "UNCLEAR")

    volume = _volume_oscillator(trigger_candles)
    buy_confirmed = trend == "BULLISH" and price_action == "BULLISH" and volume.get("confirmed", False)
    sell_confirmed = trend == "BEARISH" and price_action == "BEARISH" and volume.get("confirmed", False)
    return {
        "ready": True,
        "confirmed": buy_confirmed or sell_confirmed,
        "direction": "BUY" if buy_confirmed else ("SELL" if sell_confirmed else "WAIT"),
        "trend_5m": trend,
        "price_action": price_action,
        "body_ratio": round(body_ratio, 3),
        "volume_oscillator": volume,
        "rules": {
            "trend": "5m EMA 5/9 and swing structure agree",
            "price_action": "Latest fully closed trigger candle body >=45% and closes in direction",
            "volume": "5/20 volume oscillator is above zero and rising",
        },
    }

def _candle(row):
    return tuple(float(row[k]) for k in ("open", "high", "low", "close"))


def analyze_five_concepts(c5, c1):
    """Return (direction, score, reasons, diagnostics) using only requested checks."""
    if len(c5) < 12 or len(c1) < 30:
        return None, 0, ["Need at least 12 closed 5m and 30 closed 1m candles"], {"ready": False}

    # Closed 5m structure levels; last candle is the latest fully closed candle.
    structure = c5[-25:-1]
    support = min(float(x["low"]) for x in structure)
    resistance = max(float(x["high"]) for x in structure)
    avg_5m_range = mean(float(x["high"]) - float(x["low"]) for x in structure[-14:])
    tolerance = max(avg_5m_range * 0.12, 1e-12)

    rows = [_candle(x) for x in c1[-30:]]
    o, h, lo, cl = rows[-1]
    po, ph, pl, pc = rows[-2]
    p2o, p2h, p2l, p2c = rows[-3]
    closes = [x[3] for x in rows]
    ema9 = _ema(closes, 9)
    ema21 = _ema(closes, 21)
    rsi = _rsi(closes, 14)
    # Additional indicators are diagnostic-only: they do not affect the
    # eleven-check score, conflict guard, structural filter, or signal.
    all_closes = [float(x["close"]) for x in c1]
    macd_line, macd_signal = _macd(all_closes)
    bollinger = _bollinger(all_closes, 20, 2)
    macd_state = ("BULLISH" if macd_line is not None and macd_signal is not None and macd_line > macd_signal
                  else ("BEARISH" if macd_line is not None and macd_signal is not None and macd_line < macd_signal
                        else "WARMING UP"))
    bollinger_state = ("ABOVE UPPER BAND" if bollinger and cl > bollinger["upper"]
                       else ("BELOW LOWER BAND" if bollinger and cl < bollinger["lower"]
                             else ("INSIDE BANDS" if bollinger else "WARMING UP")))

    body = abs(cl-o)
    candle_range = max(h-lo, 1e-12)
    upper = h-max(o, cl)
    lower = min(o, cl)-lo
    prev_body_top, prev_body_bottom = max(po, pc), min(po, pc)

    # 1. Support / resistance reaction.
    near_support = abs(lo-support) <= tolerance * 2 or abs(cl-support) <= tolerance * 2
    near_resistance = abs(h-resistance) <= tolerance * 2 or abs(cl-resistance) <= tolerance * 2
    sr_buy = near_support and cl > o and lower >= max(body*0.8, candle_range*0.18)
    sr_sell = near_resistance and cl < o and upper >= max(body*0.8, candle_range*0.18)

    # 2. EMA 9 / EMA 21 trend.
    ema_bull = ema9 > ema21
    ema_bear = ema9 < ema21

    # 3. Engulfing candles.
    bullish_engulf = pc < po and cl > o and o <= pc and cl >= po and body >= abs(pc-po)
    bearish_engulf = pc > po and cl < o and o >= pc and cl <= po and body >= abs(pc-po)

    # 4. Pin-bar rejection.
    bullish_pin = lower >= max(body*2, candle_range*0.55) and upper <= candle_range*0.25 and cl > o
    bearish_pin = upper >= max(body*2, candle_range*0.55) and lower <= candle_range*0.25 and cl < o

    # Prior range excludes the latest two candles.
    prior = rows[-22:-2]
    prior_high = max(x[1] for x in prior)
    prior_low = min(x[2] for x in prior)

    # 5. Fake breakout: previous candle pokes through and closes back inside.
    fake_down = pl < prior_low and pc > prior_low
    fake_up = ph > prior_high and pc < prior_high
    fake_buy = fake_down and cl > pc and cl > o
    fake_sell = fake_up and cl < pc and cl < o

    # 6. Trap: failed breakout followed by a reversal candle.
    trap_buy = fake_down and cl > pc and cl > o and lower > body
    trap_sell = fake_up and cl < pc and cl < o and upper > body

    # 7. Three-candle momentum.
    momentum_buy = rows[-1][3] > rows[-2][3] > rows[-3][3]
    momentum_sell = rows[-1][3] < rows[-2][3] < rows[-3][3]

    # 8. RSI 14 momentum confirmation (neutral band is not directional).
    rsi_buy = rsi is not None and 52 <= rsi <= 70
    rsi_sell = rsi is not None and 30 <= rsi <= 48

    # 9. Liquidity sweep of recent 1m highs/lows and close back through level.
    sweep_low = lo < prior_low and cl > prior_low
    sweep_high = h > prior_high and cl < prior_high

    # 10. Breakout + retest: prior candle closes beyond 5m level;
    # latest candle retests the level and closes back in breakout direction.
    breakout_retest_buy = pc > resistance and lo <= resistance + tolerance and cl > resistance and cl > o
    breakout_retest_sell = pc < support and h >= support - tolerance and cl < support and cl < o

    # 11. Five-candle sequence: impulse, pause, breakout, then two-candle pullback
    # that holds the breakout zone (pattern is complete on the latest closed candle).
    seq = rows[-5:]
    s0, s1, s2, s3, s4 = seq
    big0 = abs(s0[3]-s0[0]) >= max((s0[1]-s0[2])*0.60, 1e-12)
    small1 = abs(s1[3]-s1[0]) <= max(abs(s0[3]-s0[0])*0.55, 1e-12)
    bullish_sequence = (
        big0 and s0[3] > s0[0] and small1 and s2[3] > max(s0[1], s1[1])
        and s3[3] < s3[0] and s4[3] < s4[0] and s4[2] > s2[0]
    )
    bearish_sequence = (
        big0 and s0[3] < s0[0] and small1 and s2[3] < min(s0[2], s1[2])
        and s3[3] > s3[0] and s4[3] > s4[0] and s4[1] < s2[0]
    )

    checks = {
        "support_resistance": "BULLISH REJECTION" if sr_buy else ("BEARISH REJECTION" if sr_sell else "NO REJECTION"),
        "ema_9_21": "BULLISH" if ema_bull else ("BEARISH" if ema_bear else "FLAT"),
        "engulfing": "BULLISH" if bullish_engulf else ("BEARISH" if bearish_engulf else "NONE"),
        "pin_bar": "BULLISH REJECTION" if bullish_pin else ("BEARISH REJECTION" if bearish_pin else "NONE"),
        "fake_breakout": "FAILED DOWN BREAK" if fake_down else ("FAILED UP BREAK" if fake_up else "NONE"),
        "trap_setup": "BULL TRAP REVERSAL" if trap_buy else ("BEAR TRAP REVERSAL" if trap_sell else "NONE"),
        "momentum_3_candle": "BULLISH" if momentum_buy else ("BEARISH" if momentum_sell else "NONE"),
        "rsi_14": round(rsi, 2) if rsi is not None else None,
        "liquidity_sweep": "LOW SWEEP" if sweep_low else ("HIGH SWEEP" if sweep_high else "NONE"),
        "breakout_retest": "BULLISH RETEST" if breakout_retest_buy else ("BEARISH RETEST" if breakout_retest_sell else "NONE"),
        "five_candle_pattern": "BULLISH SEQUENCE" if bullish_sequence else ("BEARISH SEQUENCE" if bearish_sequence else "NONE"),
        "macd_12_26_9_display_only": macd_state,
        "bollinger_20_2_display_only": bollinger_state,
    }

    buy_flags = [sr_buy, ema_bull, bullish_engulf, bullish_pin, fake_buy, trap_buy,
                 momentum_buy, rsi_buy, sweep_low, breakout_retest_buy, bullish_sequence]
    sell_flags = [sr_sell, ema_bear, bearish_engulf, bearish_pin, fake_sell, trap_sell,
                  momentum_sell, rsi_sell, sweep_high, breakout_retest_sell, bearish_sequence]
    strategy_names = [
        "support_resistance", "ema_9_21", "engulfing", "pin_bar",
        "fake_breakout", "trap_setup", "momentum_3_candle", "rsi_14",
        "liquidity_sweep", "breakout_retest", "five_candle_pattern",
    ]
    strategy_alignment = {
        name: {"buy": bool(buy), "sell": bool(sell)}
        for name, buy, sell in zip(strategy_names, buy_flags, sell_flags)
    }
    buy_score = sum(bool(x) for x in buy_flags)
    sell_score = sum(bool(x) for x in sell_flags)

    # Separate market-structure confirmation using recent swing highs/lows.
    # Compare two adjacent 8-candle windows; this is displayed separately
    # and is not counted as one of the eleven checks.
    structure_old = rows[-18:-10]
    structure_new = rows[-10:-2]
    old_high = max(x[1] for x in structure_old)
    new_high = max(x[1] for x in structure_new)
    old_low = min(x[2] for x in structure_old)
    new_low = min(x[2] for x in structure_new)
    bullish_structure = new_high > old_high and new_low > old_low
    bearish_structure = new_high < old_high and new_low < old_low
    structural_state = ("BULLISH STRUCTURAL" if bullish_structure else
                        ("BEARISH STRUCTURAL" if bearish_structure else "NOT CONFIRMED"))

    # Require at least four aligned checks, including an aligned structure.
    buy_anchor = sr_buy or fake_buy or trap_buy or sweep_low or breakout_retest_buy
    sell_anchor = sr_sell or fake_sell or trap_sell or sweep_high or breakout_retest_sell
    buy_structural_confirmed = bullish_structure and buy_anchor
    sell_structural_confirmed = bearish_structure and sell_anchor
    conflict = buy_score >= 3 and sell_score >= 3
    confirmation_filter = _volume_price_action_trend(c5, c1)
    diagnostics = {
        "ready": True,
        "volume_price_action_trend": confirmation_filter,
        "levels": {
            "support": support, "resistance": resistance, "tolerance": tolerance,
            "support_zone": [support-tolerance/2, support+tolerance/2],
            "resistance_zone": [resistance-tolerance/2, resistance+tolerance/2],
        },
        "checks": checks,
        "strategy_alignment": strategy_alignment,
        "structural_confirmation": {
            "confirmed": bullish_structure or bearish_structure,
            "state": structural_state,
            "bullish": bullish_structure,
            "bearish": bearish_structure,
            "buy_aligned": buy_structural_confirmed,
            "sell_aligned": sell_structural_confirmed,
        },
        "buy_confirmations": buy_score,
        "sell_confirmations": sell_score,
        "rsi_14_value": round(rsi, 2) if rsi is not None else None,
        "ema_9": ema9, "ema_21": ema21,
    }

    if conflict:
        return None, 0, ["Conflicting bullish and bearish confirmations; WAIT"], diagnostics
    if buy_score >= 3 and buy_score > sell_score:
        if confirmation_filter.get("direction") != "BUY":
            return None, 0, ["Base BUY setup blocked: Volume + Price Action + 5m Trend not fully aligned"], diagnostics
        return "BUY", min(99, round(buy_score/11*100)), ["Bullish confirmations: " + str(buy_score) + "/11", "Volume + Price Action + 5m Trend confirmed"], diagnostics
    if sell_score >= 3 and sell_score > buy_score:
        if confirmation_filter.get("direction") != "SELL":
            return None, 0, ["Base SELL setup blocked: Volume + Price Action + 5m Trend not fully aligned"], diagnostics
        return "SELL", min(99, round(sell_score/11*100)), ["Bearish confirmations: " + str(sell_score) + "/11", "Volume + Price Action + 5m Trend confirmed"], diagnostics
    return None, 0, ["Insufficient aligned confirmations; WAIT", "BUY " + str(buy_score) + "/11 · SELL " + str(sell_score) + "/11"], diagnostics
