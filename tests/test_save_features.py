"""Combined save-pipeline changes: passage index, evidence ids, links, lean marker."""
import random
import sqlite3
from pathlib import Path

import numpy as np
import pytest

import app.save_pipeline.pipeline as pipeline
from app.retrieval_pipeline.source_search import search_source_passages
from app.runtime.context import RuntimeContext
from app.save_pipeline import save_features
from app.storage.scenes import SqliteSceneRepository

WORDS = ("silver boots discount price tennis racket store bought gift coffee recipe baking cookies "
         "shopping shopped running marathon H&M tops color trip Paris museum ticket booked").split()


def make_scenes(seed, count=40):
    rng = random.Random(seed)
    scenes = []
    for i in range(count):
        messages = []
        for t, role in enumerate(("user", "assistant")):
            text = " ".join(rng.choice(WORDS) for _ in range(rng.randint(3, 60)))
            messages.append({"role": role, "content": text, "event_id": f"e{i:03d}_{t}"})
        raw = [{"seq": 2 * i + t + 1, "event_id": m["event_id"], "event_type": f"{m['role']}_message",
                "session_id": f"s{i % 5}", "ts": f"2026-01-{1 + i % 28:02d}T00:00:00+00:00",
                "payload": {"content": m["content"]}} for t, m in enumerate(messages)]
        scenes.append({"scene_id": f"s{i % 5}:scene:{i}", "session_id": f"s{i % 5}", "turn": i,
                       "ts": f"2026-01-{1 + i % 28:02d}T00:00:00+00:00", "messages": messages,
                       "raw_events": raw, "source_event_ids": [m["event_id"] for m in messages],
                       "anchor_event_id": messages[-1]["event_id"],
                       "start_event_seq": raw[0]["seq"], "end_event_seq": raw[-1]["seq"],
                       "evidence_status": "complete", "evidence_version": 1})
    return scenes


@pytest.mark.parametrize("lean", ["0", "1"])
def test_passage_index_matches_full_scan(tmp_path: Path, monkeypatch, lean):
    if not save_features.passage_index_supported():
        pytest.skip("SQLite without contentless_delete")
    monkeypatch.setenv("TITAN_IO_LEAN_STORE", lean)
    scenes = make_scenes(7)
    monkeypatch.setenv("TITAN_IO_PASSAGE_INDEX", "1")
    indexed = SqliteSceneRepository(tmp_path / "indexed.db")
    indexed.append_scenes(scenes)
    monkeypatch.setenv("TITAN_IO_PASSAGE_INDEX", "0")
    scanned = SqliteSceneRepository(tmp_path / "scanned.db")
    scanned.append_scenes(scenes)
    with sqlite3.connect(tmp_path / "scanned.db") as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='scene_turns_fts'").fetchone()
    with sqlite3.connect(tmp_path / "indexed.db") as conn:
        assert save_features.passage_index_ready(conn)
    monkeypatch.setenv("TITAN_IO_PASSAGE_INDEX", "1")
    queries = ["silver boots price", "H&M tops", "H & M", "baked cookies", "shopping trip Paris",
               "where did I buy my tennis racket", "marathon running", "museum", "x"]
    for query in queries:
        for kwargs in ({}, {"limit": 20}, {"session_id": "s2"}, {"date_from": "2026-01-05", "date_to": "2026-01-12"}):
            a = search_source_passages(query, repository=indexed, source_agent="a", **kwargs)
            b = search_source_passages(query, repository=scanned, source_agent="a", **kwargs)
            assert a == b, (query, kwargs)


def test_passage_index_covers_existing_scenes_after_flag_changes(tmp_path: Path, monkeypatch):
    if not save_features.passage_index_supported():
        pytest.skip("SQLite without contentless_delete")
    db = tmp_path / "upgrade.db"
    repository = SqliteSceneRepository(db)
    scenes = make_scenes(7, count=4)
    monkeypatch.setenv("TITAN_IO_PASSAGE_INDEX", "0")
    repository.append_scenes(scenes[:1])
    monkeypatch.delenv("TITAN_IO_PASSAGE_INDEX")
    repository.append_scenes(scenes[1:2])
    with sqlite3.connect(db) as conn:
        assert save_features.passage_index_ready(conn)
        assert conn.execute("SELECT count(DISTINCT scene_id) FROM scene_turns").fetchone() == (2,)

    monkeypatch.setenv("TITAN_IO_PASSAGE_INDEX", "0")
    repository.append_scenes(scenes[2:3])
    scanned = search_source_passages("coffee", repository=repository, source_agent="a")
    assert scanned
    monkeypatch.delenv("TITAN_IO_PASSAGE_INDEX")
    with sqlite3.connect(db) as conn:
        assert not save_features.passage_index_ready(conn)
    assert search_source_passages("coffee", repository=repository, source_agent="a") == scanned
    repository.append_scenes(scenes[3:])
    with sqlite3.connect(db) as conn:
        assert save_features.passage_index_ready(conn)
        assert conn.execute("SELECT count(DISTINCT scene_id) FROM scene_turns").fetchone() == (4,)


def test_passage_index_rewrite_replaces_old_rows(tmp_path: Path):
    if not save_features.passage_index_supported():
        pytest.skip("SQLite without contentless_delete")
    conn = sqlite3.connect(tmp_path / "s.db")
    base = {"scene_id": "s1:scene:1", "session_id": "s1", "ts": "2026-01-01T00:00:00+00:00"}
    save_features.index_scene_turns(conn, [{**base, "messages": [
        {"role": "user", "content": "orchid release plan", "event_id": "u1"}]}])
    save_features.index_scene_turns(conn, [{**base, "messages": [
        {"role": "user", "content": "orchid release plan", "event_id": "u1"},
        {"role": "assistant", "content": "violet approval first", "event_id": "a1"}]}])
    assert conn.execute("SELECT COUNT(*) FROM scene_turns").fetchone()[0] == 2
    match = ("SELECT t.event_id FROM scene_turns_fts f JOIN scene_turns t ON t.rowid = f.rowid "
             "WHERE scene_turns_fts MATCH ?")
    assert conn.execute("SELECT COUNT(*) FROM scene_turns_fts WHERE scene_turns_fts MATCH 'orchid'").fetchone()[0] == 1
    assert [r[0] for r in conn.execute(match, ("violet",))] == ["a1"]
    conn.close()


def _plain_scene():
    events = [
        {"seq": 1, "session_id": "s1", "event_id": "u1", "event_type": "user_message",
         "payload": {"content": "I adopted a cat named Luna."}},
        {"seq": 2, "session_id": "s1", "event_id": "a1", "event_type": "assistant_message",
         "payload": {"content": "Congratulations on Luna!"}},
    ]
    return pipeline._build_scene_candidate(
        events[-1], 1, {"user_text": events[0]["payload"]["content"], "assistant_text": events[1]["payload"]["content"]},
        scene_events=events)


def test_unresolvable_ref_in_plain_exchange_gets_default_evidence():
    scene = _plain_scene()
    assert pipeline._scene_evidence_ref_map(scene) == {}
    default = pipeline._source_event_ids_for_memory({}, scene=scene, fallback_source_event_ids=None)
    assert default == ["u1", "a1"]
    assert pipeline._source_event_ids_for_memory(
        {"evidence_refs": ["E3"]}, scene=scene, fallback_source_event_ids=None) == default


def _memory_db(path, rows):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE memories (id TEXT PRIMARY KEY, session_id TEXT, scene_id TEXT, ts TEXT, "
                 "embedding_blob BLOB, embedding_dim INTEGER)")
    for memory_id, session, vec in rows:
        v = np.asarray(vec, dtype=np.float32)
        conn.execute("INSERT INTO memories VALUES (?, ?, ?, ?, ?, ?)",
                     (memory_id, session, f"{session}:scene:{memory_id}", "2026-01-02T00:00:00+00:00",
                      v.tobytes(), len(v)))
    conn.commit()
    conn.close()


def test_links_connect_other_sessions_only_and_render_related_lines(tmp_path: Path):
    db = tmp_path / "m.db"
    _memory_db(db, [("old-a", "s1", [1, 0, 0]), ("old-b", "s2", [0.9, 0.1, 0]), ("same", "s3", [1, 0, 0]),
                    ("far", "s4", [0, 0, 1]), ("new", "s3", [1, 0.05, 0]), ("other-model", "s4", [1, 0])])
    with sqlite3.connect(db) as conn:
        assert save_features.write_links(conn, ["new"]) == 4
        links = {(s, d) for s, d, _ in conn.execute("SELECT * FROM memory_links")}
    assert links == {("new", "old-a"), ("old-a", "new"), ("new", "old-b"), ("old-b", "new")}
    lines = save_features.related_lines(db, [{"id": "new", "scene_id": "s3:scene:new"}])
    assert [p["scene_id"] for p in lines[0]["pointers"]] == ["s1:scene:old-a", "s2:scene:old-b"]
    assert lines[0]["text"].startswith("   related to 1: s1:scene:old-a (2026-01-02)")
    assert save_features.related_lines(db, [{"id": "new", "scene_id": "s3:scene:new"},
                                            {"id": "old-a", "scene_id": "s1:scene:old-a"}])[0]["pointers"][0][
        "scene_id"] == "s2:scene:old-b"
    assert save_features.related_lines(db, [{"id": "new", "source_agent": "foreign"}], active_agent="local") == []


def test_larger_brief_is_opt_in_and_respects_local_budget(tmp_path: Path):
    env = {"TITAN_HOME": str(tmp_path)}
    assert RuntimeContext.from_environment(environ=env).settings["notes_max_chars"] == 700
    env["TITAN_IO_BRIEF_CAP_1000"] = "1"
    assert RuntimeContext.from_environment(environ=env).settings["notes_max_chars"] == 1000
    settings = tmp_path / "config" / "settings.yaml"
    settings.parent.mkdir()
    settings.write_text("notes_max_chars: 850\n", encoding="utf-8")
    assert RuntimeContext.from_environment(environ=env).settings["notes_max_chars"] == 850


def test_lean_store_records_layout_marker(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("TITAN_IO_LEAN_STORE", "1")
    SqliteSceneRepository(tmp_path / "lean.db")
    with sqlite3.connect(tmp_path / "lean.db") as conn:
        assert conn.execute("SELECT value FROM metadata WHERE key='layout'").fetchone() == ("lean-1",)
    monkeypatch.setenv("TITAN_IO_LEAN_STORE", "0")
    SqliteSceneRepository(tmp_path / "full.db")
    with sqlite3.connect(tmp_path / "full.db") as conn:
        assert conn.execute("SELECT value FROM metadata WHERE key='layout'").fetchone() is None
