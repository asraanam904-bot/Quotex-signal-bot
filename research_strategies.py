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


def strategy_liquidity_sweep(c5, c1, lookback=20, min_body_ratio=0.0, min_sweep_range_fraction=0.0):
    """Sweep of a 20-bar 1m extreme with close back inside, aligned to 5m EMA bias."""
    direction = _trend(c5)
    if direction is None or len(c1) < lookback + 2:
        return None
    prior = c1[-(lookback + 1):-1]
    floor = min(float(x["low"]) for x in prior)
    ceiling = max(float(x["high"]) for x in prior)
    last = c1[-1]
    o, h, l, close = (float(last[k]) for k in ("open", "high", "low", "close"))
    candle_range = max(h - l, 1e-12)
    body_ratio = abs(close - o) / candle_range
    avg_range = mean(float(x["high"]) - float(x["low"]) for x in c1[-min(len(c1), 14):])
    depth = avg_range * min_sweep_range_fraction
    if body_ratio < min_body_ratio:
        return None
    buy = direction == "BUY" and l < floor - depth and close > floor and close > o
    sell = direction == "SELL" and h > ceiling + depth and close < ceiling and close < o
    if buy:
        return "BUY"
    if sell:
        return "SELL"
    return None



def strategy_confluence_pullback(c5, c1):
    """Trend-aligned pullback, reclaim and displacement; intended for 5m expiry."""
    if len(c5) < 55 or len(c1) < 60:
        return None
    closes5 = [float(x["close"]) for x in c5]
    e9, e21, e50 = _ema(closes5, 9), _ema(closes5, 21), _ema(closes5, 50)
    e9_prev = _ema(closes5[:-3], 9)
    if None in (e9, e21, e50, e9_prev):
        return None
    if e9 > e21 > e50 and e9 > e9_prev:
        direction = "BUY"
    elif e9 < e21 < e50 and e9 < e9_prev:
        direction = "SELL"
    else:
        return None

    closes = [float(x["close"]) for x in c1]
    fast, mid = _ema(closes, 9), _ema(closes, 21)
    fast_prev = _ema(closes[:-2], 9)
    if None in (fast, mid, fast_prev):
        return None
    last = c1[-1]
    o, h, l, close = (float(last[k]) for k in ("open", "high", "low", "close"))
    candle_range = h - l
    if candle_range <= 0:
        return None
    body_ratio = abs(close - o) / candle_range
    ranges = [float(x["high"]) - float(x["low"]) for x in c1[-15:-1]]
    avg_range = mean(ranges) if ranges else 0
    if avg_range <= 0 or candle_range < avg_range * 0.85 or candle_range > avg_range * 2.5:
        return None
    # Pullback must test the fast/mid EMA zone, then close back through the fast EMA.
    if direction == "BUY":
        pullback = l <= max(fast, mid) and l >= mid - avg_range * 0.65
        reclaim = close > fast and close > o and close >= h - candle_range * 0.25
        aligned = fast > mid and fast > fast_prev
    else:
        pullback = h >= min(fast, mid) and h <= mid + avg_range * 0.65
        reclaim = close < fast and close < o and close <= l + candle_range * 0.25
        aligned = fast < mid and fast < fast_prev
    return direction if pullback and reclaim and aligned and body_ratio >= 0.55 else None


STRATEGIES = {
    "ema_trend_confirmation": strategy_ema_confirmation,
    "breakout_retest": strategy_breakout_retest,
    "liquidity_sweep_reclaim": strategy_liquidity_sweep,
    "confluence_pullback_v1": strategy_confluence_pullback,
}



def compare_liquidity_parameter_lab(candles_5m, candles_1m, payout=None):
    """Grid-search liquidity parameters on development only; validation/test are held out."""
    if len(candles_1m) < 100 or len(candles_5m) < 40:
        return {"error": "Insufficient history"}
    try:
        payout_fraction = float(str(payout).replace("%", "").replace(",", ".")) / 100.0
        if not 0 < payout_fraction <= 1:
            payout_fraction = None
    except (TypeError, ValueError):
        payout_fraction = None
    candidates = [
        {"lookback": lb, "min_body_ratio": body, "min_sweep_range_fraction": depth}
        for lb in (10, 15, 20, 30) for body in (0.0, 0.20, 0.35) for depth in (0.0, 0.05)
    ]
    start, end = int(candles_1m[0]["time"]), int(candles_1m[-1]["time"])
    span = max(1, end - start)
    results = {}
    for params in candidates:
        key = "lb{0}_b{1}_d{2}".format(params["lookback"], int(params["min_body_ratio"]*100),
                                         int(params["min_sweep_range_fraction"]*100))
        rows, p5, closed5 = [], 0, []
        for i in range(39, len(candles_1m)-5):
            decision_close = int(candles_1m[i]["time"]) + 60
            while p5 < len(candles_5m) and int(candles_5m[p5]["time"])+300 <= decision_close:
                closed5.append(candles_5m[p5]); p5 += 1
            if len(closed5) < 40:
                continue
            if not all(int(candles_1m[j]["time"]) == int(candles_1m[j-1]["time"])+60 for j in range(i+1,i+6)):
                continue
            direction = strategy_liquidity_sweep(closed5[-100:], candles_1m[max(0,i-99):i+1], **params)
            if direction not in ("BUY","SELL"):
                continue
            ratio=(int(candles_1m[i]["time"])-start)/span
            split="development" if ratio < .60 else ("validation" if ratio < .80 else "test")
            entry=float(candles_1m[i+1]["open"]); exit_price=float(candles_1m[i+5]["close"])
            outcome="TIE" if exit_price==entry else ("WIN" if ((direction=="BUY" and exit_price>entry) or (direction=="SELL" and exit_price<entry)) else "LOSS")
            rows.append({"index":i,"split":split,"outcome":outcome})
        executable=[]; busy_until=-1
        for row in rows:
            if row["index"] >= busy_until:
                executable.append(row); busy_until=row["index"]+5
        def summarize(sample):
            wins=sum(x["outcome"]=="WIN" for x in sample); losses=sum(x["outcome"]=="LOSS" for x in sample)
            ties=sum(x["outcome"]=="TIE" for x in sample); decisive=wins+losses
            net=((wins*payout_fraction-losses)/len(sample)) if payout_fraction and sample else None
            return {"trades":len(sample),"wins":wins,"losses":losses,"ties":ties,
                    "win_rate_ex_ties_percent":round(100*wins/decisive,2) if decisive else None,
                    "estimated_net_return_per_unit_stake":round(net,4) if net is not None else None}
        results[key]={"parameters":params, **{split:summarize([x for x in executable if x["split"]==split])
                                                  for split in ("development","validation","test")}}
    return results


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


def strategy_real_market_price_action(c5, c1):
    """Indicator-free real FX setup: 5m market structure + 1m sweep/reclaim + displacement."""
    if len(c5) < 50 or len(c1) < 50:
        return None, ["Need at least 50 fully closed candles on 5m and 1m"]

    def swings(rows, left=2, right=2):
        highs, lows = [], []
        for i in range(left, len(rows)-right):
            hi = float(rows[i]["high"])
            lo = float(rows[i]["low"])
            if all(hi > float(rows[j]["high"]) for j in range(i-left, i)) and all(hi >= float(rows[j]["high"]) for j in range(i+1, i+right+1)):
                highs.append((i, hi))
            if all(lo < float(rows[j]["low"]) for j in range(i-left, i)) and all(lo <= float(rows[j]["low"]) for j in range(i+1, i+right+1)):
                lows.append((i, lo))
        return highs, lows

    # Higher highs + higher lows or lower highs + lower lows establish directional structure.
    sh, sl = swings(c5[-45:])
    if len(sh) < 2 or len(sl) < 2:
        return None, ["5m swing structure not clear"]
    hh = sh[-1][1] > sh[-2][1]
    hl = sl[-1][1] > sl[-2][1]
    lh = sh[-1][1] < sh[-2][1]
    ll = sl[-1][1] < sl[-2][1]
    if hh and hl:
        bias = "BUY"
    elif lh and ll:
        bias = "SELL"
    else:
        return None, ["5m market structure is mixed/ranging; wait for HH-HL or LH-LL"]

    # 1m swing levels are built from candles preceding the latest closed candle.
    recent = c1[-32:-1]
    h1, l1 = swings(recent)
    if len(h1) < 1 or len(l1) < 1:
        return None, ["1m liquidity reference levels not established"]
    last = c1[-1]
    prev = c1[-2]
    o, h, l, close = (float(last[k]) for k in ("open", "high", "low", "close"))
    po, ph, pl, pc = (float(prev[k]) for k in ("open", "high", "low", "close"))
    rng = h-l
    if rng <= 0:
        return None, ["Invalid 1m candle range"]
    avg_rng = sum(float(x["high"])-float(x["low"]) for x in c1[-15:-1]) / 14
    if avg_rng <= 0 or rng < avg_rng*0.65 or rng > avg_rng*2.5:
        return None, ["1m candle range outside volatility filter"]
    body = abs(close-o)/rng
    if body < 0.58:
        return None, ["Confirmation candle has insufficient body displacement"]

    last_swing_low = l1[-1][1]
    last_swing_high = h1[-1][1]
    if bias == "BUY":
        sweep_reclaim = l < last_swing_low and close > last_swing_low and close > o
        displacement = close > ph and close >= h-rng*0.25
    else:
        sweep_reclaim = h > last_swing_high and close < last_swing_high and close < o
        displacement = close < pl and close <= l+rng*0.25

    # Reject a huge candle/gap chase; require the sweep and strong close on the same completed bar.
    gap = abs(o-pc)
    if gap > avg_rng*1.25:
        return None, ["Opening gap too large; avoid chasing"]
    if not (sweep_reclaim and displacement):
        return None, [
            f"5m structure bias: {bias}",
            "Waiting for 1m liquidity sweep beyond prior swing and close back inside",
            "Strong displacement must break the previous candle extreme"
        ]
    return bias, [
        f"5m structure confirmed: {'higher highs + higher lows' if bias == 'BUY' else 'lower highs + lower lows'}",
        f"1m liquidity sweep and reclaim of swing level {last_swing_low if bias == 'BUY' else last_swing_high:.6g}",
        "1m displacement candle closed beyond previous candle extreme",
        "Indicator-free price action; fully closed candles only",
        "Spread, slippage and scheduled news are not measured by candle-only signals"
    ]
