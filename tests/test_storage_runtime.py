from app.storage import memories, scenes, traces


def test_storage_writes_follow_active_agent_and_module_clocks(tmp_path, monkeypatch):
    def select_agent(backend):
        agent_home = tmp_path / "agents" / backend
        monkeypatch.setenv("TITAN_AGENT_NAME", backend)
        monkeypatch.setenv("TITAN_HOME", str(agent_home))
        monkeypatch.setenv("TITAN_BASE_DIR", str(agent_home))
        monkeypatch.setenv("TITAN_SPOOL_DIR", str(agent_home / "traces"))
        monkeypatch.setenv("TITAN_MEMORY_BACKEND", backend)
        monkeypatch.setenv("TITAN_MEMORY_DB_PATH", str(agent_home / "custom.db"))

    memory_time = "2026-10-01T00:00:01+00:00"
    scene_time = "2026-10-01T00:00:02+00:00"
    trace_time = "2026-10-01T00:00:03+00:00"
    monkeypatch.setattr(memories, "now_iso", lambda: memory_time)
    monkeypatch.setattr(scenes, "now_iso", lambda: scene_time)
    monkeypatch.setattr(traces, "now_iso", lambda: trace_time)

    for backend in ("json", "sqlite"):
        select_agent(backend)
        scenes.append_scene({
            "scene_id": "scene", "session_id": "session", "turn": 1,
            "extraction_user_text": backend,
        })
        record = memories.create_memory_record("session", 1, 0, backend, backend, "", "scene")
        memories.append_memories([record])
        traces.append_trace({"agent": backend})

    for backend in ("json", "sqlite"):
        select_agent(backend)
        scene = scenes.get_scene("scene")
        assert (scene.extraction_user_text, scene.ts) == (backend, scene_time)
        memory, = memories.get_memories_for_session("session")
        assert (memory.text, memory.ts) == (backend, memory_time)
        assert traces.load_traces() == [{"agent": backend, "ts": trace_time}]

    assert (tmp_path / "agents" / "sqlite" / "custom.db").is_file()
    assert (tmp_path / "agents" / "json" / "out" / "memories" / "memories.json").is_file()
