"""
Azure Function App — Manheim Nashville Heat Index

Three functions:

  ingest_runlist   — BlobTrigger: fires when a CSV lands in manheim-runlists
                     Parses the run list, fetches Marketcheck signals,
                     scores all vehicles, writes results to Cosmos DB.

  get_scores       — HttpTrigger GET /api/scores
                     Returns scored vehicle list for a given auction date.
                     Uses Cosmos cache; returns 202 + status if still scoring.

  rescore          — HttpTrigger POST /api/rescore
                     Force re-score a run list by date (bypasses cache).
                     Useful after Marketcheck data refreshes mid-week.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Optional

import azure.functions as func

from app.core.config import get_settings
from app.core.normalizer import parse_runlist_csv
from app.core.scoring import score_batch
from app.services.blob import AzureBlobService
from app.services.cosmos import CosmosScoreService
from app.services.marketcheck import MarketCheckClient

settings = get_settings()
app = func.FunctionApp(http_auth_level=func.AuthLevel.FUNCTION)
logger = logging.getLogger(__name__)


# ──────────────────────────────────────────────────────────────────────────────
#  1. BLOB TRIGGER — ingest and score a new run list CSV
# ──────────────────────────────────────────────────────────────────────────────

@app.blob_trigger(
    arg_name="myblob",
    path=f"{settings.blob_container_runlists}/{{name}}",
    connection="AzureWebJobsStorage",
)
async def ingest_runlist(myblob: func.InputStream) -> None:
    """
    Fires when a CSV is uploaded to the manheim-runlists container.
    Blob naming convention: YYYYMMDD_manheim_nashville.csv
    The date is extracted from the blob name to tag all scores.
    """
    blob_name: str = myblob.name.split("/")[-1]
    logger.info("Run list blob received: %s (%d bytes)", blob_name, myblob.length)

    # Extract auction date from blob name (e.g. 20260409_manheim_nashville.csv)
    auction_date = _extract_date_from_blob_name(blob_name)
    logger.info("Auction date: %s", auction_date)

    content = myblob.read()

    await _score_and_cache(
        csv_content=content,
        auction_date=auction_date,
        force_rescore=False,
    )


# ──────────────────────────────────────────────────────────────────────────────
#  2. HTTP GET /api/scores — return scored results for a given auction date
# ──────────────────────────────────────────────────────────────────────────────

@app.route(route="scores", methods=["GET"])
async def get_scores(req: func.HttpRequest) -> func.HttpResponse:
    """
    GET /api/scores?date=2026-04-09&segment=truck&min_score=65&limit=50

    Query params:
      date       — auction date YYYY-MM-DD (default: next Wednesday)
      segment    — filter by segment: truck, suv, sedan, luxury, ev
      min_score  — minimum heat score (default 0)
      label      — filter by label: Hot, Warm, Neutral, Cool, Cold
      limit      — max results (default 100)
      sort_by    — heat_score (default) | premium | mileage
    """
    auction_date = req.params.get("date") or _next_wednesday()
    segment = req.params.get("segment", "").lower()
    min_score = int(req.params.get("min_score", 0))
    label_filter = req.params.get("label", "").strip()
    limit = min(int(req.params.get("limit", 100)), 500)
    sort_by = req.params.get("sort_by", "heat_score")

    async with CosmosScoreService() as cosmos:
        # Check if still scoring
        is_fresh = await cosmos.is_fresh(auction_date)
        scores = await cosmos.get_scores(auction_date)

    if not scores:
        return func.HttpResponse(
            json.dumps({"status": "no_data", "auction_date": auction_date,
                        "message": "No scored run list found. Upload a CSV to trigger scoring."}),
            status_code=404,
            mimetype="application/json",
        )

    # Apply filters
    filtered = scores
    if segment:
        filtered = [s for s in filtered if s.segment == segment]
    if min_score:
        filtered = [s for s in filtered if s.heat_score >= min_score]
    if label_filter:
        filtered = [s for s in filtered if s.heat_label.value.lower() == label_filter.lower()]

    # Sort
    if sort_by == "premium":
        filtered.sort(key=lambda s: s.estimated_premium_pct or 0, reverse=True)
    elif sort_by == "mileage":
        filtered.sort(key=lambda s: s.mileage)
    else:
        filtered.sort(key=lambda s: s.heat_score, reverse=True)

    filtered = filtered[:limit]

    summary = _build_summary(scores)
    payload = {
        "auction_date": auction_date,
        "scored_at": scores[0].scored_at.isoformat() if scores else None,
        "cache_fresh": is_fresh,
        "total_consignments": len(scores),
        "filtered_count": len(filtered),
        "summary": summary,
        "vehicles": [_serialize_score(s) for s in filtered],
    }

    return func.HttpResponse(
        json.dumps(payload, default=str),
        status_code=200,
        mimetype="application/json",
        headers={"Cache-Control": "max-age=300"},
    )


# ──────────────────────────────────────────────────────────────────────────────
#  3. HTTP POST /api/rescore — force re-score bypassing cache
# ──────────────────────────────────────────────────────────────────────────────

@app.route(route="rescore", methods=["POST"])
async def rescore(req: func.HttpRequest) -> func.HttpResponse:
    """
    POST /api/rescore
    Body: { "date": "2026-04-09", "blob_name": "20260409_manheim_nashville.csv" }

    Force re-fetches Marketcheck data and rescores from the stored CSV blob.
    Use when Marketcheck data has updated mid-week or scoring logic changes.
    """
    try:
        body = req.get_json()
    except ValueError:
        return func.HttpResponse("Invalid JSON body", status_code=400)

    auction_date = body.get("date") or _next_wednesday()
    blob_name = body.get("blob_name")

    if not blob_name:
        blob_name = f"{auction_date.replace('-', '')}_manheim_nashville.csv"

    async with AzureBlobService() as blob_svc:
        try:
            content = await blob_svc.download_csv(
                container=settings.blob_container_runlists,
                blob_name=blob_name,
            )
        except Exception as exc:
            return func.HttpResponse(
                json.dumps({"error": f"Blob not found: {blob_name}", "detail": str(exc)}),
                status_code=404,
                mimetype="application/json",
            )

    count = await _score_and_cache(
        csv_content=content,
        auction_date=auction_date,
        force_rescore=True,
    )

    return func.HttpResponse(
        json.dumps({"status": "rescored", "auction_date": auction_date, "vehicles_scored": count}),
        status_code=200,
        mimetype="application/json",
    )


# ──────────────────────────────────────────────────────────────────────────────
#  Shared pipeline
# ──────────────────────────────────────────────────────────────────────────────

async def _score_and_cache(
    csv_content: bytes,
    auction_date: str,
    force_rescore: bool,
) -> int:
    """
    Core pipeline: parse CSV → fetch Marketcheck → score → cache.
    Returns number of vehicles successfully scored.
    """
    async with CosmosScoreService() as cosmos:
        if not force_rescore and await cosmos.is_fresh(auction_date):
            logger.info("Cache hit for %s — skipping rescore", auction_date)
            return 0

    # Parse run list
    auction_dt = datetime.strptime(auction_date, "%Y-%m-%d")
    vehicles, parse_errors = parse_runlist_csv(csv_content, auction_dt)

    if parse_errors:
        logger.warning("%d rows failed to parse: %s", len(parse_errors), parse_errors[:3])

    if not vehicles:
        logger.error("No valid vehicles parsed from run list")
        return 0

    # Fetch Marketcheck signals for all unique make/models
    make_models = [(v.make, v.model, v.year) for v in vehicles]

    async with AzureBlobService() as blob_svc:
        async with MarketCheckClient(blob_service=blob_svc) as mc:
            signals_map = await mc.get_batch_signals(make_models)

    # Score
    scores = score_batch(vehicles, signals_map)

    # Cache
    async with CosmosScoreService() as cosmos:
        await cosmos.upsert_scores(scores, auction_date)

    logger.info(
        "Pipeline complete for %s: %d scored, %d parse errors",
        auction_date, len(scores), len(parse_errors),
    )
    return len(scores)


# ──────────────────────────────────────────────────────────────────────────────
#  Helpers
# ──────────────────────────────────────────────────────────────────────────────

def _extract_date_from_blob_name(blob_name: str) -> str:
    """
    Try to parse YYYYMMDD from blob name prefix.
    Falls back to next Wednesday if not found.
    E.g. '20260409_manheim_nashville.csv' → '2026-04-09'
    """
    import re
    match = re.search(r"(\d{8})", blob_name)
    if match:
        raw = match.group(1)
        try:
            return datetime.strptime(raw, "%Y%m%d").strftime("%Y-%m-%d")
        except ValueError:
            pass
    return _next_wednesday()


def _next_wednesday() -> str:
    """Return the date of the next Wednesday (Manheim Nashville's weekly auction day)."""
    from datetime import timedelta
    today = datetime.utcnow().date()
    days_ahead = (2 - today.weekday()) % 7  # 2 = Wednesday
    if days_ahead == 0:
        days_ahead = 7
    return (today + timedelta(days=days_ahead)).strftime("%Y-%m-%d")


def _build_summary(scores) -> dict:
    from app.models.vehicle import HeatLabel
    hot = [s for s in scores if s.heat_label == HeatLabel.HOT]
    warm = [s for s in scores if s.heat_label == HeatLabel.WARM]
    cold = [s for s in scores if s.heat_label in (HeatLabel.COLD, HeatLabel.COOL)]

    avg_hot_premium = (
        round(sum(s.estimated_premium_pct or 0 for s in hot) / len(hot), 1)
        if hot else None
    )

    return {
        "hot_count": len(hot),
        "warm_count": len(warm),
        "cold_count": len(cold),
        "avg_hot_premium_pct": avg_hot_premium,
        "segments": {
            seg: sum(1 for s in scores if s.segment == seg)
            for seg in ("truck", "suv", "sedan", "luxury", "ev")
        },
    }


def _serialize_score(score) -> dict:
    """Flatten VehicleScore to a clean API response dict."""
    return {
        "vin": score.vin,
        "run_number": score.run_number,
        "vehicle": f"{score.year} {score.make} {score.model}" + (f" {score.trim}" if score.trim else ""),
        "mileage": score.mileage,
        "color": score.color,
        "condition_grade": score.condition_grade,
        "segment": score.segment,
        "mmr": score.mmr,
        "heat_score": score.heat_score,
        "heat_label": score.heat_label.value,
        "estimated_premium_pct": score.estimated_premium_pct,
        "estimated_auction_price": score.estimated_auction_price,
        "bid_guidance": score.bid_guidance,
        "signals": {
            "regional_supply": {"score": score.signals.regional_supply, "note": score.signals.regional_supply_note},
            "lot_age": {"score": score.signals.lot_age, "note": score.signals.lot_age_note},
            "price_trend": {"score": score.signals.price_trend, "note": score.signals.price_trend_note},
            "turn_rate": {"score": score.signals.turn_rate, "note": score.signals.turn_rate_note},
            "search_velocity": {"score": score.signals.search_velocity, "note": score.signals.search_velocity_note},
        },
        "market": {
            "regional_days_supply": score.market.regional_days_supply if score.market else None,
            "avg_dom": score.market.avg_dom if score.market else None,
            "listing_count": score.market.listing_count if score.market else None,
            "price_trend_30d_pct": score.market.price_trend_30d_pct if score.market else None,
        } if score.market else None,
    }
