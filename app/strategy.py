"""Closed-4H reversal strategy: RSI14 / RSI-SMA14 reversal + RSI threshold + BB(20,2) touch + hammer
(or shooting star for shorts) + confirmation candle. Candles: dicts open_ts, open, high, low, close;
CLOSED candles only, oldest first. The last candle is the confirmation candle, the one before is the setup."""
from dataclasses import dataclass
from statistics import mean, pstdev

from .engine import request_id


@dataclass(frozen=True)
class Params:
    rsi_len: int = 14
    rsi_sma_len: int = 14
    bb_len: int = 20
    bb_k: float = 2.0
    rsi_long_max: float = 30.0    # RSI at or below this (oversold) ...
    rsi_short_min: float = 70.0   # ... or at or above this (overbought) ...
    rsi_lookback: int = 5         # ... in at least one of the last N completed candles (incl. confirmation)
    wick_to_body: float = 2.0     # hammer: long wick >= 2x body, opposite wick <= body


def rsi_series(closes, n=14):
    """Wilder RSI; list aligned to closes, None until defined."""
    out = [None] * len(closes)
    if len(closes) <= n:
        return out
    gains = [max(closes[i] - closes[i - 1], 0) for i in range(1, len(closes))]
    losses = [max(closes[i - 1] - closes[i], 0) for i in range(1, len(closes))]
    ag, al = sum(gains[:n]) / n, sum(losses[:n]) / n
    def val(ag, al):
        return 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    out[n] = val(ag, al)
    for i in range(n + 1, len(closes)):
        ag = (ag * (n - 1) + gains[i - 1]) / n
        al = (al * (n - 1) + losses[i - 1]) / n
        out[i] = val(ag, al)
    return out


def sma_series(xs, n):
    out = [None] * len(xs)
    for i in range(len(xs)):
        w = xs[max(0, i - n + 1): i + 1]
        if i - n + 1 >= 0 and all(v is not None for v in w):
            out[i] = sum(w) / n
    return out


def bands_at(closes, i, n=20, k=2.0):
    w = closes[i - n + 1: i + 1]
    m = mean(w); s = pstdev(w)
    return m + k * s, m, m - k * s


def bands(closes, n=20, k=2.0):
    return bands_at(closes, len(closes) - 1, n, k)


def is_hammer(c, p, bullish=True):
    body = abs(c["close"] - c["open"])
    top, bot = max(c["open"], c["close"]), min(c["open"], c["close"])
    lower, upper = bot - c["low"], c["high"] - top
    rng = c["high"] - c["low"]
    if rng <= 0:
        return False
    body = max(body, 1e-9 * c["close"])
    long_w, short_w = (lower, upper) if bullish else (upper, lower)
    return long_w >= p.wick_to_body * body and short_w <= body


def evaluate(candles, p=Params(), detail=False):
    """Returns {side, gates, entry} or None. With detail=True returns both sides' per-gate results."""
    need = p.bb_len + 2 * p.rsi_sma_len + 2
    if len(candles) < need:
        return None
    closes = [x["close"] for x in candles]
    rsi = rsi_series(closes, p.rsi_len)
    rsi_sma = sma_series(rsi, p.rsi_sma_len)
    s, c = candles[-2], candles[-1]
    r3, m3 = rsi[-3:], rsi_sma[-3:]
    if None in r3 or None in m3:
        return None
    r_s, r_c, m_s, m_c = r3[1], r3[2], m3[1], m3[2]
    recent = [v for v in rsi[-max(1, p.rsi_lookback):] if v is not None]
    up_s, _, lo_s = bands_at(closes, len(closes) - 2, p.bb_len, p.bb_k)
    long_g = {
        "bb_touch": s["low"] <= lo_s, "rsi_threshold": any(v <= p.rsi_long_max for v in recent),
        "rsi_reversal": r3[0] < r3[1] < r3[2] and m3[0] < m3[1] < m3[2],   # two successive rises, both lines
        "hammer": is_hammer(s, p, True),
        "confirmation": c["close"] > c["open"] and c["close"] > s["high"]}
    short_g = {
        "bb_touch": s["high"] >= up_s, "rsi_threshold": any(v >= p.rsi_short_min for v in recent),
        "rsi_reversal": r3[0] > r3[1] > r3[2] and m3[0] > m3[1] > m3[2],   # two successive falls, both lines
        "hammer": is_hammer(s, p, False),
        "confirmation": c["close"] < c["open"] and c["close"] < s["low"]}
    ind = {"rsi_setup": r_s, "rsi_confirm": r_c, "rsi_sma_setup": m_s, "rsi_sma_confirm": m_c,
           "bb_upper_setup": up_s, "bb_lower_setup": lo_s}
    if detail:
        # Seven visible checks, identical in aggregate to the five historical predicates.
        checks = {}
        for side, g in (("LONG", long_g), ("SHORT", short_g)):
            long = side == "LONG"
            checks[side] = {"Band touch": g["bb_touch"], "RSI threshold": g["rsi_threshold"],
                            "RSI reversal": r3[0] < r3[1] < r3[2] if long else r3[0] > r3[1] > r3[2],
                            "RSI average reversal": m3[0] < m3[1] < m3[2] if long else m3[0] > m3[1] > m3[2],
                            "Setup wick": g["hammer"],
                            "Confirmation direction": c['close'] > c['open'] if long else c['close'] < c['open'],
                            "Setup breakout": c['close'] > s['high'] if long else c['close'] < s['low']}
        return {"LONG": long_g, "SHORT": short_g, "checks": checks, "indicators": ind}
    for side, g in (("LONG", long_g), ("SHORT", short_g)):
        if all(g.values()):
            return {"side": side, "gates": g, "entry": c["close"], "indicators": ind}
    return None


def on_closed_4h(engine, symbol, candles, now, p=Params()):
    """Evaluate closed 4H candles; submit an idempotent paper limit order at the confirmation close."""
    sig = evaluate(candles, p)
    if not sig:
        return None
    side, entry = sig["side"], sig["entry"]
    stop = entry * (1 - engine.cfg.initial_stop_pct) if side == "LONG" else entry * (1 + engine.cfg.initial_stop_pct)
    res = engine.submit(request_id(symbol, side, candles[-1]["open_ts"]), side, entry, stop, now,
                        signal={"gates": sig["gates"], "indicators": sig["indicators"]})
    return {**res, "side": side}
