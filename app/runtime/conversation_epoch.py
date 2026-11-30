"""Durable marker that changes whenever a conversation boundary is observed.

Adapters spool ``session_created`` (start, resume, clear) and
``session_compacted`` events; ingest also treats the first event of an unseen
session as a start. Ingest bumps this marker, and the MCP read tools start a
fresh read session when it changed, so items delivered before the boundary are
delivered again instead of being replaced by "already returned" pointers.

The marker lives in the agent's trace directory, beside the event ledger. All
conversations of one agent namespace share it, so a boundary in one resets
dedup in the others too; that only causes a re-delivery, the safe direction.
A boundary takes effect once ingest has seen it (the ingest interval, a few
seconds by default).
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Iterable, Mapping, Optional

EPOCH_FILE_NAME = "conversation_epoch"
BOUNDARY_EVENT_TYPES = frozenset({"session_created", "session_compacted", "session_cleared"})


def epoch_path(trace_dir: Path) -> Path:
    return Path(trace_dir) / EPOCH_FILE_NAME


def read_epoch(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def bump_epoch(path: Path) -> str:
    """Write a fresh marker atomically and return it."""

    from app.storage.sessions import atomic_write_text

    token = f"{time.time_ns():x}-{os.getpid():x}"
    atomic_write_text(path, token + "\n")
    return token


def is_boundary_event(record: Mapping[str, object]) -> bool:
    return str(record.get("event_type") or "") in BOUNDARY_EVENT_TYPES


def bump_if_boundary(path: Path, records: Iterable[Mapping[str, object]], new_sessions: bool = False) -> bool:
    """Bump the marker when the admitted records cross a conversation boundary."""

    if not (new_sessions or any(is_boundary_event(record) for record in records)):
        return False
    try:
        bump_epoch(path)
    except OSError:
        return False  # Dedup then falls back to the idle timeout.
    return True
