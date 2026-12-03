"""Read-only verification of memory-to-scene provenance (V1–V4)."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from contextlib import contextmanager

from .sqlite import sqlite_connection
from .memories import SqliteMemoryRepository
from .scenes import SqliteSceneRepository


@contextmanager
def _read_connection(path: Path):
    wal = Path(str(path) + "-wal")
    shm = Path(str(path) + "-shm")
    if wal.exists():
        if not shm.is_file():
            raise ValueError("WAL exists without its shared-memory file; retry after it is restored or checkpointed")
        with sqlite_connection(path, read_only=True) as conn:
            yield conn
        if not wal.exists() or not shm.exists():
            raise ValueError("SQLite sidecars changed during verification; retry")
    else:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()
        if wal.exists():
            raise ValueError("a WAL appeared during verification; retry")


def _original_texts(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from _original_texts(child)
    elif isinstance(value, list):
        for child in value:
            yield from _original_texts(child)


def _scene_quote_matches(quote: str, role: str, scene: dict) -> bool:
    if not quote:
        return True
    messages = scene.get("messages") or []
    role_messages = [str(m.get("content") or "") for m in messages if isinstance(m, dict)
                     and (m.get("role") == role or (role == "user" and m.get("role") == "system"))]
    if any(quote in text for text in role_messages):
        return True
    # Scene projections contain labels and tool summaries, not just messages.
    # Reconstruct the exact projection from recorded scene evidence.
    from app.save_pipeline.pipeline import _build_scene_extraction_projection
    from app.storage.models import SceneMessage
    projected = _build_scene_extraction_projection(
        [SceneMessage(**m) for m in messages], scene.get("tool_calls") or [], scene.get("raw_events") or [])
    return quote == projected[0 if role == "user" else 1]

def _check(result: dict, memory: dict, scene: dict | None, *, legacy: bool) -> None:
    result["checked"] += 1
    memory_id = str(memory.get("id") or "")
    if not scene:
        if legacy:
            result["legacy_unprovable"] += 1
        else:
            result["failures"].append({"id": memory_id, "reason": "orphan"})
        return
    # Raw events are authoritative when available. Older partial scenes may
    # only retain event IDs on their recorded messages and tool calls.
    event_lists = ("raw_events",) if scene.get("raw_events") else ("messages", "tool_calls")
    events = {str(event.get("event_id")) for key in event_lists
              for event in scene.get(key, []) if isinstance(event, dict) and event.get("event_id")}
    if any(str(event_id) not in events for event_id in memory.get("source_event_ids", [])):
        result["failures"].append({"id": memory_id, "reason": "ungrounded_event"})
    provenance = memory.get("provenance") or {}
    for role in ("user", "assistant"):
        quote = str(provenance.get(role) or "")
        if quote and (quote not in str(scene.get(f"extraction_{role}_text") or "")
                      or not _scene_quote_matches(quote, role, scene)):
            result["failures"].append({"id": memory_id, "reason": "ungrounded_quote"})
    quote = str(memory.get("correction_evidence") or "")
    evidence = list(_original_texts({key: scene.get(key) or [] for key in ("messages", "tool_calls", "raw_events")}))
    if quote and not any(quote in text for text in evidence):
        result["failures"].append({"id": memory_id, "reason": "ungrounded_quote"})


def verify_store(path: Path) -> dict:
    """Inspect a SQLite or JSON store without creating or changing files."""
    result = {"path": str(path), "checked": 0, "legacy_unprovable": 0, "failures": []}
    if not path.is_file():
        result["error"] = "memory store does not exist"
        return result
    try:
        if path.suffix == ".json":
            records = json.loads(path.read_text())
            scene_path = path.parent / "scenes.json"
            scenes = json.loads(scene_path.read_text()) if scene_path.exists() else []
            by_id = {str(scene.get("scene_id") or ""): scene for scene in scenes}
            marker = path.with_name(path.name + ".provenance-v1.json")
            legacy_ids = set(json.loads(marker.read_text()).get("legacy_ids", [])) if marker.exists() else None
            for memory in records:
                scene_id = str(memory.get("scene_id") or "").strip()
                _check(result, memory, by_id.get(scene_id) if scene_id else None,
                       legacy=legacy_ids is None or str(memory.get("id")) in legacy_ids)
        else:
            memories = SqliteMemoryRepository(path, initialize=False)
            scenes = SqliteSceneRepository(path, initialize=False)
            with _read_connection(path) as conn:
                tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "memories" not in tables:
                    result["error"] = "memory table does not exist"
                    return result
                migrated = "metadata" in tables and bool(conn.execute(
                    "SELECT 1 FROM metadata WHERE key='provenance_v1_migrated'"
                ).fetchone())
                legacy_ids = ({str(row[0]) for row in conn.execute("SELECT memory_id FROM provenance_legacy_orphans")}
                              if "provenance_legacy_orphans" in tables else set())
                for row in conn.execute("SELECT * FROM memories"):
                    memory = memories._row_to_memory(memories._hydrate_row(row, conn), decode_embedding=False)
                    scene_id = str(memory.get("scene_id") or "").strip()
                    scene_row = (conn.execute("SELECT * FROM scenes WHERE scene_id=?", (scene_id,)).fetchone()
                                 if scene_id and "scenes" in tables else None)
                    scene = scenes._row_to_scene(scene_row) if scene_row else None
                    _check(result, memory, scene, legacy=str(memory.get("id")) in legacy_ids or not migrated)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError) as exc:
        result["error"] = f"unable to verify store: {exc}"
    return result
