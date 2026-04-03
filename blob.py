"""
Azure Blob Storage service.

Two containers:
  manheim-runlists       — incoming CSV uploads (triggers scoring pipeline)
  marketcheck-responses  — archived raw API responses for audit/replay
"""

from __future__ import annotations

import json
import logging
from typing import AsyncIterator

from azure.storage.blob.aio import BlobServiceClient, ContainerClient

from app.core.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()


class AzureBlobService:
    def __init__(self):
        self._client: BlobServiceClient | None = None

    async def __aenter__(self):
        self._client = BlobServiceClient.from_connection_string(
            settings.azure_storage_connection_string
        )
        return self

    async def __aexit__(self, *args):
        if self._client:
            await self._client.close()

    async def download_csv(self, container: str, blob_name: str) -> bytes:
        """Download a run list CSV blob as bytes."""
        async with self._client.get_blob_client(
            container=container, blob=blob_name
        ) as blob:
            stream = await blob.download_blob()
            return await stream.readall()

    async def upload_json(self, container: str, blob_name: str, data: dict) -> None:
        """Archive a JSON payload (raw API response) to Blob Storage."""
        content = json.dumps(data, default=str).encode("utf-8")
        async with self._client.get_blob_client(
            container=container, blob=blob_name
        ) as blob:
            await blob.upload_blob(content, overwrite=True, content_type="application/json")

    async def list_runlist_blobs(self, date_prefix: str) -> list[str]:
        """
        List all run list blobs for a given date prefix (e.g. '20260409').
        Useful for reprocessing a week's uploads.
        """
        container: ContainerClient = self._client.get_container_client(
            settings.blob_container_runlists
        )
        names = []
        async for blob in container.list_blobs(name_starts_with=date_prefix):
            names.append(blob.name)
        return names
