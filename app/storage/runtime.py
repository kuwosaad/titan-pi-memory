"""Runtime configuration shared by the memory and scene stores."""

from __future__ import annotations

from pathlib import Path


def _resolve_sqlite_path() -> Path:
    from app.runtime.context import get_runtime_context
    return get_runtime_context().memory_db_path


def _resolve_backend() -> str:
    from app.runtime.context import get_runtime_context
    return get_runtime_context().memory_backend


def _resolve_read_fallback() -> str:
    from app.runtime.context import get_runtime_context
    return get_runtime_context().read_fallback
