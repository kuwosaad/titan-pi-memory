"""Lean SQLite layout (TITAN_IO_LEAN_STORE, off by default): store derivable text once.

Column choices (each is applied per row only when the reconstruction is
verified byte-identical at write/migration time; otherwise the row keeps the
full value and its bit stays 0):

scenes.lean_flags
  1  messages_json: a message's ``content`` equal to the ``payload.content`` of
     the raw event with the same ``event_id`` (same row) is replaced by the
     marker key ``"_c": 1``.  raw_events_json is kept verbatim: it is the
     lossless evidence record and external tools read it with plain SQL.
  2  extraction_user_text = "\n\n".join(user message contents)  -> stored ''
  4  extraction_assistant_text = "\n\n".join(assistant contents) -> stored ''
memories.lean_flags
  1  provenance_user equals its scene's extraction_user_text      -> stored ''
  2  provenance_assistant equals the scene's extraction_assistant_text
     (only for scenes whose evidence is complete, which are immutable).
"""

from __future__ import annotations

import json
import os
import sqlite3
from typing import Any, Dict, Mapping, Optional, Tuple

SCENE_MESSAGES = 1
SCENE_USER = 2
SCENE_ASSISTANT = 4
MEM_PROV_USER = 1
MEM_PROV_ASSISTANT = 2
_MARK = "_c"


def lean_store_enabled() -> bool:
    from app.runtime.io_flags import io_flag

    return io_flag("LEAN_STORE")


LAYOUT_MARKER = "lean-1"


def mark_lean_layout(conn: sqlite3.Connection) -> None:
    """Record that this store uses the lean layout (read by migrations/tools).

    Titan versions without lean_layout ignore this key and would misread lean
    rows; the marker lets newer readers and a migration detect the layout.
    """

    conn.execute(
        "INSERT INTO metadata (key, value, updated_at) VALUES ('layout', ?, CURRENT_TIMESTAMP) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP",
        (LAYOUT_MARKER,),
    )


def _get(row: Mapping[str, Any], key: str, default: Any = None) -> Any:
    try:
        return row[key]
    except (KeyError, IndexError):
        return default


def _raw_content_by_event(raw_events_json: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    try:
        events = json.loads(raw_events_json or "[]")
    except json.JSONDecodeError:
        return out
    if not isinstance(events, list):
        return out
    for event in events:
        if not isinstance(event, dict):
            continue
        payload = event.get("payload")
        event_id = event.get("event_id")
        if isinstance(event_id, str) and isinstance(payload, dict) and isinstance(payload.get("content"), str):
            out.setdefault(event_id, payload["content"])
    return out


def _hydrate_messages(lean_json: str, raw_events_json: str) -> Optional[list]:
    messages = json.loads(lean_json or "[]")
    contents = _raw_content_by_event(raw_events_json)
    out = []
    for message in messages:
        if isinstance(message, dict) and _MARK in message:
            content = contents.get(message.get("event_id"))
            if content is None:
                return None
            message = {("content" if key == _MARK else key): (content if key == _MARK else value)
                       for key, value in message.items()}
        out.append(message)
    return out


def _joined(messages: list, role: str) -> str:
    return "\n\n".join(str(m.get("content") or "") for m in messages
                       if isinstance(m, dict) and m.get("role") == role)


def hydrate_scene_columns(row: Mapping[str, Any]) -> Dict[str, Any]:
    """Return full messages_json / extraction texts for a (possibly lean) row."""

    flags = int(_get(row, "lean_flags", 0) or 0)
    messages_json = row["messages_json"]
    user = row["extraction_user_text"]
    assistant = row["extraction_assistant_text"]
    if not flags:
        return {"messages_json": messages_json, "extraction_user_text": user,
                "extraction_assistant_text": assistant}
    messages = _hydrate_messages(messages_json, _get(row, "raw_events_json", "[]")) if flags & SCENE_MESSAGES \
        else json.loads(messages_json or "[]")
    if messages is None:
        raise ValueError(f"lean scene {row['scene_id']} cannot be hydrated")
    if flags & SCENE_MESSAGES:
        messages_json = json.dumps(messages)
    if flags & SCENE_USER:
        user = _joined(messages, "user")
    if flags & SCENE_ASSISTANT:
        assistant = _joined(messages, "assistant")
    return {"messages_json": messages_json, "extraction_user_text": user,
            "extraction_assistant_text": assistant}


def lean_scene_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """Lean version of a full scene row dict; every bit verified by round trip."""

    out = dict(row)
    out["lean_flags"] = 0
    if str(row.get("evidence_status") or "") != "complete":
        return out
    try:
        messages = json.loads(row["messages_json"] or "[]")
    except json.JSONDecodeError:
        return out
    if not isinstance(messages, list):
        return out
    contents = _raw_content_by_event(row.get("raw_events_json") or "[]")
    lean_messages = []
    changed = False
    for message in messages:
        if (isinstance(message, dict) and _MARK not in message and isinstance(message.get("content"), str)
                and contents.get(message.get("event_id")) == message["content"]):
            lean_messages.append({(_MARK if key == "content" else key): (1 if key == "content" else value)
                                  for key, value in message.items()})
            changed = True
        else:
            lean_messages.append(message)
    flags = 0
    if changed:
        candidate = json.dumps(lean_messages)
        if _hydrate_messages(candidate, row.get("raw_events_json") or "[]") is not None and \
                json.dumps(_hydrate_messages(candidate, row.get("raw_events_json") or "[]")) == row["messages_json"]:
            out["messages_json"] = candidate
            flags |= SCENE_MESSAGES
    for bit, key, role in ((SCENE_USER, "extraction_user_text", "user"),
                           (SCENE_ASSISTANT, "extraction_assistant_text", "assistant")):
        value = row.get(key) or ""
        if value and _joined(messages, role) == value:
            out[key] = ""
            flags |= bit
    out["lean_flags"] = flags
    if hydrate_scene_columns(out) != {k: row[k] for k in ("messages_json", "extraction_user_text",
                                                          "extraction_assistant_text")}:
        return {**row, "lean_flags": 0}
    return out


class SceneTextLookup:
    """Extraction texts of complete scenes, cached per DB file identity.

    Complete scenes are immutable (append_scenes rejects complete collisions),
    so a cached value stays valid while the file identity is unchanged.
    """

    def __init__(self, max_entries: int = 8192) -> None:
        self.max_entries = max_entries
        self.identity: Optional[Tuple[int, int]] = None
        self.entries: Dict[str, Tuple[str, str]] = {}

    def get(self, conn, db_path, scene_id: str) -> Optional[Tuple[str, str]]:
        try:
            st = os.stat(db_path)
            identity = (st.st_dev, st.st_ino)
        except OSError:
            identity = None
        if identity != self.identity:
            self.identity = identity
            self.entries.clear()
            self.bulk_loaded = False
        hit = self.entries.get(scene_id)
        if hit is not None:
            return hit
        if not getattr(self, "bulk_loaded", False):
            # One pass over the complete scenes instead of one query per memory.
            self.bulk_loaded = True
            try:
                rows = conn.execute("SELECT * FROM scenes WHERE evidence_status = 'complete'").fetchall()
            except sqlite3.OperationalError:
                return None
            if len(rows) <= self.max_entries:
                for row in rows:
                    full = hydrate_scene_columns(row)
                    self.entries[row["scene_id"]] = (full["extraction_user_text"], full["extraction_assistant_text"])
                hit = self.entries.get(scene_id)
                if hit is not None:
                    return hit
        try:
            row = conn.execute(
                "SELECT * FROM scenes WHERE scene_id = ? AND evidence_status = 'complete'", (scene_id,)
            ).fetchone()
        except sqlite3.OperationalError:  # memory-only database: no scenes table
            return None
        if row is None:
            return None
        full = hydrate_scene_columns(row)
        value = (full["extraction_user_text"], full["extraction_assistant_text"])
        if len(self.entries) >= self.max_entries:
            self.entries.clear()
        self.entries[scene_id] = value
        return value


def hydrate_memory_row(row, conn, db_path, lookup: SceneTextLookup):
    """Return the row (or a dict copy) with provenance columns restored."""

    flags = int(_get(row, "lean_flags", 0) or 0)
    if not flags:
        return row
    texts = lookup.get(conn, db_path, row["scene_id"])
    if texts is None:
        raise ValueError(f"lean memory {row['id']} has no complete scene")
    data = {key: row[key] for key in row.keys()}
    if flags & MEM_PROV_USER:
        data["provenance_user"] = texts[0]
    if flags & MEM_PROV_ASSISTANT:
        data["provenance_assistant"] = texts[1]
    data["lean_flags"] = 0
    return data


def lean_memory_row(row: Dict[str, Any], conn, db_path, lookup: SceneTextLookup) -> Dict[str, Any]:
    out = dict(row)
    out["lean_flags"] = 0
    scene_id = row.get("scene_id")
    if not scene_id:
        return out
    texts = lookup.get(conn, db_path, scene_id)
    if texts is None:
        return out
    flags = 0
    if row["provenance_user"] and row["provenance_user"] == texts[0]:
        out["provenance_user"] = ""
        flags |= MEM_PROV_USER
    if row["provenance_assistant"] and row["provenance_assistant"] == texts[1]:
        out["provenance_assistant"] = ""
        flags |= MEM_PROV_ASSISTANT
    out["lean_flags"] = flags
    return out


def _derived_text_sql(role: str, column: str, bit: int) -> str:
    content = (
        "COALESCE(json_extract(m.value, '$.content'), "
        "(SELECT json_extract(r.value, '$.payload.content') FROM json_each(scenes.raw_events_json) r "
        "WHERE json_extract(r.value, '$.event_id') = json_extract(m.value, '$.event_id') ORDER BY r.key LIMIT 1))"
    )
    return (
        f"(CASE WHEN (COALESCE(lean_flags, 0) & {bit}) THEN "
        f"(SELECT COALESCE(group_concat(COALESCE({content}, ''), char(10) || char(10) ORDER BY m.key), '') "
        f"FROM json_each(scenes.messages_json) m WHERE json_extract(m.value, '$.role') = '{role}') "
        f"ELSE {column} END)"
    )


USER_TEXT_SQL = _derived_text_sql("user", "extraction_user_text", SCENE_USER)
ASSISTANT_TEXT_SQL = _derived_text_sql("assistant", "extraction_assistant_text", SCENE_ASSISTANT)
