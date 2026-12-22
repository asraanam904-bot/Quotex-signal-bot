"""PDF-derived Japanese candlestick pattern engine for 5m real-market research.

Signals are emitted only after the latest 5m bar is closed. This module is
research-only: it does not execute orders and does not claim predictive edge.
"""
from statistics import mean

def _v(c, k): return float(c[k])
def _body(c): return abs(_v(c, "close") - _v(c, "open"))
def _rng(c): return max(_v(c, "high") - _v(c, "low"), 1e-12)
def _green(c): return _v(c, "close") > _v(c, "open")
def _red(c): return _v(c, "close") < _v(c, "open")
def _upper(c): return _v(c, "high") - max(_v(c, "open"), _v(c, "close"))
def _lower(c): return min(_v(c, "open"), _v(c, "close")) - _v(c, "low")
def _mid(c): return (_v(c, "open") + _v(c, "close")) / 2
def _trend(bars, n=5):
    if len(bars) < n + 1: return None
    a = bars[-n-1]
    z = bars[-1]
    delta = _v(z, "close") - _v(a, "close")
    scale = mean(_rng(x) for x in bars[-n-1:-1])
    if delta > scale * 0.35: return "UP"
    if delta < -scale * 0.35: return "DOWN"
    return None

def detect_patterns(bars):
    """Return confirmed PDF pattern candidates from fully closed OHLC bars."""
    if len(bars) < 25: return []
    a, b, c = bars[-3], bars[-2], bars[-1]
    # Two-candle patterns use context before the final two bars; three-candle
    # patterns use context strictly before their first candle (no pattern-bar leakage).
    t = _trend(bars[:-2])
    t3 = _trend(bars[:-3])
    out = []
    def add(name, direction, kind="reversal"):
        out.append({"pattern": name, "direction": direction, "kind": kind})
    # Single candle reversals: only in the required preceding trend context.
    if t == "DOWN" and _lower(c) >= 2.0 * max(_body(c), 1e-12) and _upper(c) <= _body(c)*0.7 and _body(c)/_rng(c) <= .42:
        add("Hammer", "BUY")
    if t == "DOWN" and _upper(c) >= 2.0 * max(_body(c), 1e-12) and _lower(c) <= _body(c)*.7 and _body(c)/_rng(c) <= .42:
        add("Inverted Hammer", "BUY")
    if t == "UP" and _lower(c) >= 2.0 * max(_body(c), 1e-12) and _upper(c) <= _body(c)*.7 and _body(c)/_rng(c) <= .42:
        add("Hanging Man", "SELL")
    if t == "UP" and _upper(c) >= 2.0 * max(_body(c), 1e-12) and _lower(c) <= _body(c)*.7 and _body(c)/_rng(c) <= .42:
        add("Shooting Star", "SELL")
    if _body(c)/_rng(c) >= .88 and _upper(c)/_rng(c) <= .06 and _lower(c)/_rng(c) <= .06:
        add("White Marubozu", "BUY", "continuation") if _green(c) else add("Black Marubozu", "SELL", "continuation")
    # Doji/spinning top are indecision filters, never directional signals.
    if _body(c)/_rng(c) <= .08: add("Doji", "NONE", "indecision")
    elif _body(c)/_rng(c) <= .30 and _upper(c) > _body(c) and _lower(c) > _body(c):
        add("Spinning Top", "NONE", "indecision")
    # Two-candle reversal structures.
    if t == "DOWN" and _red(b) and _green(c) and _v(c,"open") <= _v(b,"close") and _v(c,"close") >= _v(b,"open"):
        add("Bullish Engulfing", "BUY")
    if t == "UP" and _green(b) and _red(c) and _v(c,"open") >= _v(b,"close") and _v(c,"close") <= _v(b,"open"):
        add("Bearish Engulfing", "SELL")
    if t == "DOWN" and _red(b) and _green(c) and _v(c,"open") >= _v(b,"close") and _v(c,"close") <= _v(b,"open") and _body(c) < _body(b):
        add("Bullish Harami", "BUY")
    if t == "UP" and _green(b) and _red(c) and _v(c,"open") <= _v(b,"close") and _v(c,"close") >= _v(b,"open") and _body(c) < _body(b):
        add("Bearish Harami", "SELL")
    if t == "DOWN" and _red(b) and _green(c) and _v(c,"close") > _mid(b) and _v(c,"open") < _v(b,"close"):
        add("Piercing Pattern", "BUY")
    if t == "UP" and _green(b) and _red(c) and _v(c,"close") < _mid(b) and _v(c,"open") > _v(b,"close"):
        add("Dark Cloud Cover", "SELL")
    if abs(_v(b,"low")-_v(c,"low")) <= max(_rng(b),_rng(c))*.08:
        if t == "DOWN" and _red(b) and _green(c): add("Tweezer Bottom", "BUY")
    if abs(_v(b,"high")-_v(c,"high")) <= max(_rng(b),_rng(c))*.08:
        if t == "UP" and _green(b) and _red(c): add("Tweezer Top", "SELL")
    if t == "DOWN" and _red(b) and _green(c) and abs(_v(c,"close")-_v(b,"close")) <= max(_rng(b),_rng(c))*.08:
        add("Bullish Counterattack", "BUY")
    if t == "UP" and _green(b) and _red(c) and abs(_v(c,"close")-_v(b,"close")) <= max(_rng(b),_rng(c))*.08:
        add("Bearish Counterattack", "SELL")
    # Three-candle reversal patterns.
    small_b = _body(b)/_rng(b) <= .30
    if t3 == "DOWN" and _red(a) and small_b and _green(c) and _v(c,"close") > _mid(a):
        add("Morning Star", "BUY")
    if t3 == "UP" and _green(a) and small_b and _red(c) and _v(c,"close") < _mid(a):
        add("Evening Star", "SELL")
    # Three Inside patterns: the second candle body is contained within the
    # first candle body; the third candle confirms beyond the first candle open.
    if t3 == "DOWN" and _red(a) and _green(b) and _v(b,"open") > _v(a,"close") and _v(b,"close") < _v(a,"open") and _green(c) and _v(c,"close") > _v(a,"open"):
        add("Three Inside Up", "BUY")
    if t3 == "UP" and _green(a) and _red(b) and _v(b,"open") < _v(a,"close") and _v(b,"close") > _v(a,"open") and _red(c) and _v(c,"close") < _v(a,"open"):
        add("Three Inside Down", "SELL")
    if t3 == "DOWN" and all(_green(x) for x in (a,b,c)) and _v(b,"close") > _v(a,"close") and _v(c,"close") > _v(b,"close"):
        add("Three White Soldiers", "BUY", "continuation")
    if t3 == "UP" and all(_red(x) for x in (a,b,c)) and _v(b,"close") < _v(a,"close") and _v(c,"close") < _v(b,"close"):
        add("Three Black Crows", "SELL", "continuation")
    # PDF's three-outside patterns are engulfing + follow-through.
    if len(bars) >= 4:
        x,y,z=bars[-3],bars[-2],bars[-1]
        if t == "DOWN" and _red(x) and _green(y) and _v(y,"open") <= _v(x,"close") and _v(y,"close") >= _v(x,"open") and _green(z) and _v(z,"close") > _v(y,"close"):
            add("Three Outside Up", "BUY")
        if t == "UP" and _green(x) and _red(y) and _v(y,"open") >= _v(x,"close") and _v(y,"close") <= _v(x,"open") and _red(z) and _v(z,"close") < _v(y,"close"):
            add("Three Outside Down", "SELL")
    # Continuation patterns: rising/falling three methods (five bars).
    if len(bars) >= 5:
        p=bars[-5:]
        if _green(p[0]) and all(_red(q) for q in p[1:4]) and _green(p[4]) and max(_v(q,"high") for q in p[1:4]) < _v(p[0],"high") and min(_v(q,"low") for q in p[1:4]) > _v(p[0],"low") and _v(p[4],"close") > _v(p[0],"high"):
            add("Rising Three Methods", "BUY", "continuation")
        if _red(p[0]) and all(_green(q) for q in p[1:4]) and _red(p[4]) and min(_v(q,"low") for q in p[1:4]) > _v(p[0],"low") and max(_v(q,"high") for q in p[1:4]) < _v(p[0],"high") and _v(p[4],"close") < _v(p[0],"low"):
            add("Falling Three Methods", "SELL", "continuation")
    return out

def analyze_5m_candlesticks(bars):
    """Strict 5m/5m decision: trend context, >=2 independent confirmations."""
    if len(bars) < 30: return None, 0, ["Need 30+ completed 5m candles"]
    patterns = detect_patterns(bars)
    directional = [p for p in patterns if p["direction"] in ("BUY","SELL")]
    dirs = {p["direction"] for p in directional}
    if len(dirs) > 1:
        return None, 0, ["Conflicting bullish/bearish candle patterns; NO TRADE"]
    if not directional:
        return None, 0, ["No confirmed PDF candlestick setup"]
    # Strict mode: require two distinct pattern confirmations, or one 3-candle
    # strong reversal/continuation plus directional close relative to prior bar.
    direction = next(iter(dirs))
    same = [p for p in directional if p["direction"] == direction]
    strong = {"Morning Star","Evening Star","Three White Soldiers","Three Black Crows",
              "Three Outside Up","Three Outside Down","Rising Three Methods","Falling Three Methods"}
    last = bars[-1]
    follow = (_green(last) if direction == "BUY" else _red(last))
    if len(same) < 2 and not (any(p["pattern"] in strong for p in same) and follow):
        return None, 0, ["Only one weak pattern confirmation; strict filter says wait"]
    # Do not use arbitrary win-rate confidence; score is rule-strength only.
    score = min(95, 70 + 8*len(same))
    return direction, score, ["PDF candle-pattern confirmation: " + ", ".join(p["pattern"] for p in same),
                              "5-minute trend context checked; latest candle fully closed",
                              "Next 5-minute candle entry model; 5-minute expiry"]

def backtest_5m(bars, payout_percent=None):
    """Chronological 60/20/20 replay, next 5m open to next 5m close."""
    if len(bars) < 150: return {"error":"Need at least 150 historical closed 5m candles"}
    n=len(bars); splits={"development":int(n*.6),"validation":int(n*.8),"test":n}
    records=[]
    # At decision i, bars[:i+1] are available; entry at i+1 open, exit at i+1 close.
    for i in range(30,n-1):
        direction,score,reasons=analyze_5m_candlesticks(bars[:i+1])
        if direction not in ("BUY","SELL"): continue
        entry=float(bars[i+1]["open"]); exit_price=float(bars[i+1]["close"])
        outcome="TIE" if exit_price==entry else ("WIN" if ((direction=="BUY" and exit_price>entry) or (direction=="SELL" and exit_price<entry)) else "LOSS")
        split="development" if i < splits["development"] else ("validation" if i < splits["validation"] else "test")
        records.append({"index":i,"direction":direction,"outcome":outcome,"split":split,"score":score,"reasons":reasons})
    def metrics(rows):
        w=sum(x["outcome"]=="WIN" for x in rows); l=sum(x["outcome"]=="LOSS" for x in rows); t=sum(x["outcome"]=="TIE" for x in rows); d=w+l
        payout=float(payout_percent) if payout_percent is not None else None
        return {"trades":len(rows),"wins":w,"losses":l,"ties":t,
                "win_rate_ex_ties_percent":round(100*w/d,2) if d else None,
                "breakeven_win_rate_percent":round(100/(1+payout/100),2) if payout and payout>0 else None,
                "estimated_net_per_unit_stake":round(w*payout/100-l,4) if payout and payout>0 else None}
    return {"timeframe":"5min","expiry":"5min","overall":metrics(records),
            "splits":{name:metrics([x for x in records if x["split"]==name]) for name in splits},
            "trades":records[-300:],
            "warning":"Candle-only approximation. No spread, payout variation, execution delay, OTC, or news effects modeled. Research only."}
