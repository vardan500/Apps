from __future__ import annotations

import logging
from typing import List, Optional, Tuple

from azure.ai.textanalytics.aio import TextAnalyticsClient
from azure.core.credentials import AzureKeyCredential
from azure.identity.aio import DefaultAzureCredential

from config import Settings
from .pii_redactor import PiiRedactor

log = logging.getLogger(__name__)


class PiiScrubber:
    """Two-layer PII redaction, applied before a prompt leaves the trust boundary.

    1. Local regex (:class:`PiiRedactor`) — runs FIRST on the raw text. Masks
       structured PII (SSN/account/card/email/phone) deterministically and with
       precise labels, before Language can mis-categorize it (e.g. a card number
       as a phone number).
    2. Azure AI Language PII detection (ML/NER) — runs over the regex-masked
       text to catch the free-text PII the regex can't (names, addresses, etc.).

    Fail-closed: the regex layer always runs, so even if Language is unconfigured
    or errors we never forward un-redacted structured PII.
    """

    def __init__(self, settings: Settings, credential: Optional[DefaultAzureCredential]):
        self._regex = PiiRedactor()
        self._endpoint = settings.language_endpoint
        self._api_key = settings.language_api_key
        self._enabled = bool(self._endpoint)

        if not self._enabled:
            log.warning(
                "Azure AI Language endpoint not configured — PII redaction is regex-only."
            )
            self._client = None
        elif self._api_key:
            self._client = TextAnalyticsClient(self._endpoint, AzureKeyCredential(self._api_key))
        else:
            assert credential is not None, "credential required when Language api key missing"
            self._client = TextAnalyticsClient(self._endpoint, credential)

        # Categories Language detects but we don't treat as member PII.
        self._skip = {c.lower() for c in settings.language_pii_skip_categories}

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.close()

    async def redact(self, text: str) -> Tuple[str, List[str]]:
        hits: List[str] = []

        # Layer 1: regex on the RAW text — deterministic, precise structured
        # labels (SSN/ACCOUNT/CARD/...), masked before Language sees them.
        working, regex_hits = self._regex.redact(text)
        hits.extend(regex_hits)

        # Layer 2: Azure AI Language NER over the regex-masked text — catches
        # free-text PII (names, addresses) the regex can't.
        if self._enabled and working and not working.isspace():
            try:
                working, language_hits = await self._language_redact(working)
                hits.extend(language_hits)
            except Exception as ex:  # noqa: BLE001
                log.warning("Language PII call failed; using regex-only result: %s", ex)

        return working, hits

    async def _language_redact(self, text: str) -> Tuple[str, List[str]]:
        result = await self._client.recognize_pii_entities([text], language="en")
        doc = result[0]
        if doc.is_error:
            raise RuntimeError(f"Language PII error: {doc.error}")
        # Mask each detected entity ourselves (rather than using doc.redacted_text)
        # so we can skip non-PII categories like Organization/product names. Apply
        # right-to-left so earlier offsets stay valid as we splice.
        redacted = text
        hits: List[str] = []
        for e in sorted(doc.entities, key=lambda x: x.offset, reverse=True):
            category = str(e.category)
            if category.lower() in self._skip:
                continue
            hits.append(f"LANG_{category}")
            redacted = (
                redacted[: e.offset]
                + f"[REDACTED_{category.upper()}]"
                + redacted[e.offset + e.length:]
            )
        hits.reverse()  # restore document order
        return redacted, hits
