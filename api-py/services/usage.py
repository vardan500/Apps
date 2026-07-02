"""Per-user token quota tracker.

Thin policy wrapper over :class:`UsageStore` that reads the caps from
``Settings`` so callers don't have to thread them through. The storage
layer handles atomic increments.
"""
from __future__ import annotations

from config import Settings
from .storage import UsageStatus, UsageStore


class UsageTracker:
    def __init__(self, settings: Settings, store: UsageStore) -> None:
        self._settings = settings
        self._store = store

    async def check(self, user_id: str) -> UsageStatus:
        return await self._store.get_status(
            user_id=user_id,
            daily_cap=self._settings.daily_token_cap,
            monthly_cap=self._settings.monthly_token_cap,
            warn_threshold=self._settings.quota_warn_threshold,
        )

    async def record(
        self, user_id: str, prompt_tokens: int, completion_tokens: int
    ) -> None:
        await self._store.record(
            user_id=user_id,
            prompt_tokens=prompt_tokens or 0,
            completion_tokens=completion_tokens or 0,
        )
