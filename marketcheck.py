"""
Marketcheck API client.

Wraps three endpoints used by the scoring engine:
  - /v2/search/car/active   — active listings (supply count, DOM)
  - /v2/stats/car/active    — aggregate stats per make/model/region
  - /v2/history/car         — sold history (price trend)

All requests are retried with exponential backoff. Raw responses are
optionally persisted to Azure Blob Storage for auditing / replay.

Rate limits (Marketcheck standard tier):
  - 10 req/sec, 10k req/day
  We batch by make/model to minimize calls: one stats call covers all
  vehicles of the same make/model, so N consignments of the same unit
  require only 1 API call, not N.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from typing import Any, Optional

import httpx
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
    before_sleep_log,
)

from app.core.config import get_settings
from app.models.vehicle import MarketSignals

logger = logging.getLogger(__name__)
settings = get_settings()

# Retry on transient HTTP errors only
RETRYABLE_STATUS = {429, 500, 502, 503, 504}


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in RETRYABLE_STATUS
    return isinstance(exc, (httpx.TimeoutException, httpx.NetworkError))


class MarketCheckClient:
    """Async HTTP client for Marketcheck API."""

    def __init__(self, blob_service=None):
        """
        Args:
            blob_service: optional AzureBlobService for response archiving.
                          If None, raw responses are not persisted.
        """
        self._blob = blob_service
        self._client: Optional[httpx.AsyncClient] = None

    async def __aenter__(self):
        self._client = httpx.AsyncClient(
            base_url=settings.marketcheck_base_url,
            params={"api_key": settings.marketcheck_api_key},
            timeout=settings.marketcheck_timeout_seconds,
            headers={"Accept": "application/json"},
        )
        return self

    async def __aexit__(self, *args):
        if self._client:
            await self._client.aclose()

    # ------------------------------------------------------------------ #
    #  Public methods
    # ------------------------------------------------------------------ #

    async def get_market_signals(
        self,
        make: str,
        model: str,
        year: Optional[int] = None,
    ) -> MarketSignals:
        """
        Fetch all signals for a make/model in the Nashville DMA.
        Calls stats + history in parallel, merges results.
        """
        stats_task = asyncio.create_task(self._fetch_active_stats(make, model, year))
        history_task = asyncio.create_task(self._fetch_price_trend(make, model, year))

        stats, trend = await asyncio.gather(stats_task, history_task, return_exceptions=True)

        signals = MarketSignals(make=make, model=model)

        if isinstance(stats, dict):
            signals.regional_days_supply = stats.get("days_supply")
            signals.avg_dom = stats.get("avg_dom")
            signals.listing_count = stats.get("count")
            signals.search_velocity_percentile = stats.get("search_velocity_pct")
        else:
            logger.warning("Stats fetch failed for %s %s: %s", make, model, stats)

        if isinstance(trend, float):
            signals.price_trend_30d_pct = trend
        else:
            logger.warning("History fetch failed for %s %s: %s", make, model, trend)

        return signals

    async def get_batch_signals(
        self,
        make_models: list[tuple[str, str, Optional[int]]],
    ) -> dict[tuple[str, str], MarketSignals]:
        """
        Fetch signals for multiple (make, model, year?) pairs concurrently.
        Deduplicates by (make, model) so same model across different years
        shares one API call.

        Returns dict keyed by (make, model).
        """
        unique = list({(m, mo): (m, mo, yr) for m, mo, yr in make_models}.values())
        logger.info("Fetching Marketcheck signals for %d unique make/models", len(unique))

        tasks = [
            asyncio.create_task(self.get_market_signals(m, mo, yr))
            for m, mo, yr in unique
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        out: dict[tuple[str, str], MarketSignals] = {}
        for (m, mo, _yr), result in zip(unique, results):
            if isinstance(result, MarketSignals):
                out[(m, mo)] = result
            else:
                logger.error("Signal fetch failed (%s %s): %s", m, mo, result)
                out[(m, mo)] = MarketSignals(make=m, model=mo)  # empty fallback

        return out

    # ------------------------------------------------------------------ #
    #  Private — individual endpoint calls
    # ------------------------------------------------------------------ #

    @retry(
        retry=retry_if_exception_type(Exception),
        stop=stop_after_attempt(settings.marketcheck_max_retries),
        wait=wait_exponential(multiplier=1, min=2, max=30),
        before_sleep=before_sleep_log(logger, logging.WARNING),
        reraise=True,
    )
    async def _fetch_active_stats(
        self,
        make: str,
        model: str,
        year: Optional[int],
    ) -> dict[str, Any]:
        """
        GET /v2/stats/car/active
        Returns aggregated stats: listing count, avg DOM, days supply,
        and a derived search_velocity_pct.
        """
        params: dict[str, Any] = {
            "make": make,
            "model": model,
            "zip": settings.nashville_zip,
            "radius": settings.nashville_radius_miles,
            "stats": "price,miles,dom",
        }
        if year:
            params["year"] = year

        resp = await self._client.get("/stats/car/active", params=params)
        self._raise_for_status(resp)
        data = resp.json()

        await self._archive_response("stats", make, model, data)

        # Parse Marketcheck stats response
        # Schema: { listings_count, price: {mean, median}, dom: {mean}, ... }
        count = data.get("listings_count", 0)
        dom_mean = (data.get("dom") or {}).get("mean")
        price_mean = (data.get("price") or {}).get("mean")

        # Days supply = (count / national_daily_sales_rate)
        # Marketcheck doesn't return this directly; we approximate from DOM.
        # A healthy market turns inventory every 45 days. DOM < 20 = flying off lots.
        days_supply = dom_mean  # proxy: avg DOM ≈ days supply in the local market

        # Search velocity: infer from listing count vs. expected for the DMA.
        # Nashville DMA ~100mi radius has ~1.2M households; a typical model
        # in normal supply has 80–150 active listings. We map count to a percentile.
        search_velocity_pct = self._listing_count_to_velocity(count)

        return {
            "count": count,
            "avg_dom": dom_mean,
            "days_supply": days_supply,
            "avg_price": price_mean,
            "search_velocity_pct": search_velocity_pct,
        }

    @retry(
        retry=retry_if_exception_type(Exception),
        stop=stop_after_attempt(settings.marketcheck_max_retries),
        wait=wait_exponential(multiplier=1, min=2, max=30),
        before_sleep=before_sleep_log(logger, logging.WARNING),
        reraise=True,
    )
    async def _fetch_price_trend(
        self,
        make: str,
        model: str,
        year: Optional[int],
    ) -> float:
        """
        GET /v2/history/car
        Compares median sold price over last 30 days vs. prior 30 days.
        Returns % change (positive = prices rising).
        """
        params: dict[str, Any] = {
            "make": make,
            "model": model,
            "zip": settings.nashville_zip,
            "radius": settings.nashville_radius_miles,
            "rows": 200,
            "sort_by": "sold_at",
            "sort_order": "desc",
        }
        if year:
            params["year"] = year

        resp = await self._client.get("/history/car", params=params)
        self._raise_for_status(resp)
        data = resp.json()

        await self._archive_response("history", make, model, data)

        listings = data.get("listings", [])
        trend = self._compute_price_trend(listings)
        return trend

    # ------------------------------------------------------------------ #
    #  Helpers
    # ------------------------------------------------------------------ #

    @staticmethod
    def _raise_for_status(resp: httpx.Response) -> None:
        if resp.status_code in RETRYABLE_STATUS:
            resp.raise_for_status()
        if resp.status_code >= 400:
            logger.error(
                "Marketcheck non-retryable error %s: %s",
                resp.status_code,
                resp.text[:500],
            )
            resp.raise_for_status()

    @staticmethod
    def _listing_count_to_velocity(count: Optional[int]) -> Optional[float]:
        """
        Map listing count to a search velocity percentile (0–100).
        Low count in a 100mi radius = scarce = high velocity.
        Thresholds calibrated for Nashville DMA.
        """
        if count is None:
            return None
        if count <= 10:
            return 95.0
        if count <= 25:
            return 85.0
        if count <= 50:
            return 70.0
        if count <= 100:
            return 55.0
        if count <= 175:
            return 40.0
        return 20.0

    @staticmethod
    def _compute_price_trend(listings: list[dict]) -> float:
        """
        Split sold listings into last-30-days and prior-30-days buckets,
        compute median price each, return % change.
        Returns 0.0 if insufficient data.
        """
        from datetime import timedelta
        import statistics

        now = datetime.utcnow()
        cutoff_recent = now - timedelta(days=30)
        cutoff_prior = now - timedelta(days=60)

        recent_prices: list[float] = []
        prior_prices: list[float] = []

        for listing in listings:
            sold_at_ts = listing.get("sold_at")
            price = listing.get("price") or listing.get("selling_price")
            if not sold_at_ts or not price:
                continue
            try:
                price = float(price)
                sold_at = datetime.utcfromtimestamp(int(sold_at_ts))
            except (ValueError, TypeError):
                continue

            if sold_at >= cutoff_recent:
                recent_prices.append(price)
            elif sold_at >= cutoff_prior:
                prior_prices.append(price)

        if len(recent_prices) < 3 or len(prior_prices) < 3:
            return 0.0  # not enough data

        recent_med = statistics.median(recent_prices)
        prior_med = statistics.median(prior_prices)

        if prior_med == 0:
            return 0.0

        return round(((recent_med - prior_med) / prior_med) * 100, 2)

    async def _archive_response(
        self, endpoint: str, make: str, model: str, data: dict
    ) -> None:
        """Persist raw API response to Blob Storage for auditing."""
        if not self._blob:
            return
        try:
            blob_name = (
                f"{datetime.utcnow().strftime('%Y%m%d')}/"
                f"{endpoint}/{make}_{model}_{datetime.utcnow().strftime('%H%M%S%f')}.json"
            ).replace(" ", "_")
            await self._blob.upload_json(
                container=settings.blob_container_raw_responses,
                blob_name=blob_name,
                data=data,
            )
        except Exception as exc:
            logger.warning("Failed to archive response: %s", exc)
