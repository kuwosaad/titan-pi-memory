from tests.provenance_fixture import seed_and_append
import json
import unittest
import tempfile
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from unittest.mock import patch

from entrypoints import mcp_server


class MCPServerTests(unittest.IsolatedAsyncioTestCase):
    """The pre-cards contract. Under TITAN_MCP_READ_FORMAT=legacy every read
    tool must still satisfy these tests unchanged; card defaults are covered
    in tests/test_mcp_read_context.py."""

    def setUp(self):
        legacy = patch.dict(mcp_server.os.environ, {"TITAN_MCP_READ_FORMAT": "legacy"})
        legacy.start()
        self.addCleanup(legacy.stop)

    async def test_trace_text_limit_applies_after_credential_redaction(self):
        prefix = "a" * 11_950
        fixture = prefix + "\n-----BEGIN PRIVATE KEY-----\n" + "b" * 100 + "\n-----END PRIVATE KEY-----"
        with patch.object(mcp_server, "handle_trace_packet", return_value={}) as store:
            await mcp_server.store_trace_packet(goal=fixture, outcome="x" * 12_001, max_text_chars=12_000)
        packet = store.call_args.args[0]
        self.assertEqual(packet.goal, prefix + "\n[redacted]")
        self.assertEqual(packet.outcome, "x" * 12_000)

    async def test_query_memories_returns_scene_pointers_without_expanding_scenes(self):
        expected = {
            "count": 1,
            "memories": [
                {
                    "id": "m1",
                    "text": "Remember the bounded scene decision.",
                    "type": "decision",
                    "stream": "learnings",
                    "session_id": "s1",
                    "turn": 1,
                    "scene_id": "s1:scene:e-1",
                    "source_type": "user",
                    "source_reliability": 0.9,
                    "verification_status": "unverified",
                    "ts": "2026-07-12T00:00:00+00:00",
                    "source_event_ids": ["e-1"],
                    "provenance": {"user": "private source text"},
                    "raw_events": [{"event_id": "private"}],
                    "embedding": [0.1, 0.2],
                }
            ],
            "scenes": [],
            "scene_refs": [],
        }
        with patch.object(mcp_server, "retrieve_memory_brief", return_value=expected) as mock_retrieve:
            payload = await mcp_server.query_memories(query="bounded scene", limit=4, detail="full")

        self.assertEqual(payload["scenes"], [])
        self.assertEqual(payload["memories"][0]["scene_id"], "s1:scene:e-1")
        self.assertNotIn("provenance", payload["memories"][0])
        self.assertNotIn("raw_events", payload["memories"][0])
        self.assertNotIn("embedding", payload["memories"][0])
        mock_retrieve.assert_called_once_with(
            query="bounded scene",
            session_id=None,
            mode=None,
            limit=4,
            include_scenes=False,
            detail="full",
        )

    async def test_query_memories_defaults_to_compact_and_passes_brief_bounds(self):
        expected = {
            "count": 1,
            "brief": "A useful decision",
            "memories": [{"id": "m1", "scene_id": "scene-1", "source_agent": "pi"}],
            "scene_refs": [{"scene_id": "scene-1", "source_agent": "pi"}],
        }
        with patch.object(mcp_server, "retrieve_memory_brief", return_value=expected) as recall:
            payload = await mcp_server.query_memories(query="decision", max_items=3, max_chars=900)
        self.assertEqual(payload, expected)
        recall.assert_called_once_with(query="decision", session_id=None, mode=None, limit=20,
                                       include_scenes=False, detail="compact", max_items=3, max_chars=900)

    async def test_query_rejects_invalid_bounds_and_detail_before_search(self):
        with patch.object(mcp_server, "retrieve_memory_brief") as recall:
            for kwargs in ({"limit": 0}, {"limit": 101}, {"max_items": -1},
                           {"max_chars": 20001}, {"detail": "verbose"}):
                with self.subTest(kwargs=kwargs):
                    self.assertEqual((await mcp_server.query_memories(query="test", **kwargs))["status_code"], 400)
            recall.assert_not_called()

    async def test_compact_search_integrates_sqlite_retrieval_and_scene_pointers(self):
        from app.storage.memories import SqliteMemoryRepository

        with tempfile.TemporaryDirectory() as tmp_dir:
            repo = SqliteMemoryRepository(Path(tmp_dir) / "memories.db")
            seed_and_append(repo, [{
                "id": "s1:1:0", "text": "Use focused checks for retrieval changes.",
                "type": "decision", "stream": "learnings", "embedding": [1.0, 0.0],
                "ts": "2026-11-08T00:00:00+00:00", "session_id": "s1", "turn": 1,
                "scene_id": "scene-1", "source_event_ids": ["e1"],
                "source_type": "user", "source_reliability": 0.9,
                "verification_status": "unverified",
            }])
            with (
                patch("app.storage.memories.get_memory_repository", return_value=repo),
                patch("app.retrieval_pipeline.federated.get_federated_recall", side_effect=lambda active_agent: SimpleNamespace(sources=lambda sources: [active_agent])),
                patch("app.save_pipeline.pipeline.route_query", return_value={"use_memory": True, "mode": "both", "intent": "balanced"}),
                patch("app.save_pipeline.pipeline.get_scene_references", return_value=[]),
                patch("app.retrieval_pipeline.config.load_settings", return_value={
                    "retrieval_min_similarity": 0.1, "retrieval": {"min_reliability": 0},
                    "retrieval_selection": {"enabled": False},
                }),
                patch("app.retrieval_pipeline.retriever.embed", return_value=[np.array([1.0, 0.0])]),
                patch("app.patterns.retrieval.retrieve_accepted_patterns", return_value=[]),
            ):
                payload = await mcp_server.query_memories(query="focused checks", max_chars=500)

        self.assertIn("Use focused checks", payload["brief"], payload)
        self.assertEqual(payload["memories"][0]["id"], "s1:1:0")
        self.assertEqual(payload["memories"][0]["scene_id"], "scene-1")
        self.assertTrue(payload["memories"][0]["source_agent"])
        self.assertEqual(payload["scene_refs"][0]["scene_id"], "scene-1")
        self.assertNotIn("embedding", payload["memories"][0])
        self.assertNotIn("text", payload["memories"][0])

    async def test_compact_recent_uses_same_budgets_without_embedding(self):
        from app.storage.memories import SqliteMemoryRepository

        with tempfile.TemporaryDirectory() as tmp_dir:
            repo = SqliteMemoryRepository(Path(tmp_dir) / "recent.db")
            seed_and_append(repo, [
                {"id": f"s1:{i}:0", "text": f"Recent decision number {i}.",
                 "type": "decision", "stream": "learnings", "embedding": [1.0, 0.0],
                 "ts": f"2026-11-08T00:00:{i:02d}+00:00", "session_id": "s1", "turn": i,
                 "scene_id": f"scene-{i}", "source_type": "user", "source_reliability": 0.9}
                for i in range(8)
            ])
            with (
                patch("app.storage.memories.get_memory_repository", return_value=repo),
                patch("app.retrieval_pipeline.federated.get_federated_recall", side_effect=lambda active_agent: SimpleNamespace(sources=lambda sources: [active_agent])),
                patch("app.save_pipeline.pipeline.route_query", return_value={"use_memory": True, "mode": "both", "intent": "balanced"}),
                patch("app.save_pipeline.pipeline.load_settings", return_value={}),
                patch("app.save_pipeline.pipeline.get_scene_references", return_value=[]),
                patch("app.retrieval_pipeline.config.load_settings", return_value={"retrieval": {"min_reliability": 0}}),
                patch("app.retrieval_pipeline.retriever.embed") as embed,
            ):
                default = await mcp_server.query_memories()
                empty = await mcp_server.query_memories(query="")
                no_items = await mcp_server.query_memories(max_items=0)
                no_text = await mcp_server.query_memories(query="", max_chars=0)

        self.assertEqual(default, empty)
        self.assertEqual(len(default["memories"]), 6)
        self.assertLessEqual(len(default["brief"]), 700)
        self.assertEqual({(m["source_agent"], m["scene_id"]) for m in default["memories"]},
                         {(r["source_agent"], r["scene_id"]) for r in default["scene_refs"]})
        self.assertTrue(all(m.get("source_agent") and "text" not in m and "embedding" not in m
                            for m in default["memories"]))
        self.assertEqual(no_items["brief"], "")
        self.assertEqual(no_items["memories"], [])
        self.assertEqual(no_items["scene_refs"], [])
        self.assertEqual(no_text["brief"], "")
        self.assertLessEqual(len(no_text["memories"]), 6)
        self.assertEqual({(m["source_agent"], m["scene_id"]) for m in no_text["memories"]},
                         {(r["source_agent"], r["scene_id"]) for r in no_text["scene_refs"]})
        embed.assert_not_called()

    async def test_full_recent_query_keeps_existing_records(self):
        records = [{"id": "s1:1:0", "text": "Full recent text", "scene_id": "scene-1"}]
        with patch.object(mcp_server, "load_recent_memories", return_value=records), patch.object(
            mcp_server, "scene_references_from_memories", return_value=[]
        ):
            payload = await mcp_server.query_memories(detail="full")
        self.assertEqual(payload["memories"][0]["text"], "Full recent text")

    async def test_query_passes_zero_brief_limits(self):
        with patch.object(mcp_server, "retrieve_memory_brief", return_value={}) as recall:
            await mcp_server.query_memories(query="test", max_items=0, max_chars=0)
        self.assertEqual(recall.call_args.kwargs["max_items"], 0)
        self.assertEqual(recall.call_args.kwargs["max_chars"], 0)

    async def test_get_scene_context_delegates_to_core_helper(self):
        expected = {"scene": {"scene_id": "s1:scene:e-1"}}

        with patch.object(mcp_server, "build_scene_context", return_value=expected) as mock_build_scene_context:
            payload = await mcp_server.get_scene_context("s1:scene:e-1")

        self.assertEqual(payload, expected)
        mock_build_scene_context.assert_called_once_with("s1:scene:e-1")

    async def test_get_scene_context_returns_error_payloads_unchanged(self):
        expected = {"error": "scene not found", "scene_id": "missing-scene"}

        with patch.object(mcp_server, "build_scene_context", return_value=expected) as mock_build_scene_context:
            payload = await mcp_server.get_scene_context("missing-scene")

        self.assertEqual(payload, expected)
        mock_build_scene_context.assert_called_once_with("missing-scene")

    async def test_get_recent_memories_serializes_records(self):
        records = [
            {
                "id": "s1:1:0",
                "text": "remember this",
                "type": "decision",
                "stream": "rough",
                "session_id": "s1",
                "turn": 1,
                "scene_id": "scene-1",
                "source_type": "mixed",
                "source_reliability": 0.8,
                "verification_status": "unverified",
                "ts": "2026-06-11T00:00:00+00:00",
                "source_event_ids": ["e1"],
            }
        ]

        with patch.object(mcp_server, "load_recent_memories", return_value=records) as mock_recent:
            payload = await mcp_server.get_recent_memories(session_id="s1", limit=5)

        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["memories"][0]["id"], "s1:1:0")
        self.assertEqual(payload["memories"][0]["source_event_ids"], ["e1"])
        mock_recent.assert_called_once_with(limit=5, session_id="s1")

    async def test_recent_memories_rejects_unbounded_limit(self):
        with patch.object(mcp_server, "load_recent_memories") as recent:
            self.assertEqual((await mcp_server.get_recent_memories(limit=-1))["status_code"], 400)
            recent.assert_not_called()

    async def test_inspect_clusters_delegates_to_cluster_helper(self):
        expected = {"clusters": []}

        with patch.object(mcp_server, "inspect_memory_clusters", return_value=expected) as mock_inspect:
            payload = await mcp_server.inspect_clusters(session_id="s1", limit=100, cluster_id=2, detail_limit=7)

        self.assertEqual(payload, expected)
        mock_inspect.assert_called_once_with(session_id="s1", limit=100, cluster_id=2, detail_limit=7)

    async def test_analyze_clusters_delegates_to_cortex_helper(self):
        expected = {"summary": "ok"}

        with patch.object(mcp_server, "analyze_memory_clusters", return_value=expected) as mock_analyze:
            payload = await mcp_server.analyze_clusters(cluster_ids="1,2", session_id="s1", limit=100, question="why", detail_limit=4)

        self.assertEqual(payload, expected)
        mock_analyze.assert_called_once_with(cluster_ids="1,2", session_id="s1", limit=100, question="why", detail_limit=4)

    async def test_server_exports_codex_parity_tools(self):
        from tests.test_second_brain_mcp import MCPToolProfileTests

        process = MCPToolProfileTests().run_profile("full")
        self.assertEqual(process.returncode, 0, process.stderr)
        schemas = json.loads(process.stdout)
        names = set(schemas)

        self.assertGreaterEqual(
            names,
            {
                "get_recent_memories",
                "doctor",
                "inspect_clusters",
                "analyze_clusters",
                "patterns_status",
                "patterns_list",
                "pattern_get",
                "pattern_create",
                "pattern_accept",
                "pattern_reject",
                "patterns_evidence_packet",
                "patterns_mark_processed",
                "patterns_export_bundle",
                "patterns_import_bundle",
            },
        )

        self.assertEqual(schemas["analyze_clusters"]["properties"]["cluster_ids"]["type"], "string")
        self.assertEqual(schemas["pattern_create"]["properties"]["evidence_json"]["anyOf"][0]["type"], "string")
        self.assertNotIn("evidence", schemas["pattern_create"]["properties"])
        self.assertEqual(schemas["patterns_mark_processed"]["properties"]["memory_ids"]["type"], "string")
        self.assertEqual(schemas["patterns_export_bundle"]["properties"]["statuses"]["anyOf"][0]["type"], "string")
        self.assertEqual(schemas["patterns_import_bundle"]["properties"]["path"]["type"], "string")

    async def test_pattern_wrappers_delegate_to_api_functions(self):
        with patch.object(mcp_server.patterns_api, "get_pattern_status", return_value={"ok": True}) as mock_status, patch.object(
            mcp_server.patterns_api, "list_patterns", return_value={"count": 0, "patterns": []}
        ) as mock_list, patch.object(mcp_server.patterns_api, "get_pattern", return_value={"pattern": {"id": "p1"}}) as mock_get, patch.object(
            mcp_server.patterns_api, "accept_pattern", return_value={"pattern": {"status": "accepted"}}
        ) as mock_accept, patch.object(
            mcp_server.patterns_api, "reject_pattern", return_value={"pattern": {"status": "rejected"}}
        ) as mock_reject:
            self.assertEqual(await mcp_server.patterns_status(), {"ok": True})
            self.assertEqual(await mcp_server.patterns_list(status="candidate", scope="repo", limit=3), {"count": 0, "patterns": []})
            self.assertEqual(await mcp_server.pattern_get("p1"), {"pattern": {"id": "p1"}})
            self.assertEqual(await mcp_server.pattern_accept("p1"), {"pattern": {"status": "accepted"}})
            self.assertEqual(await mcp_server.pattern_reject("p1"), {"pattern": {"status": "rejected"}})

        mock_status.assert_called_once_with()
        mock_list.assert_called_once_with(status="candidate", scope="repo", limit=3)
        mock_get.assert_called_once_with("p1")
        mock_accept.assert_called_once_with("p1")
        mock_reject.assert_called_once_with("p1")

    async def test_pattern_create_builds_request(self):
        with patch.object(mcp_server.patterns_api, "create_pattern", return_value={"pattern": {"id": "p1"}}) as mock_create:
            payload = await mcp_server.pattern_create(
                title="Run focused tests",
                summary="A workflow pattern",
                recommended_behavior="Run pytest for changed modules.",
                trigger_terms="pytest",
                evidence_json=json.dumps([{"memory_id": "m1", "scene_id": "scene-1", "role": "support", "score": 0.9}]),
            )

        self.assertEqual(payload, {"pattern": {"id": "p1"}})
        req = mock_create.call_args.args[0]
        self.assertEqual(req.title, "Run focused tests")
        self.assertEqual(req.trigger_terms, ["pytest"])
        self.assertEqual(req.evidence[0].memory_id, "m1")

    async def test_pattern_evidence_and_mark_processed_build_requests(self):
        with patch.object(mcp_server.patterns_api, "get_evidence_packet", return_value={"memory_ids": ["m1"]}) as mock_packet, patch.object(
            mcp_server.patterns_api, "mark_processed", return_value={"marked_count": 1}
        ) as mock_mark:
            packet = await mcp_server.patterns_evidence_packet(batch_size=2, context_limit=10, session_id="s1", mode="adaptive", packet_type="contradiction")
            marked = await mcp_server.patterns_mark_processed(memory_ids="m1", pattern_ids="p1")

        self.assertEqual(packet, {"memory_ids": ["m1"]})
        self.assertEqual(marked, {"marked_count": 1})
        packet_req = mock_packet.call_args.args[0]
        mark_req = mock_mark.call_args.args[0]
        self.assertEqual(packet_req.batch_size, 2)
        self.assertEqual(packet_req.session_id, "s1")
        self.assertEqual(packet_req.mode, "adaptive")
        self.assertEqual(packet_req.packet_type, "contradiction")
        self.assertEqual(mark_req.memory_ids, ["m1"])
        self.assertEqual(mark_req.pattern_ids, ["p1"])

    async def test_patterns_export_bundle_delegates_to_bundle_api(self):
        expected = {"schema": "titan.pattern_bundle.v1", "patterns": [{"id": "p1"}], "evidence": [{"pattern_id": "p1"}]}

        with patch.object(mcp_server, "export_pattern_bundle", return_value=expected) as mock_export:
            payload = await mcp_server.patterns_export_bundle(include_candidates=True, statuses="accepted", scopes="repo", limit=25)

        self.assertEqual(payload, expected)
        mock_export.assert_called_once_with(
            statuses=["accepted", "candidate"],
            scopes=["repo"],
            include_memory_summaries=True,
            include_progress=True,
            limit=25,
        )

    async def test_patterns_export_bundle_writes_path_when_requested(self):
        bundle = {"schema": "titan.pattern_bundle.v1", "patterns": [{"id": "p1"}], "evidence": []}

        with tempfile.TemporaryDirectory() as tmp_dir:
            output_path = Path(tmp_dir) / "patterns.json"
            with patch.object(mcp_server, "export_pattern_bundle", return_value=bundle):
                payload = await mcp_server.patterns_export_bundle(path=str(output_path))

            written = json.loads(output_path.read_text(encoding="utf-8"))

        self.assertEqual(written, bundle)
        self.assertEqual(payload["patterns"], 1)
        self.assertEqual(payload["evidence"], 0)

    async def test_patterns_import_bundle_delegates_to_bundle_api(self):
        bundle = {"schema": "titan.pattern_bundle.v1", "patterns": [], "evidence": []}

        with tempfile.TemporaryDirectory() as tmp_dir:
            input_path = Path(tmp_dir) / "patterns.json"
            input_path.write_text(json.dumps(bundle), encoding="utf-8")
            with patch.object(mcp_server, "import_pattern_bundle", return_value={"imported_patterns": 0}) as mock_import:
                payload = await mcp_server.patterns_import_bundle(str(input_path), overwrite=True, mark_progress=False)

        self.assertEqual(payload, {"imported_patterns": 0})
        mock_import.assert_called_once_with(bundle, overwrite=True, import_progress=False)

    async def test_doctor_returns_stable_local_summary(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            agent_home = Path(tmp_dir) / "codex"
            trace_dir = agent_home / "traces"
            trace_dir.mkdir(parents=True)
            (trace_dir / "session.jsonl").write_text("{}\n", encoding="utf-8")

            with patch.object(mcp_server, "_current_titan_home", return_value=agent_home), patch.object(
                mcp_server, "get_memory_count", return_value=12
            ), patch.dict(mcp_server.os.environ, {"TITAN_AGENT_NAME": "codex", "TITAN_SPOOL_DIR": str(trace_dir)}, clear=False):
                payload = await mcp_server.doctor()

        self.assertEqual(payload["agent_name"], "codex")
        self.assertEqual(payload["memory_count"], 12)
        self.assertTrue(payload["recent_trace_files_exist"])
        self.assertTrue(payload["trace_dir_exists"])
        self.assertEqual(payload["trace_file_count"], 1)
        self.assertEqual(payload["agent_namespace"], str(agent_home))
        self.assertEqual(payload["mcp_tool_count"], 4)
        self.assertEqual(set(payload["mcp_tools"]), {"query_memories", "store_trace_packet", "get_scene_context", "doctor"})
        self.assertEqual(payload["auto_ingest"]["spool_dir"], str(trace_dir))
        self.assertTrue(payload["auto_ingest"]["starts_with_mcp_server"])
        self.assertTrue(payload["required_config_files"]["settings"])
        self.assertIn("provider_keys", payload)

    async def test_doctor_discovers_valid_agent_namespaces_and_reports_recall_sources(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            titan_root = Path(tmp_dir) / ".titan"
            agents_dir = titan_root / "agents"
            for agent in ("codex", "pi", "grok", "claude-code", "bad namespace", ".scratch"):
                (agents_dir / agent).mkdir(parents=True)
            agent_home = agents_dir / "codex"
            trace_dir = agent_home / "traces"
            trace_dir.mkdir(parents=True)

            counts = {"codex": 4, "pi": 8, "grok": 3, "claude-code": 0}
            with patch.object(mcp_server.Path, "home", return_value=Path(tmp_dir)), patch.object(
                mcp_server, "_current_titan_home", return_value=agent_home
            ), patch.object(
                mcp_server,
                "_count_agent_namespace_memories",
                side_effect=lambda agent, shared_home=None: counts.get(agent, 0),
            ), patch.object(
                mcp_server, "get_memory_count", return_value=4
            ), patch.object(mcp_server, "get_memory_repository"), patch.dict(
                mcp_server.os.environ,
                {
                    "TITAN_AGENT_NAME": "codex",
                    "TITAN_SPOOL_DIR": str(trace_dir),
                    "TITAN_SHARED_HOME": str(titan_root),
                },
                clear=False,
            ):
                payload = await mcp_server.doctor()

        self.assertEqual(payload["cross_agent_memory"]["discovered_agents"], ["claude-code", "codex", "grok", "pi"])
        self.assertEqual(
            payload["cross_agent_memory"]["other_agents_with_memories"],
            [{"agent": "grok", "memory_count": 3}, {"agent": "pi", "memory_count": 8}],
        )
        self.assertEqual(payload["active_write_workspace"]["agent"], "codex")
        self.assertEqual(payload["active_write_workspace"]["home"], str(agent_home))
        self.assertEqual(payload["default_recall"]["scope"], "federated")
        self.assertEqual(payload["default_recall"]["sources"], ["codex", "claude-code", "grok", "pi"])


if __name__ == "__main__":
    unittest.main()
