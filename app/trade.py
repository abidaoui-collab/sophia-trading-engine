"""Versioned paper terms. Market quantity and brackets are fixed before approval."""

from math import floor
from typing import Literal

from .planner import Draft, preview

MARKET_WINDOW = 0.001  # symmetric 10 bps, not an exchange fill model


class TradeDraft(Draft):
    order_type: Literal["LIMIT", "MARKET"] = "LIMIT"
    exit_mode: Literal["FIXED", "BB_TRAIL"] = "FIXED"
    expiry_minutes: Literal[5, 15, 30, 60, 90] = 30


def terms(d, cfg, equity, mark, band, now):
    market = d.order_type == "MARKET"
    entry = mark if market else d.entry
    low, high = (
        (entry * (1 - MARKET_WINDOW), entry * (1 + MARKET_WINDOW))
        if market
        else (entry, entry)
    )
    long = d.side == "LONG"
    adverse = high if long else low
    if (long and d.stop >= low) or (not long and d.stop <= high):
        raise ValueError("Stop must be outside the entry price window.")
    # Ratio price solves the desired NET ratio even at the worst allowed fill.
    worst = preview(d.model_copy(update={"entry": adverse}), cfg, equity, band)
    target = worst["target"]
    if (long and target <= high) or (not long and target >= low):
        raise ValueError("Target must be outside the entry price window.")
    qty = min(worst["quantity"], floor(equity * cfg.max_leverage / high * 1e6) / 1e6)
    if qty <= 0:
        raise ValueError("Quantity rounds to zero.")
    result = preview(
        d.model_copy(update={"entry": entry, "mode": "price", "target": target}),
        cfg,
        equity,
        band,
    )
    factor = qty / result["quantity"]
    for k in ("notional", "risk_usd", "risk_pct", "reward_usd"):
        result[k] *= factor
    result["desired_target"] = worst["desired_target"]
    result["beyond_bb_pct"] = worst["beyond_bb_pct"]
    result["quantity"] = qty
    risk_max = qty * (abs(adverse - d.stop) + cfg.fee_rate * (adverse + d.stop))
    approved = dict(
        version=1,
        side=d.side,
        order_type=d.order_type,
        exit_mode=d.exit_mode,
        target_mode=d.mode,
        desired_rr=d.desired_rr,
        entry=entry,
        stop=d.stop,
        target=target,
        quantity=qty,
        equity=equity,
        band=band,
        low=low,
        high=high,
        max_risk=risk_max,
        fee=cfg.fee_rate,
        trails=[cfg.trail_pct, cfg.touch_trail_pct, cfg.cross_trail_pct],
        expiry_minutes=d.expiry_minutes,
        issued=now,
        deadline=now + 30,
    )
    return result, approved
