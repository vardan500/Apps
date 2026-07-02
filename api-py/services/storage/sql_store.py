"""SQL-backed implementations of :mod:`app.services.storage` protocols.

Works on both SQLite (dev) and Postgres (prod) — the only dialect-specific
spot is the ``INSERT ... ON CONFLICT`` form, which is imported from the
right dialect at runtime. Everything else uses portable SQLAlchemy 2.x.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models import Message, Session as SessionModel, UsageCounter
from . import (
    MessageRow,
    QuotaWindowStatus,
    SessionForbidden,
    SessionNotFound,
    SessionRow,
    UsageStatus,
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _new_session_id() -> str:
    # Time-sortable id: base36 ms timestamp + 8 random hex chars.
    ts = int(_now().timestamp() * 1000)
    alphabet = "0123456789abcdefghijklmnopqrstuvwxyz"
    ts36 = ""
    n = ts
    while n:
        n, r = divmod(n, 36)
        ts36 = alphabet[r] + ts36
    return ts36 + secrets.token_hex(4)


def _to_session_row(s: SessionModel) -> SessionRow:
    return SessionRow(
        id=s.id,
        user_id=s.user_id,
        title=s.title,
        model_id=s.model_id,
        created_at=s.created_at,
        updated_at=s.updated_at,
        turn_count=s.turn_count,
        total_prompt_tokens=s.total_prompt_tokens,
        total_completion_tokens=s.total_completion_tokens,
        deleted_at=s.deleted_at,
    )


def _to_message_row(m: Message) -> MessageRow:
    return MessageRow(
        session_id=m.session_id,
        turn_index=m.turn_index,
        role=m.role,
        content=m.content,
        created_at=m.created_at,
    )


class SqlSessionStore:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sf = session_factory

    async def _load_owned(
        self, db: AsyncSession, *, user_id: str, session_id: str
    ) -> SessionModel:
        row = await db.get(SessionModel, session_id)
        if row is None or row.deleted_at is not None:
            raise SessionNotFound(session_id)
        if row.user_id != user_id:
            raise SessionForbidden(session_id)
        return row

    async def create_session(
        self, *, user_id: str, model_id: str, title: Optional[str] = None
    ) -> SessionRow:
        now = _now()
        row = SessionModel(
            id=_new_session_id(),
            user_id=user_id,
            title=title or "New chat",
            model_id=model_id,
            created_at=now,
            updated_at=now,
            turn_count=0,
            total_prompt_tokens=0,
            total_completion_tokens=0,
        )
        async with self._sf() as db, db.begin():
            db.add(row)
        return _to_session_row(row)

    async def get_session(self, *, user_id: str, session_id: str) -> SessionRow:
        async with self._sf() as db:
            row = await self._load_owned(db, user_id=user_id, session_id=session_id)
            return _to_session_row(row)

    async def list_sessions(
        self, *, user_id: str, limit: int = 50, offset: int = 0
    ) -> list[SessionRow]:
        async with self._sf() as db:
            result = await db.execute(
                select(SessionModel)
                .where(
                    SessionModel.user_id == user_id,
                    SessionModel.deleted_at.is_(None),
                )
                .order_by(SessionModel.updated_at.desc())
                .limit(limit)
                .offset(offset)
            )
            return [_to_session_row(s) for s in result.scalars().all()]

    async def rename_session(
        self, *, user_id: str, session_id: str, title: str
    ) -> SessionRow:
        async with self._sf() as db, db.begin():
            row = await self._load_owned(db, user_id=user_id, session_id=session_id)
            row.title = title
            row.updated_at = _now()
            return _to_session_row(row)

    async def soft_delete_session(self, *, user_id: str, session_id: str) -> None:
        async with self._sf() as db, db.begin():
            row = await self._load_owned(db, user_id=user_id, session_id=session_id)
            row.deleted_at = _now()

    async def load_messages(
        self,
        *,
        user_id: str,
        session_id: str,
        limit_last_turns: Optional[int] = None,
    ) -> list[MessageRow]:
        async with self._sf() as db:
            await self._load_owned(db, user_id=user_id, session_id=session_id)
            stmt = (
                select(Message)
                .where(Message.session_id == session_id)
                .order_by(
                    Message.turn_index.asc(),
                    Message.created_at.asc(),
                    Message.role.desc(),
                )
            )
            result = await db.execute(stmt)
            messages = [_to_message_row(m) for m in result.scalars().all()]

        if limit_last_turns is None or limit_last_turns <= 0 or not messages:
            return messages

        # A "turn" = one user message + (optionally) one assistant reply, all
        # sharing the same turn_index. Trim to the last N turns by index.
        max_turn = max(m.turn_index for m in messages)
        cutoff = max(0, max_turn - limit_last_turns + 1)
        return [m for m in messages if m.turn_index >= cutoff]

    async def append_message(
        self,
        *,
        user_id: str,
        session_id: str,
        role: str,
        content: str,
        prompt_tokens_delta: int = 0,
        completion_tokens_delta: int = 0,
    ) -> MessageRow:
        async with self._sf() as db, db.begin():
            session_row = await self._load_owned(
                db, user_id=user_id, session_id=session_id
            )

            # turn_index assignment: user opens a new turn, assistant reply
            # reuses the same index.
            max_idx_res = await db.execute(
                select(func.max(Message.turn_index)).where(
                    Message.session_id == session_id
                )
            )
            current_max = max_idx_res.scalar() or 0
            turn_index = current_max + 1 if role == "user" else (current_max or 1)

            msg = Message(
                session_id=session_id,
                turn_index=turn_index,
                role=role,
                content=content,
                created_at=_now(),
            )
            db.add(msg)

            session_row.updated_at = _now()
            if role == "user":
                session_row.turn_count += 1
            session_row.total_prompt_tokens += max(0, prompt_tokens_delta)
            session_row.total_completion_tokens += max(0, completion_tokens_delta)

            return _to_message_row(msg)


# --- Usage ------------------------------------------------------------------


def _daily_bucket(now: datetime) -> str:
    return "D:" + now.strftime("%Y-%m-%d")


def _monthly_bucket(now: datetime) -> str:
    return "M:" + now.strftime("%Y-%m")


def _window(used: int, cap: int, warn_threshold: float) -> QuotaWindowStatus:
    if cap <= 0:
        return QuotaWindowStatus(used=used, cap=cap, warn=False, blocked=False)
    return QuotaWindowStatus(
        used=used,
        cap=cap,
        warn=used >= int(cap * warn_threshold),
        blocked=used >= cap,
    )


class SqlUsageStore:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sf = session_factory

    async def get_status(
        self,
        *,
        user_id: str,
        daily_cap: int,
        monthly_cap: int,
        warn_threshold: float,
    ) -> UsageStatus:
        now = _now()
        daily = _daily_bucket(now)
        monthly = _monthly_bucket(now)
        async with self._sf() as db:
            res = await db.execute(
                select(UsageCounter).where(
                    UsageCounter.user_id == user_id,
                    UsageCounter.bucket.in_([daily, monthly]),
                )
            )
            rows = {r.bucket: r for r in res.scalars().all()}
        daily_used = (
            rows[daily].prompt_tokens + rows[daily].completion_tokens
            if daily in rows
            else 0
        )
        monthly_used = (
            rows[monthly].prompt_tokens + rows[monthly].completion_tokens
            if monthly in rows
            else 0
        )
        return UsageStatus(
            daily=_window(daily_used, daily_cap, warn_threshold),
            monthly=_window(monthly_used, monthly_cap, warn_threshold),
        )

    async def record(
        self,
        *,
        user_id: str,
        prompt_tokens: int,
        completion_tokens: int,
    ) -> None:
        if prompt_tokens <= 0 and completion_tokens <= 0:
            return
        now = _now()
        async with self._sf() as db, db.begin():
            dialect = db.bind.dialect.name
            if dialect == "sqlite":
                from sqlalchemy.dialects.sqlite import insert as _ins
            elif dialect in ("postgresql", "postgres"):
                from sqlalchemy.dialects.postgresql import insert as _ins
            else:  # pragma: no cover
                raise RuntimeError(f"SqlUsageStore: unsupported dialect {dialect!r}")

            for bucket in (_daily_bucket(now), _monthly_bucket(now)):
                base = _ins(UsageCounter.__table__).values(
                    user_id=user_id,
                    bucket=bucket,
                    prompt_tokens=max(0, prompt_tokens),
                    completion_tokens=max(0, completion_tokens),
                    request_count=1,
                    updated_at=now,
                )
                stmt = base.on_conflict_do_update(
                    index_elements=["user_id", "bucket"],
                    set_={
                        "prompt_tokens": UsageCounter.prompt_tokens
                        + base.excluded.prompt_tokens,
                        "completion_tokens": UsageCounter.completion_tokens
                        + base.excluded.completion_tokens,
                        "request_count": UsageCounter.request_count + 1,
                        "updated_at": now,
                    },
                )
                await db.execute(stmt)
