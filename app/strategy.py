"""4H Bollinger strategy (20, 2). Candles: dicts with open_ts, high, low, close; only CLOSED candles."""
from statistics import mean, pstdev
from .engine import request_id

def bands(closes, n=20, k=2.0):
    w = closes[-n:]
    m = mean(w); s = pstdev(w)
    return m + k * s, m, m - k * s

def on_closed_4h(engine, symbol, candles, now, n=20):
    """Evaluate the latest closed 4H candle; submit an idempotent paper limit order, or None."""
    if len(candles) < n:
        return None
    c = engine.cfg
    last = candles[-1]
    upper, mid, lower = bands([x["close"] for x in candles], n)
    engine.cancel_pending_on_cross(last["close"], upper, lower, now)
    side = None
    if last["low"] <= lower * (1 + c.touch_pct) and last["close"] >= lower * (1 - c.cross_pct):
        side, lim = "LONG", lower
    elif last["high"] >= upper * (1 - c.touch_pct) and last["close"] <= upper * (1 + c.cross_pct):
        side, lim = "SHORT", upper
    if not side:
        return None
    stop = lim * (1 - c.initial_stop_pct) if side == "LONG" else lim * (1 + c.initial_stop_pct)
    res = engine.submit(request_id(symbol, side, last["open_ts"]), side, lim, stop, now,
                        target_band=upper if side == "LONG" else lower)
    return {**res, "side": side, "upper": upper, "lower": lower}
