from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Dict, Optional

import httpx
from azure.ai.contentsafety.aio import ContentSafetyClient
from azure.ai.contentsafety.models import AnalyzeTextOptions
from azure.core.credentials import AzureKeyCredential
from azure.identity.aio import DefaultAzureCredential

from config import Settings

log = logging.getLogger(__name__)


@dataclass
class GuardVerdict:
    blocked: bool
    reason: Optional[str]
    severities: Dict[str, int] = field(default_factory=dict)
    jailbreak_detected: bool = False
    # Indices (into the `documents` list passed to inspect_prompt) that Prompt
    # Shields flagged as containing indirect-injection attempts.
    document_attack_indices: list[int] = field(default_factory=list)


class ContentSafetyGuard:
    def __init__(self, settings: Settings, credential: Optional[DefaultAzureCredential]):
        self._endpoint = settings.content_safety_endpoint
        self._api_key = settings.content_safety_api_key
        self._threshold = settings.content_safety_block_severity_threshold
        self._credential = credential if not self._api_key else None
        self._enabled = bool(self._endpoint)

        if not self._enabled:
            # No endpoint configured (e.g. local dev). Skip guardrail calls rather
            # than crash the request. Production MUST set CONTENT_SAFETY_ENDPOINT —
            # the NCUA posture requires two-sided enforcement.
            log.warning(
                "Content Safety endpoint not configured — prompt/response guardrails DISABLED."
            )
            self._client = None
        elif self._api_key:
            self._client = ContentSafetyClient(self._endpoint, AzureKeyCredential(self._api_key))
        else:
            self._client = ContentSafetyClient(self._endpoint, credential)

        self._http = httpx.AsyncClient(timeout=15.0)

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.close()
        await self._http.aclose()

    async def inspect_prompt(
        self,
        text: str,
        documents: Optional[list[str]] = None,
    ) -> GuardVerdict:
        if not self._enabled:
            return GuardVerdict(blocked=False, reason=None)
        sev = await self._analyze(text)
        jailbreak, doc_attacks = await self._detect_prompt_shield(text, documents or [])

        blocking = next(((k, v) for k, v in sev.items() if v >= self._threshold), None)
        reason: Optional[str] = None
        if jailbreak:
            reason = "Prompt Shields flagged jailbreak attempt"
        elif doc_attacks:
            reason = f"Prompt Shields flagged indirect injection in attachment #{doc_attacks[0] + 1}"
        elif blocking is not None:
            reason = f"Category {blocking[0]} severity {blocking[1]}"

        return GuardVerdict(
            blocked=reason is not None,
            reason=reason,
            severities=sev,
            jailbreak_detected=jailbreak,
            document_attack_indices=doc_attacks,
        )

    async def inspect_document(self, text: str) -> GuardVerdict:
        """Severity-only scan for attachment text. Prompt Shields' indirect-
        injection check runs separately as part of :meth:`inspect_prompt` so
        the attachment can be analyzed in the context of the user's prompt."""
        if not self._enabled:
            return GuardVerdict(blocked=False, reason=None)
        sev = await self._analyze(text)
        blocking = next(((k, v) for k, v in sev.items() if v >= self._threshold), None)
        reason = (
            f"Attachment category {blocking[0]} severity {blocking[1]}"
            if blocking is not None
            else None
        )
        return GuardVerdict(
            blocked=reason is not None,
            reason=reason,
            severities=sev,
            jailbreak_detected=False,
        )

    async def inspect_response(self, text: str) -> GuardVerdict:
        if not self._enabled:
            return GuardVerdict(blocked=False, reason=None)
        sev = await self._analyze(text)
        blocking = next(((k, v) for k, v in sev.items() if v >= self._threshold), None)
        reason = (
            f"Response category {blocking[0]} severity {blocking[1]}"
            if blocking is not None
            else None
        )
        return GuardVerdict(
            blocked=reason is not None,
            reason=reason,
            severities=sev,
            jailbreak_detected=False,
        )

    async def _analyze(self, text: str) -> Dict[str, int]:
        result: Dict[str, int] = {"Hate": 0, "SelfHarm": 0, "Sexual": 0, "Violence": 0}
        if not text or text.isspace():
            return result

        try:
            response = await self._client.analyze_text(AnalyzeTextOptions(text=text))
            for c in response.categories_analysis:
                # SDK exposes category as enum-like; str() yields "Hate"/"SelfHarm"/etc.
                key = str(c.category)
                result[key] = c.severity or 0
        except Exception as ex:  # noqa: BLE001
            log.warning("Content Safety AnalyzeText failed; failing closed: %s", ex)
            # Fail closed: synthesize a high severity so the caller blocks
            # rather than silently passing through.
            result["Hate"] = 6
        return result

    # Prompt Shields lives outside the GA SDK surface — call REST directly.
    async def _detect_prompt_shield(
        self,
        user_prompt: str,
        documents: list[str],
    ) -> tuple[bool, list[int]]:
        """Returns (prompt_jailbreak_detected, indices_of_attacking_documents).
        Documents are scanned for indirect prompt-injection (e.g. instructions
        smuggled inside an uploaded file)."""
        url = f"{self._endpoint.rstrip('/')}/contentsafety/text:shieldPrompt?api-version=2024-09-01"
        headers = {"Content-Type": "application/json"}

        if self._api_key:
            headers["Ocp-Apim-Subscription-Key"] = self._api_key
        elif self._credential is not None:
            token = await self._credential.get_token("https://cognitiveservices.azure.com/.default")
            headers["Authorization"] = f"Bearer {token.token}"

        body = {"userPrompt": user_prompt, "documents": documents}

        try:
            resp = await self._http.post(url, headers=headers, json=body)
            if resp.status_code >= 400:
                log.warning("Prompt Shields returned %s", resp.status_code)
                return False, []
            data = resp.json()
            prompt_attack = bool(
                (data.get("userPromptAnalysis") or {}).get("attackDetected")
            )
            doc_attacks = [
                i
                for i, d in enumerate(data.get("documentsAnalysis") or [])
                if isinstance(d, dict) and d.get("attackDetected")
            ]
            return prompt_attack, doc_attacks
        except Exception as ex:  # noqa: BLE001
            log.warning("Prompt Shields call failed; treating as not-detected: %s", ex)
            return False, []
