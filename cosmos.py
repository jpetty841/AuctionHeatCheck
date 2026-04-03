"""
Cosmos DB service — caches scored results keyed by VIN + auction date.

Uses the NoSQL API (Core SQL). Container partition key: /auction_date.

TTL is set per-document so stale scores expire automatically.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Optional

from azure.cosmos.aio import CosmosClient
from azure.cosmos.exceptions import CosmosResourceNotFoundError

from app.core.config import get_settings
from app.models.vehicle import VehicleScore

logger = logging.getLogger(__name__)
settings = get_settings()


class CosmosScoreService:
    def __init__(self):
        self._client: Optional[CosmosClient] = None
        self._container = None

    async def __aenter__(self):
        self._client = CosmosClient(
            url=settings.cosmos_endpoint,
            credential=settings.cosmos_key,
        )
        db = self._client.get_database_client(settings.cosmos_database)
        self._container = db.get_container_client(settings.cosmos_container_scores)
        return self

    async def __aexit__(self, *args):
        if self._client:
            await self._client.close()

    # ------------------------------------------------------------------ #

    async def get_scores(self, auction_date: str) -> list[VehicleScore]:
        """
        Retrieve all cached scores for a given auction_date (YYYY-MM-DD).
        Returns empty list if not cached.
        """
        query = (
            "SELECT * FROM c WHERE c.auction_date = @date "
            "ORDER BY c.heat_score DESC"
        )
        params = [{"name": "@date", "value": auction_date}]
        items = []
        async for item in self._container.query_items(
            query=query, parameters=params
        ):
            try:
                items.append(VehicleScore(**item["score_data"]))
            except Exception as exc:
                logger.warning("Failed to deserialize score doc %s: %s", item.get("id"), exc)
        return items

    async def upsert_scores(
        self,
        scores: list[VehicleScore],
        auction_date: str,
    ) -> None:
        """
        Write scored results to Cosmos. One document per vehicle.
        TTL is set to expire after score_cache_ttl_hours.
        """
        ttl_seconds = settings.score_cache_ttl_hours * 3600
        for score in scores:
            doc = {
                "id": f"{score.vin}_{auction_date}",
                "vin": score.vin,
                "auction_date": auction_date,
                "heat_score": score.heat_score,
                "heat_label": score.heat_label.value,
                "score_data": score.model_dump(mode="json"),
                "scored_at": score.scored_at.isoformat(),
                "ttl": ttl_seconds,
            }
            try:
                await self._container.upsert_item(doc)
            except Exception as exc:
                logger.error("Failed to upsert score for VIN %s: %s", score.vin, exc)

    async def get_score(self, vin: str, auction_date: str) -> Optional[VehicleScore]:
        """Retrieve a single vehicle's cached score."""
        try:
            doc = await self._container.read_item(
                item=f"{vin}_{auction_date}",
                partition_key=auction_date,
            )
            return VehicleScore(**doc["score_data"])
        except CosmosResourceNotFoundError:
            return None
        except Exception as exc:
            logger.error("Failed to read score for VIN %s: %s", vin, exc)
            return None

    async def is_fresh(self, auction_date: str) -> bool:
        """Check if cached scores for this date exist and are within TTL."""
        query = "SELECT TOP 1 c.scored_at FROM c WHERE c.auction_date = @date"
        params = [{"name": "@date", "value": auction_date}]
        async for item in self._container.query_items(query=query, parameters=params):
            scored_at = datetime.fromisoformat(item["scored_at"])
            age = datetime.utcnow() - scored_at
            return age < timedelta(hours=settings.score_cache_ttl_hours)
        return False
