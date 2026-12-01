"""Save-path feature flags.

Each flag is read from ``TITAN_IO_<NAME>`` ("1"/"true"/"yes"/"on" or
"0"/"false"/"no"/"off"); an unset variable falls back to the default below.

On by default (identical stores, faster or more complete saves):
  PASS_SCOPE      resolve the runtime context and create the store directories
                  once per ingest/processing pass instead of on every storage
                  call (relies on: the TITAN_* environment and the store
                  directory tree do not change while one pass runs).
  LEDGER_CACHE    incremental, stat/fingerprint-validated parse cache of
                  traces/events.jsonl (see traces._LedgerCache).
  PASSAGE_INDEX   maintain a per-turn full-text index (scene_turns) at save
                  time and use it for passage search when it is current.

Off by default (change what readers see or the on-disk format):
  MEMORY_LINKS    write cross-session memory links at save time.
  RELATED_LINES   append a short "related to N:" line of linked scenes to
                  search results (needs MEMORY_LINKS stores).
  BRIEF_CAP_1000   raise the bundled brief character budget from 700 to 1,000.
  LEAN_STORE      lean SQLite layout (app/storage/lean_layout.py). Stores
                  written with it cannot be read by Titan versions without
                  lean_layout; they carry metadata layout=lean-1.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator, Mapping, Optional

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}
_DEFAULTS = {
    "PASS_SCOPE": True,
    "LEDGER_CACHE": True,
    "PASSAGE_INDEX": True,
    "MEMORY_LINKS": False,
    "RELATED_LINES": False,
    "BRIEF_CAP_1000": False,
    "LEAN_STORE": False,
}


def io_flag(name: str, environ: Optional[Mapping[str, str]] = None) -> bool:
    environment = os.environ if environ is None else environ
    value = (environment.get(f"TITAN_IO_{name}") or "").strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    return _DEFAULTS.get(name, False)


# Pass scope state: pinned runtime context and whether dirs were ensured.
PINNED_CONTEXT: ContextVar[Optional[object]] = ContextVar("titan_io_pinned_context", default=None)
DIRS_READY: ContextVar[Optional[list]] = ContextVar("titan_io_dirs_ready", default=None)


@contextmanager
def io_pass_scope() -> Iterator[None]:
    if PINNED_CONTEXT.get() is not None or not io_flag("PASS_SCOPE"):
        yield
        return
    from app.runtime.context import get_runtime_context

    context = get_runtime_context()
    token = PINNED_CONTEXT.set(context)
    dirs_token = DIRS_READY.set([False])
    try:
        yield
    finally:
        DIRS_READY.reset(dirs_token)
        PINNED_CONTEXT.reset(token)
