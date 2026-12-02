"""Versioned paper terms. Market quantity and brackets are fixed before approval."""

from dataclasses import replace
from math import floor
from pydantic import Field
from typing import Literal

from .planner import Draft, preview

MARKET_WINDOW = 0.001  # symmetric 10 bps, not an exchange fill model


class TradeDraft(Draft):
    allocation_pct: int = Field(default=100, ge=5, le=100, strict=True)
    leverage: int = Field(default=1, ge=1, le=3, strict=True)
    order_type: Literal["LIMIT", "MARKET"] = "LIMIT"
    exit_mode: Literal["FIXED", "BB_TRAIL"] = "FIXED"
    expiry_minutes: Literal[5, 15, 30, 60, 90] = 30


# V12 paper assumptions, not exchange specifications. Solve isolated margin +
# net P&L = maintenance * current notional (entry and closing fees included).
MAINTENANCE = 0.005
STOP_BUFFER = 0.01


def liquidation(entry, side, leverage, fee, maintenance):
    s = 1 if side == "LONG" else -1
    return max(0, entry * (s + fee - 1 / leverage) / (s - fee - maintenance))


def check_stop(entry, stop, side, leverage, fee, maintenance, buffer):
    liq = liquidation(entry, side, leverage, fee, maintenance)
    if (stop - liq) * (1 if side == "LONG" else -1) <= entry * buffer:
        raise ValueError(
            "Unsafe technical stop: leave more than 1% of entry between stop and estimated liquidation."
        )
    return liq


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
    allocated = equity * d.allocation_pct / 100
    cfg = replace(cfg, max_leverage=d.leverage * d.allocation_pct / 100)
    liq = check_stop(
        adverse, d.stop, d.side, d.leverage, cfg.fee_rate, MAINTENANCE, STOP_BUFFER
    )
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
        version=2,
        allocation_pct=d.allocation_pct,
        leverage=d.leverage,
        allocation=allocated,
        margin=entry * qty / d.leverage,
        maintenance=MAINTENANCE,
        stop_buffer=STOP_BUFFER,
        liquidation=liq,
        activation_pct=0.01 if d.exit_mode == "BB_TRAIL" else None,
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
