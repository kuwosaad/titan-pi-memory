"""Read-only verification of memory-to-scene provenance (V1–V4)."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from contextlib import contextmanager

from .sqlite import sqlite_connection
from .memories import SqliteMemoryRepository
from .scenes import SqliteSceneRepository


def _wal_mode(path: Path) -> bool:
    """SQLite header bytes 18-19 are 2 when the database uses WAL journaling."""
    with open(path, "rb") as handle:
        header = handle.read(20)
    return len(header) == 20 and header[18] == 2 and header[19] == 2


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
    elif not _wal_mode(path):
        # Rollback-journal stores: mode=ro takes shared locks, so verify never
        # reads a half-written database, and it creates no sidecar files.
        with sqlite_connection(path, read_only=True) as conn:
            yield conn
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


def _grounded_scene(scene: dict) -> dict:
    """Use message and tool projections only when their source events support them."""
    raw = scene.get("raw_events") or []
    if not raw:
        return scene
    from app.save_pipeline.pipeline import (
        _build_event_prompt, _scene_message_projection, _summarize_tool_event,
        _trace_packet_tool_calls,
    )

    raw_by_id = {str(event.get("event_id") or ""): event for event in raw if isinstance(event, dict)}
    has_source_text = any(any(_original_texts(event.get("payload") or {}))
                          for event in raw_by_id.values())
    roles = {str(message.get("message_id")): str(message.get("role"))
             for message in scene.get("messages") or [] if isinstance(message, dict)
             and message.get("message_id") and message.get("role") in {"user", "assistant"}}
    projected = _scene_message_projection(raw, {}, role_by_message_id=roles)
    trace = next((event for event in raw if isinstance(event, dict)
                  and event.get("event_type") == "trace_packet"
                  and str(event.get("event_id") or "") == str(scene.get("anchor_event_id") or "")), None)
    if trace is None:
        trace = next((event for event in raw if isinstance(event, dict)
                      and event.get("event_type") == "trace_packet"), None)
    if trace:
        prompt = _build_event_prompt(trace)
        if prompt:
            projected.extend(_scene_message_projection(raw, prompt, role_by_message_id=roles))
    projected_by_id = {}
    for message in projected:
        if message.event_id:
            projected_by_id.setdefault(str(message.event_id), set()).add((message.role, message.content))

    messages = []
    for message in scene.get("messages") or []:
        if not isinstance(message, dict):
            continue
        event_id = str(message.get("event_id") or "")
        event = raw_by_id.get(event_id)
        if event is None:
            # Partial legacy scenes may contain a message without its event.
            if not has_source_text and scene.get("evidence_status", "partial") == "partial":
                messages.append(message)
            continue
        expected = projected_by_id.get(event_id)
        pair = (str(message.get("role") or ""), str(message.get("content") or ""))
        if expected:
            if pair in expected:
                messages.append(message)
            continue
        source_text = list(_original_texts(event.get("payload") or {}))
        if (not source_text and scene.get("evidence_status", "partial") == "partial") or any(
            pair[1] and pair[1] in text for text in source_text
        ):
            messages.append(message)

    tools = []
    for tool in scene.get("tool_calls") or []:
        if not isinstance(tool, dict):
            continue
        event = raw_by_id.get(str(tool.get("event_id") or ""))
        if event is None:
            if not has_source_text and scene.get("evidence_status", "partial") == "partial":
                tools.append(tool)
            continue
        source_text = list(_original_texts(event.get("payload") or {}))
        candidates = _trace_packet_tool_calls(event) if event.get("event_type") == "trace_packet" else []
        summary = _summarize_tool_event(event)
        if summary:
            candidates.append(summary)
        if (not source_text and scene.get("evidence_status", "partial") == "partial") or any(all(str(tool.get(key) or "") == str(candidate.get(key) or "")
                                      for key in ("name", "summary", "excerpt")) for candidate in candidates):
            tools.append(tool)
            continue
        if all(not tool.get(key) or any(str(tool[key]) in text for text in source_text)
               for key in ("name", "summary", "excerpt")):
            tools.append(tool)
    return {**scene, "messages": messages, "tool_calls": tools}

def _scene_quote_matches(quote: str, role: str, scene: dict) -> bool:
    if not quote:
        return True
    messages = scene.get("messages") or []
    role_messages = [str(m.get("content") or "") for m in messages if isinstance(m, dict)
                     and (m.get("role") == role or (role == "user" and m.get("role") == "system"))]
    if any(quote in text for text in role_messages):
        return True
    # Codex recovery stores the ordered, deduplicated user messages joined
    # with blank lines rather than the labelled extraction projection.
    if quote in "\n\n".join(dict.fromkeys(role_messages)):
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
    grounded_scene = _grounded_scene(scene)
    provenance = memory.get("provenance") or {}
    for role in ("user", "assistant"):
        quote = str(provenance.get(role) or "")
        if quote and (quote not in str(scene.get(f"extraction_{role}_text") or "")
                      or not _scene_quote_matches(quote, role, grounded_scene)):
            result["failures"].append({"id": memory_id, "reason": "ungrounded_quote"})
    quote = str(memory.get("correction_evidence") or "")
    evidence = [str(message.get("content") or "") for message in grounded_scene.get("messages") or []]
    evidence.extend(_original_texts(grounded_scene.get("tool_calls") or []))
    for event in grounded_scene.get("raw_events") or []:
        if isinstance(event, dict):
            evidence.extend(_original_texts(event.get("payload") or {}))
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
