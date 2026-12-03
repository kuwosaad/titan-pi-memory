import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from app.storage.memories import SqliteMemoryRepository, create_memory_record
from app.storage.models import Scene, SceneMessage
from app.storage.repository import CandidateFilters
from app.storage.scenes import SqliteSceneRepository
from app.storage.verify import verify_store


def memory(scene_id="s", **extra):
    record = create_memory_record(session_id="session", turn=1, index=0, text="A fact",
                                  user_text="evidence", assistant_text="", scene_id=scene_id or "s",
                                  source_event_ids=["event"])
    record["scene_id"] = scene_id
    record.update(extra)
    return record


def scene():
    return Scene(scene_id="s", session_id="session", turn=1, kind="message_exchange",
                 source_event_ids=["event"], messages=[SceneMessage(role="user", content="evidence", event_id="event")],
                 extraction_user_text="evidence", extraction_assistant_text="", ts="2026-01-01T00:00:00Z").model_dump()


def test_verify_rejects_ungrounded_and_recall_hides_orphans(tmp_path):
    path = tmp_path / "store.db"
    repo = SqliteMemoryRepository(path)
    SqliteSceneRepository(path).append_scenes([scene()])
    row = memory()
    repo.append_memories([row])
    assert not verify_store(path)["failures"]
    with pytest.raises(ValueError, match="existing scene"):
        repo.append_memories([memory(None, id="missing:0")])
    with sqlite3.connect(path) as db:
        db.execute("UPDATE memories SET source_event_ids_json=?, provenance_user=?", (json.dumps(["not-in-scene"]), "made up"))
    reasons = {x["reason"] for x in verify_store(path)["failures"]}
    assert reasons == {"ungrounded_event", "ungrounded_quote"}
    with sqlite3.connect(path) as db:
        db.execute("DELETE FROM scenes")
    assert verify_store(path)["failures"][0]["reason"] == "orphan"
    filters = CandidateFilters(None, None, False, None, "both", 0)
    assert repo.query_candidates(filters) == []
    assert repo.get_recent_memories() == []
    assert repo.query_by_ids([row["id"]]) == {}


def test_legacy_migration_is_once_and_cli_readonly(tmp_path):
    home = tmp_path / "home"
    path = home / "out" / "memories" / "memory_store.db"
    path.parent.mkdir(parents=True)
    repo = SqliteMemoryRepository(path)
    SqliteSceneRepository(path).append_scenes([scene()])
    repo.append_memories([memory()])
    with sqlite3.connect(path) as db:
        db.execute("DELETE FROM metadata WHERE key='provenance_v1_migrated'")
        db.execute("DELETE FROM scenes")
    SqliteMemoryRepository(path)
    assert verify_store(path)["legacy_unprovable"] == 1
    SqliteSceneRepository(path).append_scenes([scene()])
    repo.append_memories([memory(id="later:0", text="Another fact")])
    with sqlite3.connect(path) as db:
        db.execute("DELETE FROM scenes")
        db.execute("UPDATE memories SET verification_status='legacy_unprovable'")
    SqliteMemoryRepository(path)
    assert verify_store(path)["failures"][0]["reason"] == "orphan"
    before = path.read_bytes()
    env = {**os.environ, "TITAN_HOME": str(home), "TITAN_BASE_DIR": str(home)}
    result = subprocess.run([sys.executable, "-m", "tools.cli.titan", "verify", "--json"],
                            cwd=Path(__file__).resolve().parents[1], env=env, capture_output=True, text=True)
    assert result.returncode == 1, result.stderr
    assert json.loads(result.stdout)["stores"][0]["failures"][0]["reason"] == "orphan"
    assert path.read_bytes() == before


def test_json_legacy_migration_and_new_write_enforcement(tmp_path):
    from app.storage.memories import JsonMemoryRepository

    path = tmp_path / "memories.json"
    old = memory(None, id="old:0")
    path.write_text(json.dumps([old]))
    repo = JsonMemoryRepository(path)
    repo.migrate_legacy_provenance()
    assert json.loads(path.read_text())[0]["verification_status"] == "legacy_unprovable"
    assert verify_store(path)["legacy_unprovable"] == 1
    with pytest.raises(ValueError, match="existing scene"):
        repo.append_memories([memory(None, id="new:0")])
    (tmp_path / "scenes.json").write_text(json.dumps([scene()]))
    repo.append_memories([memory()])
    recalled = repo.query_candidates(CandidateFilters(None, None, False, None, "both", 0))
    assert sorted(item["id"] for item in recalled) == ["old:0", "session:1:0"]
    assert not verify_store(path)["failures"]
    records = json.loads(path.read_text())
    records.append(memory(None, id="injected:0"))
    path.write_text(json.dumps(records))
    repo.migrate_legacy_provenance()
    assert verify_store(path)["failures"][0]["reason"] == "orphan"
    assert "injected:0" not in {item["id"] for item in repo.load_all_memories()}


def test_legacy_orphans_stay_recallable_but_new_orphans_do_not(tmp_path):
    path = tmp_path / "store.db"
    repo = SqliteMemoryRepository(path)
    SqliteSceneRepository(path).append_scenes([scene()])
    repo.append_memories([memory()])
    with sqlite3.connect(path) as db:
        db.execute("DELETE FROM metadata WHERE key='provenance_v1_migrated'")
        db.execute("DELETE FROM scenes")
    repo = SqliteMemoryRepository(path)
    legacy_id = memory()["id"]
    assert [item["id"] for item in repo.get_recent_memories()] == [legacy_id]
    assert repo.get_memory_count() == 1
    assert set(repo.query_by_ids([legacy_id])) == {legacy_id}
    assert repo.load_all_memories()[0]["verification_status"] == "legacy_unprovable"
    assert len(repo.query_candidates(CandidateFilters(None, None, False, None, "both", 0))) == 1
    with sqlite3.connect(path) as db:
        db.execute("UPDATE memories SET id='injected:0' WHERE id=?", (legacy_id,))
    assert repo.get_recent_memories() == []
    assert SqliteMemoryRepository(path, initialize=False).get_memory_count() == 0


def test_direct_pipeline_persists_scene_before_memory(tmp_path, monkeypatch):
    from app.save_pipeline import pipeline

    path = tmp_path / "store.db"
    repo = SqliteMemoryRepository(path)
    scenes = SqliteSceneRepository(path)
    monkeypatch.setattr("app.storage.memories.get_memory_repository", lambda: repo)
    monkeypatch.setattr(pipeline, "append_scene", lambda value: scenes.append_scenes([value.model_dump()]))
    monkeypatch.setattr(pipeline, "get_extraction_adapter", lambda: object())
    monkeypatch.setattr(pipeline, "extract_atomic_memories", lambda *_: [{"text": "A stored fact"}])
    monkeypatch.setattr(pipeline, "assess_memory_worthiness", lambda *_: {"should_extract": True})
    monkeypatch.setattr(pipeline, "embed", lambda _: [])
    monkeypatch.setattr("app.save_pipeline.extraction.comparison.correction_candidates", lambda *_: [])
    records = pipeline.run_memory_pipeline("session", 1, "I like ceramics", "Noted")
    assert len(records) == 1
    assert scenes.get_scene(records[0]["scene_id"]) is not None
    assert verify_store(path)["failures"] == []


def test_recent_buffer_refuses_missing_scenes(tmp_path, monkeypatch):
    from app.retrieval_pipeline.federated import FederatedRecall
    from app.save_pipeline import dedup_buffer

    path = tmp_path / "store.db"
    repo = SqliteMemoryRepository(path)
    scenes = SqliteSceneRepository(path)
    scenes.append_scenes([scene()])
    monkeypatch.setattr(dedup_buffer, "peek_dedup_buffer", lambda **_: [memory(), memory(None, id="bad:0")])
    recall = FederatedRecall(active_agent="active", memory_repositories={"active": repo},
                             scene_repositories={"active": scenes}, include_active_buffer=True)
    records = recall.get_recent_memories(sources=["active"])
    assert [record["id"] for record in records] == [memory()["id"]]


def test_direct_save_resolves_supplied_event_ids_from_ledger(tmp_path, monkeypatch):
    from app.save_pipeline import pipeline
    from app.storage.traces import append_event

    monkeypatch.setenv("TITAN_HOME", str(tmp_path))
    monkeypatch.setenv("TITAN_BASE_DIR", str(tmp_path))
    path = tmp_path / "store.db"
    repo = SqliteMemoryRepository(path)
    scenes = SqliteSceneRepository(path)
    monkeypatch.setattr("app.storage.memories.get_memory_repository", lambda: repo)
    monkeypatch.setattr(pipeline, "append_scene", lambda value: scenes.append_scenes([value.model_dump()]))
    monkeypatch.setattr(pipeline, "get_extraction_adapter", lambda: object())
    monkeypatch.setattr(pipeline, "extract_atomic_memories", lambda *_: [{"text": "A stored fact"}])
    monkeypatch.setattr(pipeline, "assess_memory_worthiness", lambda *_: {"should_extract": True})
    monkeypatch.setattr(pipeline, "embed", lambda _: [])
    monkeypatch.setattr("app.save_pipeline.extraction.comparison.correction_candidates", lambda *_: [])
    for event_id, event_type, content in [("u", "user_message", "I like ceramics"), ("a", "assistant_message", "Noted")]:
        assert append_event({"session_id": "session", "event_id": event_id,
                             "event_type": event_type, "payload": {"content": content}})[0] == "ingested"
    records = pipeline.run_memory_pipeline("session", 1, "I like ceramics", "Noted", source_event_ids=["u", "a"])
    assert records[0]["source_event_ids"] == ["u", "a"]
    assert verify_store(path)["failures"] == []
    with pytest.raises(ValueError, match="session ledger"):
        pipeline.run_memory_pipeline("session", 2, "I like ceramics", "Noted", source_event_ids=["fake"])
    with pytest.raises(ValueError, match="text must appear"):
        pipeline.run_memory_pipeline("session", 3, "Fabricated", "Noted", source_event_ids=["u", "a"])


def test_migrates_96_old_orphans_once_and_rejects_later_orphan(tmp_path):
    path = tmp_path / "store.db"
    repo = SqliteMemoryRepository(path)
    SqliteSceneRepository(path).append_scenes([scene()])
    repo.append_memories([memory(id=f"old:{i}", text=f"Old fact {i}") for i in range(96)])
    with sqlite3.connect(path) as db:
        db.execute("DELETE FROM scenes")
        db.execute("UPDATE memories SET scene_id=NULL WHERE id='old:0'")
        db.execute("DELETE FROM metadata WHERE key='provenance_v1_migrated'")
    SqliteMemoryRepository(path)
    report = verify_store(path)
    assert (report["checked"], report["legacy_unprovable"], report["failures"]) == (96, 96, [])
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM memories WHERE verification_status='legacy_unprovable'").fetchone()[0] == 96
    SqliteSceneRepository(path).append_scenes([scene()])
    repo.append_memories([memory(id="new:0", text="New fact")])
    with sqlite3.connect(path) as db:
        db.execute("DELETE FROM scenes")
        db.execute("UPDATE memories SET verification_status='legacy_unprovable' WHERE id='new:0'")
    SqliteMemoryRepository(path)
    report = verify_store(path)
    assert report["legacy_unprovable"] == 96
    assert report["failures"] == [{"id": "new:0", "reason": "orphan"}]


def test_verify_all_includes_shared_and_skips_empty_namespaces(tmp_path):
    home = tmp_path / "home"
    shared = home / "out" / "memories" / "memory_store.db"
    agent = home / "agents" / "codex" / "out" / "memories" / "memory_store.db"
    SqliteMemoryRepository(shared)
    SqliteMemoryRepository(agent)
    (home / "agents" / "empty").mkdir()
    env = {**os.environ, "TITAN_HOME": str(home), "TITAN_BASE_DIR": str(home)}
    result = subprocess.run([sys.executable, "-m", "tools.cli.titan", "verify", "--all", "--json"],
                            cwd=Path(__file__).resolve().parents[1], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert {store["agent"] for store in json.loads(result.stdout)["stores"]} == {"shared", "codex"}


def test_verify_wal_reads_committed_data_and_never_creates_missing_shm(tmp_path):
    path = tmp_path / "store.db"
    repo = SqliteMemoryRepository(path)
    SqliteSceneRepository(path).append_scenes([scene()])
    repo.append_memories([memory()])
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        db.execute("UPDATE memories SET provenance_user='fabricated'")
        db.commit()
        wal, shm = Path(str(path) + "-wal"), Path(str(path) + "-shm")
        assert wal.exists() and shm.exists()
        assert verify_store(path)["failures"] == [{"id": memory()["id"], "reason": "ungrounded_quote"}]

    # Keep the first connection's valid WAL/SHM pair intact. Windows locks
    # the SHM file while SQLite uses it, so construct the missing pair separately.
    orphan = tmp_path / "missing-shm.db"
    orphan.touch()
    Path(str(orphan) + "-wal").touch()
    assert "shared-memory file" in verify_store(orphan)["error"]
    assert not Path(str(orphan) + "-shm").exists()


def test_forged_extraction_projection_does_not_count_as_source_quote(tmp_path):
    path = tmp_path / "store.db"
    repo = SqliteMemoryRepository(path)
    SqliteSceneRepository(path).append_scenes([scene()])
    repo.append_memories([memory()])
    with sqlite3.connect(path) as db:
        db.execute("UPDATE memories SET provenance_user='invented'")
        db.execute("UPDATE scenes SET extraction_user_text='invented'")
    assert verify_store(path)["failures"] == [{"id": memory()["id"], "reason": "ungrounded_quote"}]


def test_event_ids_must_match_raw_events_when_present(tmp_path):
    path = tmp_path / "store.db"
    repo = SqliteMemoryRepository(path)
    evidence = scene()
    evidence["raw_events"] = [{"event_id": "different"}]
    SqliteSceneRepository(path).append_scenes([evidence])
    repo.append_memories([memory()])
    assert verify_store(path)["failures"] == [{"id": memory()["id"], "reason": "ungrounded_event"}]


def test_verify_accepts_scene_projection_with_labels_and_tool_evidence(tmp_path):
    from app.save_pipeline.pipeline import _build_scene_extraction_projection
    from app.storage.models import SceneMessage

    messages = [SceneMessage(role="user", content="I prefer SQLite.", event_id="u"),
                SceneMessage(role="assistant", content="I will use SQLite.", event_id="a")]
    events = [{"seq": 1, "event_id": "u", "event_type": "user_message", "payload": {"content": messages[0].content}},
              {"seq": 2, "event_id": "a", "event_type": "assistant_message", "payload": {"content": messages[1].content}},
              {"seq": 3, "event_id": "t", "event_type": "tool_call", "payload": {"name": "check", "summary": "SQLite is installed."}}]
    tool_calls = [{"name": "check", "summary": "SQLite is installed.", "event_id": "t"}]
    user_text, assistant_text = _build_scene_extraction_projection(messages, tool_calls, events)
    path = tmp_path / "store.db"
    repo = SqliteMemoryRepository(path)
    evidence = {"scene_id": "s", "session_id": "session", "turn": 1, "kind": "message_exchange",
                "ts": "2026-01-01T00:00:00Z", "source_event_ids": ["u", "a", "t"], "raw_events": events,
                "messages": [m.model_dump() for m in messages], "tool_calls": tool_calls,
                "extraction_user_text": user_text, "extraction_assistant_text": assistant_text}
    SqliteSceneRepository(path).append_scenes([evidence])
    record = create_memory_record("session", 1, 0, "SQLite preference", user_text, assistant_text,
                                  scene_id="s", source_event_ids=["u", "t"])
    repo.append_memories([record])
    assert verify_store(path)["failures"] == []


def test_verify_without_wal_does_not_create_sidecars(tmp_path):
    path = tmp_path / "store.db"
    repo = SqliteMemoryRepository(path)
    SqliteSceneRepository(path).append_scenes([scene()])
    repo.append_memories([memory()])
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    wal, shm = Path(str(path) + "-wal"), Path(str(path) + "-shm")
    assert not wal.exists() and not shm.exists()
    assert verify_store(path)["failures"] == []
    assert not wal.exists() and not shm.exists()


def test_cli_resolves_namespaces_independently_of_active_custom_db(tmp_path):
    home = tmp_path / "shared"
    shared = home / "out/memories/memory_store.db"
    codex = home / "agents/codex/out/memories/memory_store.db"
    pi_json = home / "agents/pi/out/memories/memories.json"
    custom = tmp_path / "custom.db"
    for path in (shared, codex, custom):
        SqliteMemoryRepository(path)
    pi_json.parent.mkdir(parents=True)
    pi_json.write_text("[]")
    env = {**os.environ, "TITAN_HOME": str(home), "TITAN_BASE_DIR": str(home),
           "TITAN_MEMORY_DB_PATH": str(custom)}
    env.pop("TITAN_AGENT_NAME", None)

    def run(*args):
        result = subprocess.run([sys.executable, "-m", "tools.cli.titan", "verify", *args, "--json"],
                                cwd=Path(__file__).resolve().parents[1], env=env, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr + result.stdout
        return json.loads(result.stdout)["stores"]

    stores = run("--all")
    assert {Path(item["path"]) for item in stores} == {shared, codex, pi_json, custom}
    assert len(stores) == 4
    assert [Path(item["path"]) for item in run("--agent", "codex")] == [codex]
    assert [Path(item["path"]) for item in run("--agent", "pi")] == [pi_json]
    env["TITAN_HOME"] = str(home / "agents/codex")
    env["TITAN_BASE_DIR"] = env["TITAN_HOME"]
    env["TITAN_AGENT_NAME"] = "codex"
    assert [Path(item["path"]) for item in run("--agent", "codex")] == [custom]
    assert [Path(item["path"]) for item in run("--agent", "pi")] == [pi_json]
    assert {Path(item["path"]) for item in run("--all")} == {shared, codex, pi_json, custom}


def test_sqlite_counts_exclude_orphans_like_json(tmp_path):
    from app.storage.memories import JsonMemoryRepository
    sqlite_path = tmp_path / "store.db"
    repo = SqliteMemoryRepository(sqlite_path)
    SqliteSceneRepository(sqlite_path).append_scenes([scene()])
    good = memory(id="good:0", session_id="good-session")
    bad = memory(id="bad:0", session_id="bad-session", text="Different fact")
    repo.append_memories([good, bad])
    with sqlite3.connect(sqlite_path) as db:
        db.execute("UPDATE memories SET scene_id='missing' WHERE id='bad:0'")
    bad["scene_id"] = "missing"
    (tmp_path / "memories.json").write_text(json.dumps([good]))
    (tmp_path / "scenes.json").write_text(json.dumps([scene()]))
    json_repo = JsonMemoryRepository(tmp_path / "memories.json")
    json_repo.migrate_legacy_provenance()
    (tmp_path / "memories.json").write_text(json.dumps([good, bad]))
    assert repo.get_memory_count() == json_repo.get_memory_count() == 1
    assert repo.get_memory_count("bad-session") == json_repo.get_memory_count("bad-session") == 0
    assert repo.list_memory_session_ids() == json_repo.list_memory_session_ids() == ["good-session"]


def test_quote_must_match_raw_message_not_altered_projection(tmp_path):
    path = tmp_path / "store.db"
    repo = SqliteMemoryRepository(path)
    evidence = scene()
    evidence["raw_events"] = [{"event_id": "event", "event_type": "user_message",
                               "seq": 1, "payload": {"content": "Original evidence"}}]
    SqliteSceneRepository(path).append_scenes([evidence])
    repo.append_memories([memory()])
    with sqlite3.connect(path) as db:
        db.execute("UPDATE memories SET provenance_user='forged', correction_evidence='forged'")
        db.execute("UPDATE scenes SET extraction_user_text='forged', messages_json=?",
                   (json.dumps([{"role": "user", "content": "forged", "event_id": "event"}]),))
    failures = verify_store(path)["failures"]
    assert failures and all(item["reason"] == "ungrounded_quote" for item in failures)


def test_verify_reconstructs_real_trace_packet_prompt(tmp_path):
    from app.save_pipeline.pipeline import _build_event_prompt, _build_scene_candidate

    event = {"session_id": "session", "event_id": "trace", "event_type": "trace_packet", "seq": 1,
             "ts": "2026-01-01T00:00:00Z", "payload": {"goal": "Use SQLite", "outcome": "Set up SQLite", "tool_calls": []}}
    prompt = _build_event_prompt(event)
    evidence = _build_scene_candidate(event, 1, prompt)
    path = tmp_path / "store.db"
    repo = SqliteMemoryRepository(path)
    SqliteSceneRepository(path).append_scenes([evidence.model_dump()])
    record = create_memory_record("session", 1, 0, "SQLite setup", evidence.extraction_user_text,
                                  evidence.extraction_assistant_text, scene_id=evidence.scene_id,
                                  source_event_ids=["trace"])
    repo.append_memories([record])
    assert verify_store(path)["failures"] == []


def test_old_partial_scene_without_raw_text_keeps_message_evidence(tmp_path):
    path = tmp_path / "store.db"
    repo = SqliteMemoryRepository(path)
    evidence = scene()
    evidence["raw_events"] = [{"event_id": "event"}]
    SqliteSceneRepository(path).append_scenes([evidence])
    repo.append_memories([memory()])
    assert verify_store(path)["failures"] == []


def test_forged_message_with_unknown_event_cannot_bypass_raw_evidence(tmp_path):
    path = tmp_path / "store.db"
    repo = SqliteMemoryRepository(path)
    evidence = scene()
    evidence["raw_events"] = [{"event_id": "event", "event_type": "user_message",
                               "seq": 1, "payload": {"content": "Original evidence"}}]
    evidence["messages"] = [{"role": "user", "event_id": "invented", "content": "forged"}]
    evidence["extraction_user_text"] = "forged"
    SqliteSceneRepository(path).append_scenes([evidence])
    record = memory()
    record["provenance"]["user"] = "forged"
    repo.append_memories([record])
    assert any(item["reason"] == "ungrounded_quote" for item in verify_store(path)["failures"])


def test_cli_no_flags_uses_default_agent_or_explicit_active_base(tmp_path):
    home = tmp_path / "user"
    shared = home / ".titan/out/memories/memory_store.db"
    opencode = home / ".titan/agents/opencode/out/memories/memory_store.db"
    custom_base = tmp_path / "active"
    custom = custom_base / "out/memories/memory_store.db"
    for path in (shared, opencode, custom):
        SqliteMemoryRepository(path)
    env = {key: value for key, value in os.environ.items() if not key.startswith("TITAN_")}
    env["HOME"] = env["USERPROFILE"] = str(home)

    def run():
        result = subprocess.run([sys.executable, "-m", "tools.cli.titan", "verify", "--json"],
                                cwd=Path(__file__).resolve().parents[1], env=env, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr + result.stdout
        return [Path(item["path"]) for item in json.loads(result.stdout)["stores"]]

    assert run() == [opencode]
    env["TITAN_HOME"] = str(home / ".titan")
    env["TITAN_BASE_DIR"] = env["TITAN_HOME"]
    assert run() == [opencode]
    env["TITAN_BASE_DIR"] = str(custom_base)
    assert run() == [custom]


def test_codex_recovery_joined_messages_are_grounded_in_raw_events(tmp_path):
    path = tmp_path / "store.db"
    repo = SqliteMemoryRepository(path)
    events = [{"event_id": event_id, "event_type": f"{role}_message", "seq": seq,
               "payload": {"content": content}}
              for seq, event_id, role, content in [(1, "u1", "user", "First request"),
                                                    (2, "u2", "user", "Second request"),
                                                    (3, "a1", "assistant", "Done")]]
    evidence = {"scene_id": "s", "session_id": "session", "turn": 1, "kind": "message_exchange",
                "ts": "2026-01-01T00:00:00Z", "source_event_ids": ["u1", "u2", "a1"],
                "raw_events": events,
                "messages": [{"event_id": item["event_id"], "role": item["event_type"].split("_")[0],
                              "content": item["payload"]["content"]} for item in events],
                "extraction_user_text": "First request\n\nSecond request", "extraction_assistant_text": "Done"}
    SqliteSceneRepository(path).append_scenes([evidence])
    record = create_memory_record("session", 1, 0, "A fact", evidence["extraction_user_text"], "Done",
                                  scene_id="s", source_event_ids=["u1", "u2", "a1"])
    repo.append_memories([record])
    assert verify_store(path)["failures"] == []
    with sqlite3.connect(path) as db:
        db.execute("UPDATE scenes SET extraction_user_text='First request\n\nFabricated', messages_json=?",
                   (json.dumps([{**item, "content": "Fabricated"} if item["event_id"] == "u2" else item
                                for item in evidence["messages"]]),))
        db.execute("UPDATE memories SET provenance_user='First request\n\nFabricated'")
    assert any(item["reason"] == "ungrounded_quote" for item in verify_store(path)["failures"])


def test_migration_rerun_after_partial_snapshot_is_safe(tmp_path):
    # A second process that saw the flag missing must not crash on rows the
    # first process already snapshotted.
    path = tmp_path / "store.db"
    repo = SqliteMemoryRepository(path)
    SqliteSceneRepository(path).append_scenes([scene()])
    repo.append_memories([memory()])
    with sqlite3.connect(path) as db:
        db.execute("DELETE FROM scenes")
        db.execute("DELETE FROM metadata WHERE key='provenance_v1_migrated'")
    SqliteMemoryRepository(path)
    with sqlite3.connect(path) as db:
        db.execute("DELETE FROM metadata WHERE key='provenance_v1_migrated'")
    SqliteMemoryRepository(path)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM provenance_legacy_orphans").fetchone()[0] == 1


def test_unmigrated_json_store_read_by_federation_keeps_legacy_rows(tmp_path):
    from app.storage.memories import JsonMemoryRepository

    path = tmp_path / "memories.json"
    path.write_text(json.dumps([memory(None, id="old:0")]))
    assert [item["id"] for item in JsonMemoryRepository(path).load_all_memories()] == ["old:0"]
    assert not path.with_name(path.name + ".provenance-v1.json").exists()


def test_verify_reads_rollback_journal_store_with_locks(tmp_path):
    from app.storage import verify

    path = tmp_path / "store.db"
    SqliteMemoryRepository(path)
    assert not verify._wal_mode(path)
    assert verify_store(path)["failures"] == []
    assert sorted(p.name for p in tmp_path.iterdir()) == ["store.db"]
