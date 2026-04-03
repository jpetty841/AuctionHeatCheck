from __future__ import annotations
from datetime import datetime
from enum import Enum
from typing import Optional
from pydantic import BaseModel, Field, field_validator


class HeatLabel(str, Enum):
    HOT = "Hot"
    WARM = "Warm"
    NEUTRAL = "Neutral"
    COOL = "Cool"
    COLD = "Cold"


class ManheimVehicle(BaseModel):
    """Normalized row from the Manheim weekly run list CSV."""

    run_number: str
    vin: str
    year: int
    make: str
    model: str
    trim: Optional[str] = None
    mileage: int
    color: Optional[str] = None
    condition_grade: Optional[float] = None   # Manheim CR grade 1.0–5.0
    lot_days: Optional[int] = None            # days since seller acquired
    seller_type: Optional[str] = None         # dealer, fleet, rental, etc.
    lane: Optional[str] = None
    run_date: Optional[datetime] = None
    mmr: Optional[float] = None               # Manheim Market Report value

    @field_validator("vin")
    @classmethod
    def vin_upper(cls, v: str) -> str:
        return v.strip().upper()

    @field_validator("make", "model")
    @classmethod
    def title_case(cls, v: str) -> str:
        return v.strip().title()

    @property
    def segment(self) -> str:
        """Rough segment bucket for supply lookups."""
        trucks = {"f-150", "f150", "silverado", "sierra", "ram 1500", "tundra", "tacoma"}
        suvs = {"explorer", "traverse", "pilot", "highlander", "pathfinder",
                "grand cherokee", "4runner", "telluride", "palisade", "atlas"}
        evs = {"model 3", "model y", "model s", "bolt", "leaf", "ioniq", "mach-e"}
        luxury_makes = {"bmw", "mercedes-benz", "audi", "lexus", "cadillac",
                        "lincoln", "acura", "infiniti", "porsche", "genesis"}

        model_lower = self.model.lower()
        if any(t in model_lower for t in trucks):
            return "truck"
        if any(s in model_lower for s in suvs):
            return "suv"
        if any(e in model_lower for e in evs):
            return "ev"
        if self.make.lower() in luxury_makes:
            return "luxury"
        return "sedan"


class MarketSignals(BaseModel):
    """Aggregated Marketcheck data for a make/model in the Nashville DMA."""

    make: str
    model: str
    regional_days_supply: Optional[float] = None    # days of inventory on hand
    avg_dom: Optional[float] = None                  # avg days on market (sold)
    listing_count: Optional[int] = None              # active listings in radius
    price_trend_30d_pct: Optional[float] = None      # % price change, 30 days
    search_velocity_percentile: Optional[float] = None  # 0–100, top = hot
    fetched_at: datetime = Field(default_factory=datetime.utcnow)


class SignalBreakdown(BaseModel):
    """Per-signal scores (0 or 20 each) with rationale."""

    regional_supply: int = Field(ge=0, le=20)
    lot_age: int = Field(ge=0, le=20)
    price_trend: int = Field(ge=0, le=20)
    turn_rate: int = Field(ge=0, le=20)
    search_velocity: int = Field(ge=0, le=20)

    regional_supply_note: str = ""
    lot_age_note: str = ""
    price_trend_note: str = ""
    turn_rate_note: str = ""
    search_velocity_note: str = ""


class VehicleScore(BaseModel):
    """Final scored output for a single consignment."""

    vin: str
    run_number: str
    year: int
    make: str
    model: str
    trim: Optional[str]
    mileage: int
    color: Optional[str]
    condition_grade: Optional[float]
    mmr: Optional[float]
    segment: str

    # Score
    heat_score: int = Field(ge=0, le=100)
    heat_label: HeatLabel
    signals: SignalBreakdown
    market: Optional[MarketSignals]

    # Derived
    estimated_premium_pct: Optional[float] = None   # expected % above/below MMR
    estimated_auction_price: Optional[float] = None

    scored_at: datetime = Field(default_factory=datetime.utcnow)
    auction_run_date: Optional[datetime] = None

    @property
    def bid_guidance(self) -> str:
        if self.heat_label == HeatLabel.HOT:
            return "Bid 6–12% above MMR. Strong regional demand, limited supply."
        if self.heat_label == HeatLabel.WARM:
            return "Bid up to 4% above MMR. Solid demand, watch condition."
        if self.heat_label == HeatLabel.NEUTRAL:
            return "Bid at MMR. Market-rate unit, no urgency."
        if self.heat_label == HeatLabel.COOL:
            return "Bid 3–5% below MMR. Soft segment, negotiate."
        return "Pass or bid 8%+ below MMR. Oversupplied segment."
