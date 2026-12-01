"""Save-time derived structures: cross-session memory links and the passage index.

Flags live in app/runtime/io_flags.py:
  TITAN_IO_MEMORY_LINKS (default off)  write memory_links when memories are saved.
  TITAN_IO_RELATED_LINES (default off) render a "related to N:" line per card.
  TITAN_IO_PASSAGE_INDEX (default on)  write scene_turns + scene_turns_fts when
                                       scenes are saved.

Link parameters were tuned on the save-lab dev split (150 LongMemEval-S cases):
cosine >= 0.65, top 3 other-session neighbours per new memory, stored in both
directions; at most 2 related lines of 2 scenes each per search result.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Dict, Iterable, List

import numpy as np

LINK_TOP_N = 3
LINK_MIN_COS = 0.65
RELATED_PER_LINE = 2
RELATED_MAX_LINES = 2


# ----------------------------------------------------------------------------- memory links
LINKS_DDL = """CREATE TABLE IF NOT EXISTS memory_links (
 src TEXT NOT NULL, dst TEXT NOT NULL, score REAL NOT NULL, PRIMARY KEY (src, dst))"""


def _unit_rows(rows) -> np.ndarray:
    matrix = np.stack([np.frombuffer(r[2], dtype=np.float32, count=int(r[3])) for r in rows])
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return matrix / norms


def link_rows(conn: sqlite3.Connection, record_ids: List[str]) -> List[tuple]:
    """(src, dst, score) rows, both directions, for memories just inserted.

    Each new memory links to its most similar memories from other sessions that
    were already in the store (memories saved in the same call are excluded).
    """
    rows = conn.execute(
        "SELECT id, session_id, embedding_blob, embedding_dim FROM memories "
        "WHERE embedding_dim > 0 AND length(embedding_blob) = 4 * embedding_dim").fetchall()
    by_dimension = {}
    for row in rows:
        by_dimension.setdefault(row[3], []).append(row)
    new = set(record_ids)
    out = []
    for group in by_dimension.values():
        positions = {row[0]: i for i, row in enumerate(group) if row[0] in new}
        if not positions:
            continue
        ids = [row[0] for row in group]
        sessions = np.array([str(row[1]) for row in group])
        matrix = _unit_rows(group)
        eligible_old = np.array([memory_id not in new for memory_id in ids])
        for memory_id, i in positions.items():
            sims = matrix @ matrix[i]
            mask = eligible_old & (sessions != sessions[i]) & (sims >= LINK_MIN_COS)
            candidates = np.where(mask)[0]
            for j in candidates[np.argsort(-sims[candidates], kind="stable")][:LINK_TOP_N]:
                score = float(sims[j])
                out.extend([(memory_id, ids[j], score), (ids[j], memory_id, score)])
    return out


def write_links(conn: sqlite3.Connection, record_ids: List[str]) -> int:
    conn.execute(LINKS_DDL)
    rows = link_rows(conn, record_ids)
    conn.executemany("INSERT OR REPLACE INTO memory_links VALUES (?, ?, ?)", rows)
    return len(rows)


def related_lines(db_path, cards: List[Dict[str, Any]], *, active_agent: str = "") -> List[Dict[str, Any]]:
    """Up to RELATED_MAX_LINES lines naming linked scenes not already shown."""
    conn = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='memory_links'").fetchone():
            return []
        shown = {str(c.get("scene_id") or "") for c in cards
                 if (c.get("source_agent") or active_agent) == active_agent}
        out = []
        for idx, card in enumerate(cards, start=1):
            if len(out) >= RELATED_MAX_LINES:
                break
            if ((card.get("source_agent") or active_agent) != active_agent or not card.get("id")
                    or card.get("result_kind") == "source_passage"):
                continue
            pointers = []
            for scene, session, ts in conn.execute(
                    "SELECT m.scene_id, m.session_id, m.ts FROM memory_links l JOIN memories m ON m.id = l.dst "
                    "WHERE l.src = ? ORDER BY l.score DESC", (card["id"],)):
                if not scene or scene in shown:
                    continue
                shown.add(scene)
                pointers.append({"scene_id": scene, "session_id": session, "date": str(ts or "")[:10]})
                if len(pointers) >= RELATED_PER_LINE:
                    break
            if pointers:
                text = f"   related to {idx}: " + ", ".join(f"{p['scene_id']} ({p['date']})" for p in pointers)
                out.append({"card": idx, "text": text, "pointers": pointers})
        return out
    finally:
        conn.close()


# ----------------------------------------------------------------------------- passage index
# scene_turns holds one row per conversational turn (no text); the FTS5 table is
# contentless, so turn text is stored once (in the scene) and read back from the
# scene at query time. Requires SQLite >= 3.43 (contentless_delete); on older
# SQLite the index is not written and passage search keeps the full scan.
SCENE_TURNS_DDL = (
    "CREATE TABLE IF NOT EXISTS scene_turns (scene_id TEXT NOT NULL, session_id TEXT NOT NULL, "
    "event_id TEXT NOT NULL, role TEXT NOT NULL, ts TEXT NOT NULL, PRIMARY KEY (scene_id, event_id))",
    "CREATE VIRTUAL TABLE IF NOT EXISTS scene_turns_fts USING fts5(text, content='', contentless_delete=1, "
    "tokenize='porter unicode61 remove_diacritics 2')",
)


def passage_index_supported() -> bool:
    return sqlite3.sqlite_version_info >= (3, 43, 0)


def passage_index_ready(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM metadata WHERE key='passage_index' AND value='1' "
        "AND EXISTS (SELECT 1 FROM sqlite_master WHERE name='scene_turns_fts')"
    ).fetchone() is not None


def reset_passage_index(conn: sqlite3.Connection) -> None:
    for statement in SCENE_TURNS_DDL:
        conn.execute(statement)
    conn.execute("DELETE FROM scene_turns_fts")
    conn.execute("DELETE FROM scene_turns")
    # Readers fall back to scanning if a writer changed scenes without updating the index.
    for event in ("INSERT", "UPDATE", "DELETE"):
        conn.execute(
            f"CREATE TRIGGER IF NOT EXISTS scene_turns_stale_after_{event.lower()} "
            f"AFTER {event} ON scenes BEGIN DELETE FROM metadata WHERE key='passage_index'; END"
        )


def mark_passage_index_ready(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES ('passage_index', '1')")


def index_scene_turns(conn: sqlite3.Connection, scenes: Iterable[Dict[str, Any]]) -> int:
    """Write (or rewrite) the turn index rows of the given full scenes."""
    if not passage_index_supported():
        return 0
    from app.retrieval_pipeline.source_search import canonical_scene_messages
    for statement in SCENE_TURNS_DDL:
        conn.execute(statement)
    count = 0
    for scene in scenes:
        scene_id = str(scene.get("scene_id") or "")
        old = [row[0] for row in conn.execute("SELECT rowid FROM scene_turns WHERE scene_id = ?", (scene_id,))]
        if old:
            conn.executemany("DELETE FROM scene_turns_fts WHERE rowid = ?", [(rowid,) for rowid in old])
            conn.execute("DELETE FROM scene_turns WHERE scene_id = ?", (scene_id,))
        for message in canonical_scene_messages(scene):
            cursor = conn.execute(
                "INSERT INTO scene_turns (scene_id, session_id, event_id, role, ts) VALUES (?, ?, ?, ?, ?)",
                (scene_id, str(scene.get("session_id") or ""), str(message.get("event_id") or ""),
                 str(message.get("role") or ""), str(scene.get("ts") or "")))
            conn.execute("INSERT INTO scene_turns_fts (rowid, text) VALUES (?, ?)",
                         (cursor.lastrowid, str(message.get("content") or "").casefold()))
            count += 1
    return count
