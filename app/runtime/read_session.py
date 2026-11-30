"""Per-conversation read state: what was already delivered and how much text.

A conversation is approximated in three layers, each erring towards forgetting
(a forgotten item is only delivered again, which is safe):

1. One state per MCP connection (``get_read_session(connection)``), held
   weakly so a closed connection frees it. Direct calls share a process state.
2. A durable conversation epoch (``app.runtime.conversation_epoch``) that
   ingest bumps when a conversation starts, is cleared, or is compacted. A
   changed epoch starts a fresh state, because earlier tool results have left
   the model's context.
3. An idle timeout as the last fallback.
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
import weakref
from typing import Any, Mapping, Optional, Tuple

DEFAULT_CHAR_BUDGET = 60_000
DEFAULT_SOFT_RATIO = 0.7
DEFAULT_IDLE_RESET_SECONDS = 1800

ALREADY_RETURNED = "[Already returned earlier in this session: {id}]"
BUDGET_FOOTER = (
    "[Titan read budget {percent}% used: synthesize from the scenes already "
    "opened instead of broadening searches.]"
)


def already_returned(item_id: str) -> str:
    return ALREADY_RETURNED.format(id=item_id)


@dataclass(frozen=True)
class SceneDelivery:
    detail: str
    max_chars: int
    truncated: bool
    neighbors: int

    def covers(self, detail: str, max_chars: int, neighbors: int) -> bool:
        """Whether this earlier delivery already contained the new request."""

        if neighbors > self.neighbors:
            return False
        if self.detail == "full":
            return True
        if detail == "full":
            return False
        # Zero means unbounded, so only an untruncated delivery covers it.
        return not self.truncated or (0 < max_chars <= self.max_chars)


@dataclass
class ReadSession:
    char_budget: int = DEFAULT_CHAR_BUDGET
    soft_ratio: float = DEFAULT_SOFT_RATIO
    dedup_enabled: bool = True
    idle_reset_seconds: float = DEFAULT_IDLE_RESET_SECONDS
    returned_chars: int = 0
    _memories: set = field(default_factory=set)
    _scenes: dict = field(default_factory=dict)
    epoch: Optional[str] = None
    _last_activity: float = field(default_factory=time.monotonic)
    _lock: threading.RLock = field(default_factory=threading.RLock)

    def touch(self, epoch: Optional[str] = None) -> None:
        """Start afresh after an idle gap or a conversation-epoch change."""

        with self._lock:
            now = time.monotonic()
            idle = self.idle_reset_seconds > 0 and now - self._last_activity > self.idle_reset_seconds
            # A marker that appears or changes is a boundary; resetting a fresh state is a no-op.
            boundary = epoch is not None and epoch != self.epoch
            if idle or boundary:
                self._memories.clear()
                self._scenes.clear()
                self.returned_chars = 0
            if epoch is not None:
                self.epoch = epoch
            self._last_activity = now

    def reset(self) -> None:
        with self._lock:
            self._memories.clear()
            self._scenes.clear()
            self.returned_chars = 0
            self._last_activity = time.monotonic()

    # Memories -----------------------------------------------------------
    def memory_seen(self, key: Tuple[str, str]) -> bool:
        return self.dedup_enabled and key in self._memories

    def mark_memory(self, key: Tuple[str, str]) -> None:
        with self._lock:
            self._memories.add(key)

    # Scenes -------------------------------------------------------------
    def scene_covered(self, key: Tuple[str, str], version: tuple, detail: str, max_chars: int, neighbors: int) -> bool:
        if not self.dedup_enabled:
            return False
        with self._lock:
            stored_version, deliveries = self._scenes.get(key, (None, ()))
            return stored_version == version and any(d.covers(detail, max_chars, neighbors) for d in deliveries)

    def mark_scene(self, key: Tuple[str, str], version: tuple, delivery: SceneDelivery) -> None:
        with self._lock:
            stored_version, deliveries = self._scenes.get(key, (None, None))
            if stored_version != version:
                deliveries = []
                self._scenes[key] = (version, deliveries)
            if delivery not in deliveries:
                deliveries.append(delivery)

    # Budget -------------------------------------------------------------
    def record_chars(self, count: int) -> None:
        with self._lock:
            self.returned_chars += max(0, int(count))

    def budget_footer(self) -> Optional[str]:
        if self.char_budget <= 0:
            return None
        used = self.returned_chars / self.char_budget
        if used < self.soft_ratio:
            return None
        return BUDGET_FOOTER.format(percent=int(used * 100))


def _number(env_name: str, settings: Mapping[str, Any], key: str, default: float) -> float:
    raw = os.getenv(env_name)
    if raw is None or not raw.strip():
        raw = settings.get(key, default)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return float(default)


def build_read_session(settings: Optional[Mapping[str, Any]] = None) -> ReadSession:
    """Create a session from ``read_session`` settings and environment overrides.

    Environment: ``TITAN_SESSION_CHAR_BUDGET`` (0 disables the footer),
    ``TITAN_SESSION_SOFT_RATIO``, ``TITAN_SESSION_IDLE_RESET_SECONDS`` and
    ``TITAN_SESSION_DEDUP`` (0 disables repeat pointers).
    """

    config = dict((settings or {}).get("read_session") or {})
    dedup_raw = os.getenv("TITAN_SESSION_DEDUP")
    if dedup_raw is None or not dedup_raw.strip():
        dedup = bool(config.get("dedup_enabled", True))
    else:
        dedup = dedup_raw.strip().lower() not in {"0", "false", "no", "off"}
    return ReadSession(
        char_budget=int(_number("TITAN_SESSION_CHAR_BUDGET", config, "char_budget", DEFAULT_CHAR_BUDGET)),
        soft_ratio=_number("TITAN_SESSION_SOFT_RATIO", config, "soft_ratio", DEFAULT_SOFT_RATIO),
        dedup_enabled=dedup,
        idle_reset_seconds=_number(
            "TITAN_SESSION_IDLE_RESET_SECONDS", config, "idle_reset_seconds", DEFAULT_IDLE_RESET_SECONDS
        ),
    )


_SESSION: Optional[ReadSession] = None
_CONNECTION_SESSIONS: "weakref.WeakKeyDictionary[Any, ReadSession]" = weakref.WeakKeyDictionary()
_SESSION_LOCK = threading.Lock()


def _new_session() -> ReadSession:
    try:
        from app.runtime.context import get_runtime_context
        settings: Mapping[str, Any] = get_runtime_context().settings
    except Exception:
        settings = {}
    return build_read_session(settings)


def get_read_session(connection: Any = None) -> ReadSession:
    """State for one MCP connection, or the process state without one."""

    global _SESSION
    with _SESSION_LOCK:
        if connection is not None:
            try:
                session = _CONNECTION_SESSIONS.get(connection)
                if session is None:
                    session = _CONNECTION_SESSIONS[connection] = _new_session()
                return session
            except TypeError:
                pass  # Not weakly referenceable: share the process state.
        if _SESSION is None:
            _SESSION = _new_session()
        return _SESSION


def reset_read_session() -> None:
    global _SESSION
    with _SESSION_LOCK:
        _SESSION = None
        _CONNECTION_SESSIONS.clear()
