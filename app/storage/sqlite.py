"""Shared SQLite connection and path policy for Titan storage adapters.

This module is intentionally small: it centralizes timeout/busy handling while
leaving each adapter's schema and transactions unchanged.  The public helper
names are additive so existing private path imports remain valid during the
architecture migration.
"""

from __future__ import annotations

import os
import sqlite3
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

SQLITE_TIMEOUT_SECONDS = 30.0


def resolve_sqlite_path(default_path: Path, *, base_dir: Optional[Path] = None) -> Path:
    """Resolve the configured memory DB path relative to Titan's base dir."""

    from app.runtime.context import get_runtime_context

    context = get_runtime_context()
    configured_by_env = bool(context.environment.get("TITAN_MEMORY_DB_PATH"))
    configured_by_settings = bool(context.settings.get("memory_store_sqlite_path"))
    if configured_by_env or configured_by_settings:
        return Path(context.memory_db_path)

    fallback = Path(default_path).expanduser()
    if fallback.is_absolute():
        return fallback
    root = Path(base_dir).expanduser().resolve() if base_dir is not None else context.base_dir
    return (root / fallback).resolve()


def connect_sqlite(path: Path, *, read_only: bool = False) -> sqlite3.Connection:
    """Open a configured SQLite connection with consistent lock behavior."""

    if read_only:
        # URI mode=ro prevents a missing/raced path from being materialized
        # and makes the federation adapters genuinely read-only.
        conn = sqlite3.connect(
            f"{Path(path).expanduser().resolve().as_uri()}?mode=ro",
            timeout=SQLITE_TIMEOUT_SECONDS,
            uri=True,
        )
    else:
        # SQLite derives new journal and WAL modes from the database mode.
        # Also repair pre-existing sidecars before SQLite can open them.
        for suffix in ("", "-journal", "-wal", "-shm"):
            flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            if not suffix:
                flags |= os.O_CREAT
            try:
                fd = os.open(f"{path}{suffix}", flags, 0o600)
            except FileNotFoundError:
                if suffix:
                    continue
                raise
            try:
                if os.name == "posix":
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
                        raise OSError("Refusing unsafe SQLite file")
                    os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
        conn = sqlite3.connect(path, timeout=SQLITE_TIMEOUT_SECONDS)
    conn.execute(f"PRAGMA busy_timeout = {int(SQLITE_TIMEOUT_SECONDS * 1000)}")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def sqlite_connection(path: Path, *, read_only: bool = False) -> Iterator[sqlite3.Connection]:
    """Use a SQLite connection transactionally and close it deterministically.

    ``sqlite3.Connection`` itself commits or rolls back when used as a context
    manager, but it deliberately leaves the connection open.  Keep that
    transaction behavior while ensuring every storage operation releases its
    database handle on both success and error.
    """

    conn = connect_sqlite(path, read_only=read_only)
    try:
        with conn:
            yield conn
    finally:
        conn.close()
