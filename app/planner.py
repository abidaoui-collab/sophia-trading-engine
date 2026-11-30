"""Read-only desk analytics. No engine, storage or execution dependency."""

from collections import defaultdict
from math import floor, isfinite
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

H4 = 14400
Price = Annotated[float, Field(gt=0.000001, le=1e9, allow_inf_nan=False)]


class Draft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    side: Literal["LONG", "SHORT"]
    entry: Price
    stop: Price
    mode: Literal["band", "ratio", "price"]
    desired_rr: float = Field(gt=0, le=100, allow_inf_nan=False)
    target: Price | None = None


def preview(d, cfg, equity, band):
    sign = 1 if d.side == "LONG" else -1
    entry, stop, fee = d.entry, d.stop, cfg.fee_rate
    distance = sign * (entry - stop)
    if distance <= 0:
        raise ValueError("Stop must be on the loss side of entry.")
    if not isfinite(equity) or equity <= 0 or not isfinite(band) or band <= 0:
        raise ValueError("Positive equity and a valid opposite band are required.")
    loss = distance + fee * (entry + stop)
    qty = (
        floor(
            min(equity * cfg.max_equity_risk / loss, equity * cfg.max_leverage / entry)
            * 1e6
        )
        / 1e6
    )
    if qty <= 0:
        raise ValueError("Size rounds to zero at pilot precision.")
    # Solve sign*(target-entry) - fee*(entry+target) = desired_rr * loss.
    required = (entry * (sign + fee) + d.desired_rr * loss) / (sign - fee)
    target = {"band": band, "price": d.target, "ratio": required}[d.mode]
    if target is None or target <= 0 or sign * (target - entry) <= 0:
        raise ValueError("Target must be positive and on the profit side of entry.")
    gross = sign * (target - entry)
    reward = gross - fee * (entry + target)
    return dict(
        entry=entry,
        stop=stop,
        target=target,
        band=band,
        quantity=qty,
        notional=qty * entry,
        risk_usd=qty * loss,
        risk_pct=100 * qty * loss / equity,
        reward_usd=qty * reward,
        gross_rr=gross / distance,
        net_rr=reward / loss,
        desired_target=required if required > 0 else None,
        beyond_bb_pct=max(0, 100 * sign * (required - band) / band)
        if required > 0
        else None,
    )


def swings(candles, as_of):
    """Strict 2-left/2-right pivots; levels exist only from right bar CLOSE."""
    closed = [c for c in candles if c["open_ts"] + H4 <= as_of]
    days = defaultdict(list)
    for c in closed:
        days[int(c["open_ts"] // 86400) * 86400].append(c)
    daily = [
        dict(
            open_ts=t,
            high=max(c["high"] for c in bars),
            low=min(c["low"] for c in bars),
        )
        for t, bars in days.items()
        if [c["open_ts"] for c in bars] == [t + i * H4 for i in range(6)]
    ]
    result = []
    for bars, period, frame in [(closed, H4, "4H"), (daily, 86400, "1D")]:
        for i in range(2, len(bars) - 2):
            w = bars[i - 2 : i + 3]
            if any(
                b["open_ts"] != w[0]["open_ts"] + j * period for j, b in enumerate(w)
            ):
                continue
            center = w[2]
            for key, kind, direction in [
                ("low", "support", -1),
                ("high", "resistance", 1),
            ]:
                if all(direction * (center[key] - w[j][key]) > 0 for j in (0, 1, 3, 4)):
                    result.append(
                        dict(
                            frame=frame,
                            kind=kind,
                            price=center[key],
                            pivot=center["open_ts"],
                            confirmed=w[-1]["open_ts"] + period,
                        )
                    )
    return result
