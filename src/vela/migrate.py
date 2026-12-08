"""Versioned SQL migrations.

    python -m vela.migrate            # apply every pending migration
    python -m vela.migrate status     # show applied / pending
    python -m vela.migrate --to 0001  # stop after a version
    python -m vela.migrate baseline   # mark 0001 applied on a database created before
                                      # migrations existed, then apply the rest

The runner takes a Postgres advisory lock so two API replicas booting at once cannot race.
Each file is applied in its own transaction and recorded with a checksum; editing an
already-applied file is an error, not a silent drift.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import sys
from pathlib import Path

import asyncpg

from .config import settings

ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS_DIR = Path(os.environ.get("MIGRATIONS_DIR", ROOT / "db" / "migrations"))
LOCK_KEY = "vela:migrations"


def migration_files() -> list[Path]:
    if not MIGRATIONS_DIR.exists():
        raise SystemExit(f"migrations directory not found: {MIGRATIONS_DIR}")
    return sorted(p for p in MIGRATIONS_DIR.glob("*.sql") if p.is_file())


def checksum(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


async def _ensure_table(conn: asyncpg.Connection) -> None:
    await conn.execute(
        """create table if not exists schema_migration (
             version     text primary key,
             checksum    text not null,
             applied_at  timestamptz not null default now()
           )"""
    )


async def _applied(conn: asyncpg.Connection) -> dict[str, str]:
    rows = await conn.fetch("select version, checksum from schema_migration")
    return {r["version"]: r["checksum"] for r in rows}


async def status(conn: asyncpg.Connection) -> int:
    await _ensure_table(conn)
    applied = await _applied(conn)
    files = migration_files()
    if not files:
        print("no migration files")
        return 0
    for path in files:
        version = path.stem
        mark = "applied" if version in applied else "pending"
        if version in applied and applied[version] != checksum(path):
            mark = "CHANGED"
        print(f"{version:32} {mark}")
    pending = [p for p in files if p.stem not in applied]
    print(f"\n{len(applied)} applied, {len(pending)} pending")
    return 0


async def migrate(conn: asyncpg.Connection, to: str | None = None) -> int:
    await _ensure_table(conn)
    async with conn.transaction():
        await conn.execute("select pg_advisory_xact_lock(hashtext($1))", LOCK_KEY)

        # A database created by the old `psql -f db/schema.sql` has all of 0001 but no
        # migration history. Refuse to guess: the operator runs `baseline`.
        exists = await conn.fetchval(
            "select exists (select 1 from information_schema.tables "
            "where table_schema = 'public' and table_name = 'candidate')"
        )
        applied = await _applied(conn)
        if exists and not applied:
            print(
                "This database already has Vela tables but no migration history.\n"
                "Run `python -m vela.migrate baseline` to mark 0001 as applied, or use a\n"
                "fresh database. No changes were made.",
                file=sys.stderr,
            )
            return 2

        for path in migration_files():
            version = path.stem
            if to and version > to:
                break
            digest = checksum(path)
            if version in applied:
                if applied[version] != digest:
                    print(
                        f"migration {version} was changed after it was applied.\n"
                        "Add a new migration instead of editing history.",
                        file=sys.stderr,
                    )
                    return 3
                continue
            print(f"applying {version} ...", end="", flush=True)
            sql = path.read_text()
            await conn.execute(sql)
            await conn.execute(
                "insert into schema_migration (version, checksum) values ($1, $2)",
                version,
                digest,
            )
            print(" ok")
    print("migrations up to date")
    return 0


async def baseline(conn: asyncpg.Connection) -> int:
    await _ensure_table(conn)
    files = migration_files()
    if not files:
        print("no migration files")
        return 1
    first = files[0]
    exists = await conn.fetchval(
        "select exists (select 1 from information_schema.tables "
        "where table_schema = 'public' and table_name = 'candidate')"
    )
    if not exists:
        print("no existing schema to baseline; run `python -m vela.migrate` instead")
        return 1
    await conn.execute(
        """insert into schema_migration (version, checksum) values ($1, $2)
           on conflict (version) do nothing""",
        first.stem,
        checksum(first),
    )
    print(f"baselined {first.stem}")
    return await migrate(conn)


async def run(argv: list[str]) -> int:
    command = argv[0] if argv and not argv[0].startswith("--") else "migrate"
    to = None
    if "--to" in argv:
        index = argv.index("--to")
        if index + 1 >= len(argv):
            print("--to requires a version", file=sys.stderr)
            return 1
        to = argv[index + 1]

    conn = await asyncpg.connect(settings.database_url)
    try:
        if command == "status":
            return await status(conn)
        if command == "baseline":
            return await baseline(conn)
        return await migrate(conn, to=to)
    finally:
        await conn.close()


def main() -> None:
    try:
        raise SystemExit(asyncio.run(run(sys.argv[1:])))
    except KeyboardInterrupt:
        raise SystemExit(130) from None


if __name__ == "__main__":
    main()
