"""Isolated strategy variants for OTC historical research. Never used by the live scanner."""
from statistics import mean


def _ema(values, period):
    if len(values) < period:
        return None
    alpha = 2.0 / (period + 1.0)
    value = sum(values[:period]) / period
    for item in values[period:]:
        value = alpha * item + (1.0 - alpha) * value
    return value


def _trend(c5):
    closes = [float(x["close"]) for x in c5]
    e9, e21 = _ema(closes, 9), _ema(closes, 21)
    if e9 is None or e21 is None:
        return None
    if e9 > e21:
        return "BUY"
    if e9 < e21:
        return "SELL"
    return None


def strategy_ema_confirmation(c5, c1):
    """5m EMA direction + 1m EMA alignment + strong closed-candle confirmation."""
    direction = _trend(c5)
    if direction is None or len(c1) < 25:
        return None
    closes = [float(x["close"]) for x in c1]
    e9, e21 = _ema(closes, 9), _ema(closes, 21)
    last, prev = c1[-1], c1[-2]
    o, h, l, close = (float(last[k]) for k in ("open", "high", "low", "close"))
    rng = max(h - l, 1e-12)
    body_ratio = abs(close - o) / rng
    aligned = (direction == "BUY" and e9 > e21 and close > float(prev["high"]) and close > o)
    aligned |= (direction == "SELL" and e9 < e21 and close < float(prev["low"]) and close < o)
    return direction if aligned and body_ratio >= 0.50 else None


def strategy_breakout_retest(c5, c1):
    """A closed 1m breakout, followed by a retest and close beyond the broken level."""
    direction = _trend(c5)
    if direction is None or len(c1) < 25:
        return None
    prior = c1[-22:-2]
    if len(prior) != 20:
        return None
    resistance = max(float(x["high"]) for x in prior)
    support = min(float(x["low"]) for x in prior)
    prev, last = c1[-2], c1[-1]
    po, pc = float(prev["open"]), float(prev["close"])
    o, h, l, close = (float(last[k]) for k in ("open", "high", "low", "close"))
    ranges = [float(x["high"]) - float(x["low"]) for x in c1[-14:]]
    tolerance = max(mean(ranges) * 0.15, 1e-12)
    buy = direction == "BUY" and pc > resistance and pc > po and l <= resistance + tolerance and close > resistance and close > o
    sell = direction == "SELL" and pc < support and pc < po and h >= support - tolerance and close < support and close < o
    return "BUY" if buy else ("SELL" if sell else None)


def strategy_liquidity_sweep(c5, c1):
    """Sweep of a 20-bar 1m extreme with close back inside, aligned to 5m EMA bias."""
    direction = _trend(c5)
    if direction is None or len(c1) < 25:
        return None
    prior = c1[-21:-1]
    floor = min(float(x["low"]) for x in prior)
    ceiling = max(float(x["high"]) for x in prior)
    last = c1[-1]
    o, h, l, close = (float(last[k]) for k in ("open", "high", "low", "close"))
    buy = direction == "BUY" and l < floor and close > floor and close > o
    sell = direction == "SELL" and h > ceiling and close < ceiling and close < o
    if buy:
        return "BUY"
    if sell:
        return "SELL"
    return None


STRATEGIES = {
    "ema_trend_confirmation": strategy_ema_confirmation,
    "breakout_retest": strategy_breakout_retest,
    "liquidity_sweep_reclaim": strategy_liquidity_sweep,
}


def compare_strategies(candles_5m, candles_1m, payout=None):
    """Chronological 60/20/20 replay for all variants; signal and executable metrics."""
    if len(candles_1m) < 80 or len(candles_5m) < 40:
        return {"error": "Insufficient history"}
    start, end = int(candles_1m[0]["time"]), int(candles_1m[-1]["time"])
    span = max(1, end - start)
    signals = {name: [] for name in STRATEGIES}
    p5, closed5 = 0, []
    for i in range(39, len(candles_1m) - 5):
        decision_close = int(candles_1m[i]["time"]) + 60
        while p5 < len(candles_5m) and int(candles_5m[p5]["time"]) + 300 <= decision_close:
            closed5.append(candles_5m[p5])
            p5 += 1
        if len(closed5) < 40:
            continue
        if not all(int(candles_1m[j]["time"]) == int(candles_1m[j-1]["time"]) + 60 for j in range(i+1, i+6)):
            continue
        c1 = candles_1m[max(0, i-99):i+1]
        for name, fn in STRATEGIES.items():
            direction = fn(closed5[-100:], c1)
            if direction not in ("BUY", "SELL"):
                continue
            entry = float(candles_1m[i+1]["open"])
            row = {"split": ("development" if (int(candles_1m[i]["time"])-start)/span < .60 else
                             ("validation" if (int(candles_1m[i]["time"])-start)/span < .80 else "test")),
                   "direction": direction, "entry": entry, "index": i}
            for expiry, offset in (("1m", 1), ("5m", 5)):
                exit_price = float(candles_1m[i+offset]["close"])
                row[expiry] = "TIE" if exit_price == entry else (
                    "WIN" if ((direction == "BUY" and exit_price > entry) or
                              (direction == "SELL" and exit_price < entry)) else "LOSS")
            signals[name].append(row)

    def metrics(rows):
        wins = sum(x["outcome"] == "WIN" for x in rows)
        losses = sum(x["outcome"] == "LOSS" for x in rows)
        ties = sum(x["outcome"] == "TIE" for x in rows)
        decisive = wins + losses
        streak = longest = 0
        for x in rows:
            streak = streak + 1 if x["outcome"] == "LOSS" else 0
            longest = max(longest, streak)
        pay = None
        try:
            n = float(str(payout).replace("%", "").replace(",", "."))
            pay = n if 1 <= n <= 100 else None
        except (TypeError, ValueError):
            pass
        return {"trades": len(rows), "wins": wins, "losses": losses, "ties": ties,
                "win_rate_ex_ties_percent": round(wins*100/decisive, 2) if decisive else None,
                "max_consecutive_losses": longest,
                "breakeven_win_rate_percent": round(100/(1+pay/100), 2) if pay else None}

    output = {}
    for name, rows in signals.items():
        output[name] = {"1m": {}, "5m": {}, "signal_count": len(rows)}
        for expiry in ("1m", "5m"):
            signal_rows = [{"outcome": x[expiry]} for x in rows]
            executable, busy_until = [], -1
            for x in rows:
                if x["index"] >= busy_until:
                    executable.append({"outcome": x[expiry], "split": x["split"]})
                    busy_until = x["index"] + (1 if expiry == "1m" else 5)
            output[name][expiry] = {
                "signal_level": metrics(signal_rows),
                "one_active_trade_per_pair": metrics(executable),
                "splits": {
                    split: {
                        "signal_level": metrics([{"outcome": x[expiry]} for x in rows if x["split"] == split]),
                        "one_active_trade_per_pair": metrics([
                            {"outcome": x["outcome"]} for x in executable if x["split"] == split
                        ])
                    }
                    for split in ("development", "validation", "test")
                }
            }
    return output
