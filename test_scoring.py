"""
Tests for the scoring engine and CSV normalizer.

Run with: pytest tests/ -v
"""

from __future__ import annotations
from datetime import datetime
import pytest

from app.core.normalizer import parse_runlist_csv
from app.core.scoring import score_vehicle, score_batch, _heat_label, _estimate_premium
from app.models.vehicle import ManheimVehicle, MarketSignals, HeatLabel


# ──────────────────────────────────────────────────────────────────────────────
#  Fixtures
# ──────────────────────────────────────────────────────────────────────────────

SAMPLE_CSV = """\
Run Number,VIN,Year,Make,Model,Trim,Mileage,Color,CR Grade,Days in Inventory,Seller Type,Lane,Run Date,MMR
101,1FTFW1ET0DFC10312,2022,Ford,F-150,XLT 4WD,38200,Oxford White,3.5,4,Dealer,A1,04/09/2026,35800
102,3C6RR7LT8EG999999,2022,RAM,1500,Big Horn 4WD,22100,Bright White,4.0,2,Dealer,A2,04/09/2026,38500
103,1HGBH41JXMN109186,2021,Honda,Civic,LX,72400,Lunar Silver,,41,Rental,B3,04/09/2026,16200
104,BAD_VIN,,Ford,F-150,,0,,,,,,
105,5YJ3E1EA8KF999999,2021,Tesla,Model 3,Long Range AWD,38900,Pearl White,3.8,62,Private,C1,04/09/2026,31200
"""

MINIMAL_CSV = """\
VIN,Year,Make,Model,Odometer
1FTFW1ET0DFC10312,2022,Ford,F-150,38200
"""


@pytest.fixture
def f150() -> ManheimVehicle:
    return ManheimVehicle(
        run_number="101",
        vin="1FTFW1ET0DFC10312",
        year=2022,
        make="Ford",
        model="F-150",
        trim="XLT 4WD",
        mileage=38200,
        color="Oxford White",
        condition_grade=3.5,
        lot_days=4,
        mmr=35800.0,
    )


@pytest.fixture
def civic() -> ManheimVehicle:
    return ManheimVehicle(
        run_number="103",
        vin="1HGBH41JXMN109186",
        year=2021,
        make="Honda",
        model="Civic",
        mileage=72400,
        lot_days=41,
        mmr=16200.0,
    )


@pytest.fixture
def hot_signals() -> MarketSignals:
    return MarketSignals(
        make="Ford",
        model="F-150",
        regional_days_supply=18.0,
        avg_dom=12.0,
        listing_count=8,
        price_trend_30d_pct=4.2,
        search_velocity_percentile=95.0,
    )


@pytest.fixture
def cold_signals() -> MarketSignals:
    return MarketSignals(
        make="Honda",
        model="Civic",
        regional_days_supply=72.0,
        avg_dom=55.0,
        listing_count=190,
        price_trend_30d_pct=-4.5,
        search_velocity_percentile=15.0,
    )


# ──────────────────────────────────────────────────────────────────────────────
#  CSV Normalizer Tests
# ──────────────────────────────────────────────────────────────────────────────

class TestNormalizer:
    def test_parses_standard_csv(self):
        vehicles, errors = parse_runlist_csv(SAMPLE_CSV.encode())
        assert len(vehicles) == 4       # row 4 (BAD_VIN) should fail
        assert len(errors) == 1
        assert errors[0]["error"].startswith("Missing or invalid VIN")

    def test_vin_uppercased(self):
        vehicles, _ = parse_runlist_csv(SAMPLE_CSV.encode())
        for v in vehicles:
            assert v.vin == v.vin.upper()

    def test_make_title_cased(self):
        vehicles, _ = parse_runlist_csv(SAMPLE_CSV.encode())
        assert vehicles[0].make == "Ford"

    def test_mileage_parsed(self):
        vehicles, _ = parse_runlist_csv(SAMPLE_CSV.encode())
        assert vehicles[0].mileage == 38200

    def test_mmr_parsed(self):
        vehicles, _ = parse_runlist_csv(SAMPLE_CSV.encode())
        assert vehicles[0].mmr == 35800.0

    def test_lot_days_parsed(self):
        vehicles, _ = parse_runlist_csv(SAMPLE_CSV.encode())
        assert vehicles[0].lot_days == 4

    def test_run_date_parsed(self):
        vehicles, _ = parse_runlist_csv(SAMPLE_CSV.encode())
        assert vehicles[0].run_date == datetime(2026, 4, 9)

    def test_minimal_csv_columns(self):
        """Should handle CSVs with just the required columns."""
        vehicles, errors = parse_runlist_csv(MINIMAL_CSV.encode())
        assert len(vehicles) == 1
        assert vehicles[0].mileage == 38200
        assert vehicles[0].lot_days is None

    def test_auction_date_override(self):
        override = datetime(2026, 4, 9)
        vehicles, _ = parse_runlist_csv(MINIMAL_CSV.encode(), auction_date=override)
        assert vehicles[0].run_date == override

    def test_segment_truck(self, f150):
        assert f150.segment == "truck"

    def test_segment_ev(self):
        vehicles, _ = parse_runlist_csv(SAMPLE_CSV.encode())
        tesla = next(v for v in vehicles if v.make == "Tesla")
        assert tesla.segment == "ev"


# ──────────────────────────────────────────────────────────────────────────────
#  Scoring Engine Tests
# ──────────────────────────────────────────────────────────────────────────────

class TestHeatLabel:
    @pytest.mark.parametrize("score,expected", [
        (100, HeatLabel.HOT),
        (80, HeatLabel.HOT),
        (79, HeatLabel.WARM),
        (65, HeatLabel.WARM),
        (64, HeatLabel.NEUTRAL),
        (50, HeatLabel.NEUTRAL),
        (49, HeatLabel.COOL),
        (35, HeatLabel.COOL),
        (34, HeatLabel.COLD),
        (0, HeatLabel.COLD),
    ])
    def test_label_boundaries(self, score, expected):
        assert _heat_label(score) == expected


class TestScoreVehicle:
    def test_hot_vehicle_scores_high(self, f150, hot_signals):
        result = score_vehicle(f150, hot_signals)
        assert result.heat_score >= 80
        assert result.heat_label == HeatLabel.HOT

    def test_cold_vehicle_scores_low(self, civic, cold_signals):
        result = score_vehicle(civic, cold_signals)
        assert result.heat_score <= 35
        assert result.heat_label in (HeatLabel.COLD, HeatLabel.COOL)

    def test_no_signals_gives_partial_scores(self, f150):
        result = score_vehicle(f150, None)
        # All 5 signals at partial = 5 * 10 = 50, lot_days=4 upgrades lot_age to 20
        assert 30 <= result.heat_score <= 70

    def test_signal_breakdown_sums_to_total(self, f150, hot_signals):
        result = score_vehicle(f150, hot_signals)
        total = sum([
            result.signals.regional_supply,
            result.signals.lot_age,
            result.signals.price_trend,
            result.signals.turn_rate,
            result.signals.search_velocity,
        ])
        assert total == result.heat_score

    def test_each_signal_max_20(self, f150, hot_signals):
        result = score_vehicle(f150, hot_signals)
        for field in ("regional_supply", "lot_age", "price_trend", "turn_rate", "search_velocity"):
            val = getattr(result.signals, field)
            assert 0 <= val <= 20, f"{field} out of range: {val}"

    def test_bid_guidance_present(self, f150, hot_signals):
        result = score_vehicle(f150, hot_signals)
        assert len(result.bid_guidance) > 10

    def test_premium_estimate_positive_for_hot(self, f150, hot_signals):
        result = score_vehicle(f150, hot_signals)
        assert result.estimated_premium_pct is not None
        assert result.estimated_premium_pct > 0

    def test_premium_estimate_negative_for_cold(self, civic, cold_signals):
        result = score_vehicle(civic, cold_signals)
        assert result.estimated_premium_pct is not None
        assert result.estimated_premium_pct < 0

    def test_auction_price_computed_from_mmr(self, f150, hot_signals):
        result = score_vehicle(f150, hot_signals)
        assert result.estimated_auction_price is not None
        expected = f150.mmr * (1 + result.estimated_premium_pct / 100)
        assert abs(result.estimated_auction_price - expected) < 10

    def test_vin_in_output(self, f150, hot_signals):
        result = score_vehicle(f150, hot_signals)
        assert result.vin == f150.vin.upper()


class TestScoreBatch:
    def test_batch_sorted_descending(self, f150, civic, hot_signals, cold_signals):
        vehicles = [civic, f150]  # civic first (should score lower)
        signals_map = {
            (f150.make, f150.model): hot_signals,
            (civic.make, civic.model): cold_signals,
        }
        results = score_batch(vehicles, signals_map)
        scores = [r.heat_score for r in results]
        assert scores == sorted(scores, reverse=True)

    def test_batch_handles_missing_signals(self, f150):
        results = score_batch([f150], {})
        assert len(results) == 1
        assert 0 <= results[0].heat_score <= 100


class TestPremiumEstimate:
    @pytest.mark.parametrize("score,mmr,expect_positive", [
        (90, 30000, True),
        (70, 30000, True),
        (55, 30000, True),
        (45, 30000, False),
        (20, 30000, False),
    ])
    def test_premium_sign(self, score, mmr, expect_positive):
        pct, price = _estimate_premium(score, mmr)
        assert (pct > 0) == expect_positive

    def test_no_mmr_returns_none_price(self):
        pct, price = _estimate_premium(80, None)
        assert pct is not None
        assert price is None
