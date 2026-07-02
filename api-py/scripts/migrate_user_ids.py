"""One-off migration: rewrite legacy dev-mode `user_id` values to UPN.

Use this once when promoting an environment from `AUTH_DEV_HEADER_ENABLED=true`
to `AUTH_EASY_AUTH_ENABLED=true`. The dev seam let any free-form string become
the `user_id` (whatever the operator typed into the sidebar); after the cut
over, identity is the lower-cased UPN that the Easy Auth principal parser
returns.

Provide a mapping of `legacy_user_id -> upn` and run:

    python -m scripts.migrate_user_ids --map mapping.json
    python -m scripts.migrate_user_ids --map mapping.json --apply

The script is **idempotent** (running it twice is a no-op) and **dry-run by
default** — pass `--apply` to actually write. UPNs are lower-cased on the way
in to match what the runtime parser will produce.

Mapping file format::

    {
      "alice": "alice.smith@tcu.org",
      "BOB": "robert.jones@tcu.org"
    }

Rewrites cover every table that keys off `user_id` today: `sessions`,
`session_attachments`, and `usage_counters`.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from sqlalchemy import text

# Allow `python scripts/migrate_user_ids.py` to find sibling modules.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import get_settings  # noqa: E402
from db import create_engine, create_session_factory  # noqa: E402


TABLES = ("sessions", "session_attachments", "usage_counters")


def _load_mapping(path: Path) -> dict[str, str]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise SystemExit("Mapping file must be a JSON object {legacy: upn}")
    normalized: dict[str, str] = {}
    for legacy, upn in raw.items():
        if not isinstance(legacy, str) or not isinstance(upn, str):
            raise SystemExit("Mapping keys and values must both be strings")
        normalized[legacy] = upn.strip().lower()
    return normalized


async def _migrate(mapping: dict[str, str], apply: bool) -> int:
    settings = get_settings()
    engine = create_engine(settings)
    session_factory = create_session_factory(engine)

    total = 0
    try:
        async with session_factory() as db:
            for legacy, upn in mapping.items():
                if legacy == upn:
                    continue
                for table in TABLES:
                    if apply:
                        result = await db.execute(
                            text(
                                f"UPDATE {table} SET user_id = :new "
                                f"WHERE user_id = :old"
                            ),
                            {"new": upn, "old": legacy},
                        )
                        affected = result.rowcount or 0
                    else:
                        result = await db.execute(
                            text(
                                f"SELECT COUNT(*) FROM {table} "
                                f"WHERE user_id = :old"
                            ),
                            {"old": legacy},
                        )
                        affected = result.scalar_one()
                    print(f"  {table}: {legacy!r} -> {upn!r}  ({affected} row(s))")
                    total += affected
            if apply:
                await db.commit()
    finally:
        await engine.dispose()

    return total


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--map",
        required=True,
        type=Path,
        help="Path to JSON mapping {legacy_user_id: upn}",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Actually write. Without this flag, only counts rows that would change.",
    )
    args = parser.parse_args()

    mapping = _load_mapping(args.map)
    if not mapping:
        print("Empty mapping; nothing to do.")
        return

    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"[{mode}] migrating {len(mapping)} user(s) across tables: {', '.join(TABLES)}")
    total = asyncio.run(_migrate(mapping, args.apply))
    verb = "rewrote" if args.apply else "would rewrite"
    print(f"\nDone. {verb} {total} row(s). Re-run with --apply to commit." if not args.apply else f"\nDone. {verb} {total} row(s).")


if __name__ == "__main__":
    main()
