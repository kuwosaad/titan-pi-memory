import errno as errno_codes
import json
import os
import shutil
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from app.runtime.context import get_runtime_context
from app.storage.permissions import open_private_append, private_mkdir, repair_private_tree

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows has no POSIX flock
    fcntl = None

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX has no Windows CRT locking
    msvcrt = None


_RUNTIME_CONTEXT = get_runtime_context()
BASE_DIR = _RUNTIME_CONTEXT.base_dir
OUT_DIR = BASE_DIR / "out"
SESSIONS_DIR = OUT_DIR / "sessions"
MEMORIES_DIR = OUT_DIR / "memories"
TRACES_DIR = _RUNTIME_CONTEXT.trace_dir
LEGACY_TRACES_DIR = OUT_DIR / "traces"
GRAPHS_DIR = OUT_DIR / "graphs"
_FILE_LOCK = threading.RLock()
_SECURED_TREES: set[tuple[str, int, int]] = set()
_CONTEXT_BASE_DIR = BASE_DIR
_CONTEXT_TRACE_DIR = TRACES_DIR


def _is_windows_lock_contention(exc: OSError) -> bool:
    """Return whether a CRT lock failure means another process owns it."""

    # msvcrt may expose either errno or winerror depending on Python/Windows
    # version. Do not retry unrelated failures such as invalid descriptors or
    # inaccessible paths: those are actionable errors, not contention.
    return (
        getattr(exc, "errno", None) in {
            errno_codes.EACCES,
            errno_codes.EAGAIN,
            errno_codes.EDEADLK,
        }
        or getattr(exc, "winerror", None) in {
            32,   # ERROR_SHARING_VIOLATION
            33,   # ERROR_LOCK_VIOLATION
            167,  # ERROR_LOCK_FAILED
        }
    )


@contextmanager
def interprocess_lock(path: Path):
    """Serialize read-modify-write transactions shared by agent processes."""

    lock_path = Path(path)
    private_mkdir(lock_path.parent)

    if fcntl is None:
        if msvcrt is None:  # pragma: no cover - every supported Windows Python has msvcrt
            raise RuntimeError("No supported interprocess locking primitive is available")

        # ``msvcrt.locking`` operates on a byte range starting at the current
        # file position. Keep one byte in the lock file so the range is stable,
        # then use the non-blocking mode in a short retry loop. ``LK_LOCK``
        # retries only ten times internally, which is too short for a busy MCP
        # ingest; the explicit loop preserves the blocking contract of flock.
        with open_private_append(lock_path) as handle:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
            handle.flush()
            os.fsync(handle.fileno())
            lock_mode = getattr(msvcrt, "LK_NBLCK", getattr(msvcrt, "LK_LOCK", 1))
            unlock_mode = getattr(msvcrt, "LK_UNLCK", 0)
            acquired = False
            try:
                while not acquired:
                    handle.seek(0)
                    try:
                        msvcrt.locking(handle.fileno(), lock_mode, 1)
                        acquired = True
                    except OSError as exc:
                        if not _is_windows_lock_contention(exc):
                            raise
                        time.sleep(0.05)
                yield
            finally:
                if acquired:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), unlock_mode, 1)
        return

    with open_private_append(lock_path) as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def refresh_runtime_paths() -> None:
    """Refresh storage paths when a host selects a new runtime context."""

    global _RUNTIME_CONTEXT, _CONTEXT_BASE_DIR, _CONTEXT_TRACE_DIR
    global BASE_DIR, OUT_DIR, SESSIONS_DIR, MEMORIES_DIR, TRACES_DIR, LEGACY_TRACES_DIR, GRAPHS_DIR
    context = get_runtime_context()
    if context.base_dir == _CONTEXT_BASE_DIR and context.trace_dir == _CONTEXT_TRACE_DIR:
        return
    _RUNTIME_CONTEXT = context
    _CONTEXT_BASE_DIR = context.base_dir
    _CONTEXT_TRACE_DIR = context.trace_dir
    BASE_DIR = context.base_dir
    OUT_DIR = BASE_DIR / "out"
    SESSIONS_DIR = OUT_DIR / "sessions"
    MEMORIES_DIR = OUT_DIR / "memories"
    TRACES_DIR = context.trace_dir
    LEGACY_TRACES_DIR = OUT_DIR / "traces"
    GRAPHS_DIR = OUT_DIR / "graphs"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def read_json(path: Path, default: Any = None) -> Any:
    if default is None:
        default = {}
    with _FILE_LOCK:
        if not path.exists():
            return default
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            # If a write was interrupted, callers get a safe default instead of crashing.
            return default


def atomic_write_text(path: Path, serialized: str) -> None:
    """Replace a file atomically without sharing a temp name across processes."""

    private_mkdir(path.parent)
    tmp_path: Optional[Path] = None

    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def write_json(path: Path, data: Any) -> None:
    serialized = json.dumps(data, indent=2, default=str)
    with _FILE_LOCK:
        atomic_write_text(path, serialized)


def session_path(session_id: str) -> Path:
    refresh_runtime_paths()
    return SESSIONS_DIR / f"{session_id}.json"


def ensure_dirs() -> None:
    from app.runtime.io_flags import DIRS_READY

    ready = DIRS_READY.get()
    if ready is not None and ready[0]:
        return
    refresh_runtime_paths()
    # ``traces`` imports these paths by value for backwards-compatible patch
    # points; refresh them after the session context has been refreshed.
    try:
        from . import traces

        traces.refresh_trace_paths()
    except ImportError:
        # Avoid an import cycle during the initial module load.
        pass
    for directory in (OUT_DIR, TRACES_DIR):
        private_mkdir(directory)
        with _FILE_LOCK:
            info = directory.lstat()
            identity = (str(directory), info.st_dev, info.st_ino)
            if identity not in _SECURED_TREES:
                issues = repair_private_tree(directory)
                if issues:
                    raise OSError("Cannot secure Titan data: " + "; ".join(issues))
                _SECURED_TREES.add(identity)
    for directory in (SESSIONS_DIR, MEMORIES_DIR):
        private_mkdir(directory)
    # Keep the historical repository layout available for older adapters and
    # readable views even when an explicit spool directory is configured.
    if LEGACY_TRACES_DIR != TRACES_DIR:
        private_mkdir(LEGACY_TRACES_DIR)
        _migrate_legacy_trace_files()
    private_mkdir(GRAPHS_DIR)
    if ready is not None:
        ready[0] = True


def _migrate_legacy_trace_files() -> None:
    """Copy old ``out/traces`` state into the active spool when absent."""

    names = (
        "trace_packets.json",
        "events.jsonl",
        "event_index.json",
        "checkpoints.json",
        "retry_queue.jsonl",
        "spool_cursors.json",
        "pending_user_messages.json",
    )
    for name in names:
        source = LEGACY_TRACES_DIR / name
        target = TRACES_DIR / name
        if source == target or not source.exists() or target.exists():
            continue
        temporary: Optional[Path] = None
        try:
            fd, temporary_name = tempfile.mkstemp(
                prefix=f".{name}.",
                suffix=".migration.tmp",
                dir=target.parent,
            )
            os.close(fd)
            temporary = Path(temporary_name)
            shutil.copyfile(source, temporary)
            os.replace(temporary, target)
        except OSError:
            # A read-only or concurrently removed legacy file can be retried
            # on the next invocation without taking down the active store.
            try:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
            except OSError:
                pass
            continue
