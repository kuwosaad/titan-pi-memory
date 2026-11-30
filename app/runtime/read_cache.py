"""Version-keyed LRU cache for read-only lookups.

Every entry is keyed by a store version, so a write makes older entries
unreachable instead of relying on explicit eviction. The version combines an
in-process write counter with the on-disk identity of each store file, which
also covers writers in other processes (hooks, daemons, other agents).
"""

from __future__ import annotations

import os
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Hashable, Iterable, Optional, Tuple

_WRITE_COUNTER = 0
_COUNTER_LOCK = threading.Lock()

# SQLite rewrites the shared-memory index on plain reads; it is not a write.
_IGNORED_SUFFIXES = ("-shm",)


def bump_store_version() -> int:
    """Record a local write. Storage adapters call this after every append."""

    global _WRITE_COUNTER
    with _COUNTER_LOCK:
        _WRITE_COUNTER += 1
        return _WRITE_COUNTER


def write_counter() -> int:
    return _WRITE_COUNTER


def _file_identity(path: Path) -> Tuple[str, int, int]:
    try:
        stat = path.stat()
    except OSError:
        return (str(path), -1, -1)
    return (str(path), stat.st_mtime_ns, stat.st_size)


def store_fingerprint(paths: Iterable[Path]) -> Tuple[Any, ...]:
    """Identify the current contents of the given store files or directories.

    A directory contributes every regular file directly inside it, so SQLite
    journals and JSON stores are covered without knowing the backend.
    """

    identities = []
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            try:
                children = sorted(child for child in path.iterdir() if child.is_file())
            except OSError:
                children = []
            identities.extend(
                _file_identity(child) for child in children
                if not child.name.endswith(_IGNORED_SUFFIXES)
            )
        else:
            identities.append(_file_identity(path))
    return (write_counter(), tuple(identities))


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "").strip() or default)
    except ValueError:
        return default


class VersionedLRUCache:
    """Small thread-safe LRU whose entries expire after ``ttl_seconds``.

    The time limit bounds results that depend on the clock, such as relative
    date filters, which no store version can describe.
    """

    def __init__(self, max_entries: int = 128, ttl_seconds: float = 300.0) -> None:
        self.max_entries = max(0, int(max_entries))
        self.ttl_seconds = float(ttl_seconds)
        self._entries: "OrderedDict[Hashable, Tuple[float, Any]]" = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def get(self, key: Hashable) -> Tuple[bool, Any]:
        if not self.max_entries:
            return False, None
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and (self.ttl_seconds <= 0 or now - entry[0] <= self.ttl_seconds):
                self._entries.move_to_end(key)
                self.hits += 1
                return True, entry[1]
            if entry is not None:
                del self._entries[key]
            self.misses += 1
            return False, None

    def put(self, key: Hashable, value: Any) -> None:
        if not self.max_entries:
            return
        with self._lock:
            self._entries[key] = (time.monotonic(), value)
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)

    def get_or_compute(self, key: Hashable, compute: Callable[[], Any],
                       cacheable: Optional[Callable[[Any], bool]] = None,
                       on_hit: Optional[Callable[[Any], None]] = None) -> Any:
        """Return the cached value or compute it.

        ``on_hit`` replays bookkeeping that the computation would have done,
        so a hit stays observably equivalent to an uncached call.
        """
        found, value = self.get(key)
        if found:
            if on_hit is not None:
                on_hit(value)
            return value
        value = compute()
        if cacheable is None or cacheable(value):
            self.put(key, value)
        return value

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self.hits = 0
            self.misses = 0

    def __len__(self) -> int:
        return len(self._entries)


def freeze(value: Any) -> Hashable:
    """Turn JSON-like call arguments into a deterministic hashable key."""

    if isinstance(value, dict):
        return tuple(sorted((str(key), freeze(item)) for key, item in value.items()))
    if isinstance(value, (list, tuple)):
        return tuple(freeze(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return tuple(sorted(freeze(item) for item in value))
    return value


_READ_CACHE: Optional[VersionedLRUCache] = None


def get_read_cache() -> VersionedLRUCache:
    """Process-wide cache for search and scene lookups.

    ``TITAN_READ_CACHE_SIZE=0`` disables it; ``TITAN_READ_CACHE_TTL_SECONDS``
    bounds how long an entry may be reused.
    """

    global _READ_CACHE
    if _READ_CACHE is None:
        _READ_CACHE = VersionedLRUCache(
            max_entries=_env_int("TITAN_READ_CACHE_SIZE", 128),
            ttl_seconds=_env_int("TITAN_READ_CACHE_TTL_SECONDS", 300),
        )
    return _READ_CACHE


def reset_read_cache() -> None:
    global _READ_CACHE
    _READ_CACHE = None
