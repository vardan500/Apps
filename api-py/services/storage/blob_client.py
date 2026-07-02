"""Async Azure Blob Storage client for session-scoped attachments.

Two configurations are supported:

* **Prod**: ``ATTACHMENT_BLOB_ACCOUNT_URL`` + ``DefaultAzureCredential``
  (managed identity). The container is expected to be CMK-encrypted and
  reachable only via private endpoint.
* **Local dev**: ``ATTACHMENT_BLOB_CONNECTION_STRING`` (Azurite). Used only
  when no account URL is configured.

A null/in-memory fallback (``InMemoryAttachmentBlobClient``) is provided so
unit tests and offline dev runs work without any Azure dependency.
"""
from __future__ import annotations

import logging
from typing import Optional, Protocol

from azure.identity.aio import DefaultAzureCredential

from config import Settings


log = logging.getLogger("tcai.attachments.blob")


class AttachmentBlobClient(Protocol):
    container: str

    async def upload(self, key: str, data: bytes, *, content_type: str) -> None: ...

    async def download(self, key: str) -> bytes: ...

    async def delete(self, key: str) -> None: ...

    async def aclose(self) -> None: ...


class AzureAttachmentBlobClient:
    """Thin wrapper over ``BlobServiceClient`` that exposes only what the
    attachment store needs. Keeps Azure SDK types out of the store layer."""

    def __init__(
        self,
        *,
        container: str,
        account_url: Optional[str] = None,
        connection_string: Optional[str] = None,
        credential: Optional[DefaultAzureCredential] = None,
    ) -> None:
        # Imported lazily so tests / dev that skip Blob entirely don't pay
        # the SDK import cost.
        from azure.storage.blob.aio import BlobServiceClient

        if connection_string:
            self._service = BlobServiceClient.from_connection_string(connection_string)
        elif account_url:
            if credential is None:
                raise RuntimeError(
                    "AzureAttachmentBlobClient: credential is required when "
                    "ATTACHMENT_BLOB_ACCOUNT_URL is configured without a "
                    "connection string."
                )
            self._service = BlobServiceClient(
                account_url=account_url, credential=credential
            )
        else:
            raise RuntimeError(
                "AzureAttachmentBlobClient: either account_url or "
                "connection_string must be provided."
            )
        self.container = container
        self._ensured = False

    async def _ensure_container(self) -> None:
        if self._ensured:
            return
        try:
            container_client = self._service.get_container_client(self.container)
            try:
                await container_client.create_container()
            except Exception as ex:  # noqa: BLE001
                # Already exists is the expected case; anything else we
                # surface to logs but continue — the upload will fail loudly
                # if the container truly isn't reachable.
                msg = str(ex).lower()
                if "exist" not in msg and "container" not in msg:
                    log.warning("Could not ensure attachment container: %s", ex)
        finally:
            self._ensured = True

    async def upload(self, key: str, data: bytes, *, content_type: str) -> None:
        await self._ensure_container()
        from azure.storage.blob import ContentSettings

        blob = self._service.get_blob_client(container=self.container, blob=key)
        await blob.upload_blob(
            data,
            overwrite=True,
            content_settings=ContentSettings(content_type=content_type),
        )

    async def download(self, key: str) -> bytes:
        blob = self._service.get_blob_client(container=self.container, blob=key)
        stream = await blob.download_blob()
        return await stream.readall()

    async def delete(self, key: str) -> None:
        blob = self._service.get_blob_client(container=self.container, blob=key)
        try:
            await blob.delete_blob()
        except Exception as ex:  # noqa: BLE001
            log.warning("Blob delete failed for %s: %s", key, ex)

    async def aclose(self) -> None:
        try:
            await self._service.close()
        except Exception:  # noqa: BLE001
            pass


class InMemoryAttachmentBlobClient:
    """Process-local fallback. Used when no Blob backend is configured —
    keeps the API runnable in pure-local mode and powers unit tests.
    Content is lost on restart, which is fine for dev."""

    def __init__(self, *, container: str = "memory") -> None:
        self.container = container
        self._store: dict[str, bytes] = {}

    async def upload(self, key: str, data: bytes, *, content_type: str) -> None:
        self._store[key] = bytes(data)

    async def download(self, key: str) -> bytes:
        try:
            return self._store[key]
        except KeyError as ex:
            raise FileNotFoundError(key) from ex

    async def delete(self, key: str) -> None:
        self._store.pop(key, None)

    async def aclose(self) -> None:
        self._store.clear()


def build_attachment_blob_client(
    settings: Settings, credential: Optional[DefaultAzureCredential]
) -> AttachmentBlobClient:
    """Pick the right blob backend based on settings.

    Priority: account URL (prod / MSI) > connection string (Azurite) >
    in-memory fallback (so the API still boots in environments where Blob
    isn't configured yet).
    """
    if settings.attachment_blob_account_url:
        return AzureAttachmentBlobClient(
            container=settings.attachment_blob_container,
            account_url=settings.attachment_blob_account_url,
            credential=credential,
        )
    if settings.attachment_blob_connection_string:
        return AzureAttachmentBlobClient(
            container=settings.attachment_blob_container,
            connection_string=settings.attachment_blob_connection_string,
        )
    log.warning(
        "No attachment blob backend configured; using in-memory fallback. "
        "Set ATTACHMENT_BLOB_ACCOUNT_URL (prod) or "
        "ATTACHMENT_BLOB_CONNECTION_STRING (Azurite) to persist attachments."
    )
    return InMemoryAttachmentBlobClient(container=settings.attachment_blob_container)
