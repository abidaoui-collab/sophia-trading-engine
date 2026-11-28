from app.strategy import bands

T0 = 1_700_000_000.0
H4 = 14400

def long_setup_candles():
    """Deterministic downtrend -> hammer touching lower BB -> bullish confirmation."""
    cs, px = [], 2000.0
    for i in range(60):
        o = px; px = px * 0.99; c = px
        cs.append(dict(open_ts=T0 + i * H4, open=o, high=o * 1.002, low=c * 0.998, close=c))
    o = px; c = o * 0.995; low = o * 0.95                          # hammer: long lower wick, tiny body, close near high
    cs.append(dict(open_ts=T0 + 60 * H4, open=o, high=max(o, c) * 1.0005, low=low, close=c))
    px = c
    o = px; c = px * 1.06                                          # confirmation: bullish close above hammer high
    cs.append(dict(open_ts=T0 + 61 * H4, open=o, high=c * 1.002, low=o * 0.999, close=c))
    return cs

def mirror(cs, k=4000.0):
    return [dict(open_ts=c["open_ts"], open=k - c["open"], high=k - c["low"], low=k - c["high"], close=k - c["close"]) for c in cs]
