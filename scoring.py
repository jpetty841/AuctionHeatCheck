"""
Heat score engine.

Scores each Manheim consignment 0–100 across five 20-point signals:

  1. Regional days supply    — low supply = high demand pressure
  2. Consignment lot age     — fresh units = motivated seller, better condition
  3. 30-day price trend      — rising prices = market momentum
  4. Segment turn rate       — avg DOM in sold history
  5. Search velocity         — listing scarcity proxy (listing count in DMA)

Scoring is intentionally transparent: every vehicle gets a SignalBreakdown
explaining why each signal fired or didn't.

Premium estimate:
  Derived from score using a simple linear mapping calibrated against
  historical Manheim Nashville premiums:
    Score 80-100 → +6% to +12% above MMR
    Score 65-79  → +2% to +6%
    Score 50-64  → -1% to +2%
    Score 35-49  → -4% to -1%
    Score 0-34   → -10% to -4%
"""

from __future__ import annotations

import logging
from typing import Optional

from app.core.config import get_settings
from app.models.vehicle import (
    HeatLabel,
    ManheimVehicle,
    MarketSignals,
    SignalBreakdown,
    VehicleScore,
)

logger = logging.getLogger(__name__)
settings = get_settings()


def _score_regional_supply(supply_days: Optional[float]) -> tuple[int, str]:
    """20 pts if supply is critically low; partial credit for moderate tightness."""
    if supply_days is None:
        return 10, "No supply data — partial credit"
    if supply_days <= settings.supply_hot_threshold_days:
        return 20, f"{supply_days:.0f}d supply (hot threshold ≤{settings.supply_hot_threshold_days}d)"
    if supply_days <= 40:
        return 14, f"{supply_days:.0f}d supply (moderately tight)"
    if supply_days <= settings.supply_cold_threshold_days:
        return 7, f"{supply_days:.0f}d supply (adequate)"
    return 0, f"{supply_days:.0f}d supply (oversupplied, ≥{settings.supply_cold_threshold_days}d)"


def _score_lot_age(lot_days: Optional[int]) -> tuple[int, str]:
    """20 pts for fresh consignments; stale units score lower."""
    if lot_days is None:
        return 10, "Lot age unknown — partial credit"
    if lot_days <= settings.lot_age_hot_days:
        return 20, f"{lot_days}d on lot (fresh, ≤{settings.lot_age_hot_days}d)"
    if lot_days <= 30:
        return 13, f"{lot_days}d on lot (moderate)"
    if lot_days <= settings.lot_age_cold_days:
        return 6, f"{lot_days}d on lot (aged)"
    return 0, f"{lot_days}d on lot (stale, ≥{settings.lot_age_cold_days}d — inspect carefully)"


def _score_price_trend(trend_pct: Optional[float]) -> tuple[int, str]:
    """20 pts for strongly rising prices; negative trend penalized."""
    if trend_pct is None:
        return 10, "Price trend unavailable — partial credit"
    if trend_pct >= 3.0:
        return 20, f"+{trend_pct:.1f}% 30-day trend (strong appreciation)"
    if trend_pct >= 1.0:
        return 15, f"+{trend_pct:.1f}% 30-day trend (modest appreciation)"
    if trend_pct >= -1.0:
        return 10, f"{trend_pct:.1f}% 30-day trend (stable)"
    if trend_pct >= -3.0:
        return 5, f"{trend_pct:.1f}% 30-day trend (softening)"
    return 0, f"{trend_pct:.1f}% 30-day trend (declining)"


def _score_turn_rate(avg_dom: Optional[float]) -> tuple[int, str]:
    """20 pts for fast-turning inventory (low avg days on market)."""
    if avg_dom is None:
        return 10, "Turn rate unavailable — partial credit"
    if avg_dom <= 15:
        return 20, f"{avg_dom:.0f}d avg DOM (flying off lots)"
    if avg_dom <= 25:
        return 15, f"{avg_dom:.0f}d avg DOM (fast turn)"
    if avg_dom <= 40:
        return 10, f"{avg_dom:.0f}d avg DOM (normal)"
    if avg_dom <= 60:
        return 5, f"{avg_dom:.0f}d avg DOM (slow)"
    return 0, f"{avg_dom:.0f}d avg DOM (stagnant)"


def _score_search_velocity(velocity_pct: Optional[float]) -> tuple[int, str]:
    """20 pts for high scarcity (low listing count → high velocity percentile)."""
    if velocity_pct is None:
        return 10, "Search velocity unavailable — partial credit"
    if velocity_pct >= 85:
        return 20, f"Top {100-velocity_pct:.0f}% scarcity — very few regional listings"
    if velocity_pct >= 65:
        return 15, f"Top {100-velocity_pct:.0f}% scarcity — limited regional listings"
    if velocity_pct >= 45:
        return 10, f"Moderate regional availability"
    if velocity_pct >= 25:
        return 5, f"Well-stocked regionally"
    return 0, f"Oversupplied — {int(velocity_pct)}th percentile or lower"


def _heat_label(score: int) -> HeatLabel:
    if score >= 80:
        return HeatLabel.HOT
    if score >= 65:
        return HeatLabel.WARM
    if score >= 50:
        return HeatLabel.NEUTRAL
    if score >= 35:
        return HeatLabel.COOL
    return HeatLabel.COLD


def _estimate_premium(score: int, mmr: Optional[float]) -> tuple[Optional[float], Optional[float]]:
    """
    Map score → expected premium % above/below MMR.
    Linear interpolation within each band, calibrated to historical auction data.
    Returns (premium_pct, estimated_auction_price).
    """
    if score >= 80:
        pct = 6.0 + (score - 80) * (6.0 / 20)    # 6–12%
    elif score >= 65:
        pct = 2.0 + (score - 65) * (4.0 / 15)    # 2–6%
    elif score >= 50:
        pct = -1.0 + (score - 50) * (3.0 / 15)   # -1 to +2%
    elif score >= 35:
        pct = -4.0 + (score - 35) * (3.0 / 15)   # -4 to -1%
    else:
        pct = -10.0 + score * (6.0 / 35)          # -10 to -4%

    pct = round(pct, 1)
    est_price = round(mmr * (1 + pct / 100), 0) if mmr else None
    return pct, est_price


def score_vehicle(
    vehicle: ManheimVehicle,
    signals: Optional[MarketSignals],
) -> VehicleScore:
    """
    Score a single vehicle using its Manheim data and Marketcheck market signals.
    All five signal components are computed and documented.
    """
    s = signals  # shorthand

    supply_pts, supply_note = _score_regional_supply(s.regional_days_supply if s else None)
    age_pts, age_note = _score_lot_age(vehicle.lot_days)
    trend_pts, trend_note = _score_price_trend(s.price_trend_30d_pct if s else None)
    turn_pts, turn_note = _score_turn_rate(s.avg_dom if s else None)
    velocity_pts, velocity_note = _score_search_velocity(s.search_velocity_percentile if s else None)

    total = supply_pts + age_pts + trend_pts + turn_pts + velocity_pts
    label = _heat_label(total)
    premium_pct, est_price = _estimate_premium(total, vehicle.mmr)

    breakdown = SignalBreakdown(
        regional_supply=supply_pts,
        lot_age=age_pts,
        price_trend=trend_pts,
        turn_rate=turn_pts,
        search_velocity=velocity_pts,
        regional_supply_note=supply_note,
        lot_age_note=age_note,
        price_trend_note=trend_note,
        turn_rate_note=turn_note,
        search_velocity_note=velocity_note,
    )

    logger.debug(
        "Scored %s %d %s %s → %d (%s)",
        vehicle.vin, vehicle.year, vehicle.make, vehicle.model, total, label,
    )

    return VehicleScore(
        vin=vehicle.vin,
        run_number=vehicle.run_number,
        year=vehicle.year,
        make=vehicle.make,
        model=vehicle.model,
        trim=vehicle.trim,
        mileage=vehicle.mileage,
        color=vehicle.color,
        condition_grade=vehicle.condition_grade,
        mmr=vehicle.mmr,
        segment=vehicle.segment,
        heat_score=total,
        heat_label=label,
        signals=breakdown,
        market=s,
        estimated_premium_pct=premium_pct,
        estimated_auction_price=est_price,
        auction_run_date=vehicle.run_date,
    )


def score_batch(
    vehicles: list[ManheimVehicle],
    signals_map: dict[tuple[str, str], MarketSignals],
) -> list[VehicleScore]:
    """
    Score a full run list. signals_map is keyed by (make, model).
    Returns scores sorted by heat_score descending.
    """
    scored = []
    for v in vehicles:
        key = (v.make, v.model)
        signals = signals_map.get(key)
        if not signals:
            logger.warning("No market signals for %s %s — scoring with partial data", v.make, v.model)
        scored.append(score_vehicle(v, signals))

    scored.sort(key=lambda s: s.heat_score, reverse=True)
    logger.info(
        "Scored %d vehicles. Hot: %d, Warm: %d, Neutral: %d, Cool: %d, Cold: %d",
        len(scored),
        sum(1 for s in scored if s.heat_label == HeatLabel.HOT),
        sum(1 for s in scored if s.heat_label == HeatLabel.WARM),
        sum(1 for s in scored if s.heat_label == HeatLabel.NEUTRAL),
        sum(1 for s in scored if s.heat_label == HeatLabel.COOL),
        sum(1 for s in scored if s.heat_label == HeatLabel.COLD),
    )
    return scored
