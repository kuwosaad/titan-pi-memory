"""Context-footprint contracts for the MCP read tools: cards, scenes, session
dedup, the soft budget note, schema determinism, and read caching."""
from tests.provenance_fixture import seed_and_append

import asyncio
import dataclasses
import json
import os
import site
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Optional
from unittest.mock import patch

import numpy as np
import pytest

from app.embedding import embedder
from app.retrieval_pipeline.cards import render_cards
from app.runtime.read_cache import get_read_cache
from app.runtime.read_session import ReadSession, build_read_session, get_read_session
from entrypoints import mcp_server

ROOT = Path(__file__).resolve().parents[1]
AGENT = mcp_server._RUNTIME_CONTEXT.agent_name


@pytest.fixture(autouse=True)
def _use_cards(monkeypatch):
    monkeypatch.setenv("TITAN_MCP_READ_FORMAT", "cards")


def _card(index: int, text: str = "", **extra) -> dict:
    return {
        "id": f"s1:{index}:0",
        "source_agent": AGENT,
        "scene_id": f"s1:scene:e-{index}",
        "ts": f"2026-07-{index % 28 + 1:02d}T00:00:00+00:00",
        "stream": "learnings",
        "type": "decision",
        "text": text or f"Decision number {index} about the storage layer.",
        **extra,
    }


def _is_subsequence(needle, haystack) -> bool:
    remaining = iter(haystack)
    return all(item in remaining for item in needle)


def _cards_result(cards):
    return {"cards": list(cards), "pattern_brief": "", "pattern_refs": []}


def _scene(index: int, content: str = "") -> dict:
    return {
        "scene_id": f"s1:scene:e-{index}",
        "session_id": "s1",
        "scene_seq": index,
        "ts": f"2026-07-12T10:{index:02d}:00+00:00",
        "kind": "message_exchange",
        "evidence_status": "complete",
        "messages": [
            {"role": "user", "content": content or f"Question {index} about SQLite."},
            {"role": "assistant", "content": f"Answer {index}.", "event_id": f"e-{index}"},
        ],
    }


class CompactCardTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_renders_the_whole_selection_as_two_line_cards(self):
        cards = [_card(i) for i in range(8)]
        with patch.object(mcp_server, "retrieve_memory_brief", return_value=_cards_result(cards)) as recall:
            payload = await mcp_server.query_memories(query="storage")

        # Same candidate pool as legacy; the selection itself is bounded by
        # the legacy brief, so no extra budget trims it by default.
        self.assertEqual(recall.call_args.kwargs["limit"], 20)
        self.assertEqual(recall.call_args.kwargs["detail"], "cards")
        self.assertNotIn("max_items", recall.call_args.kwargs)
        self.assertNotIn("max_chars", recall.call_args.kwargs)
        self.assertEqual(set(payload), {"count", "brief"})
        self.assertEqual(payload["count"], 8)
        lines = payload["brief"].splitlines()
        self.assertEqual(len(lines), 16)
        for number, (head, pointer) in enumerate(zip(lines[::2], lines[1::2]), start=1):
            self.assertTrue(head.startswith(f"{number}. [2026-07-"), head)
            self.assertIn("learnings/decision] Decision number", head)
            self.assertTrue(pointer.startswith("   id=s1:"), pointer)
            self.assertIn(" scene=s1:scene:e-", pointer)

    async def test_max_items_and_max_chars_bound_the_cards(self):
        cards = [_card(i, "x" * 400) for i in range(10)]
        with patch.object(mcp_server, "retrieve_memory_brief", return_value=_cards_result(cards)):
            two = await mcp_server.query_memories(query="storage", max_items=2, force_full=True)
            small = await mcp_server.query_memories(query="storage", max_chars=600, force_full=True)
            none = await mcp_server.query_memories(query="storage", max_chars=0, force_full=True)

        self.assertEqual(two["count"], 2)
        self.assertEqual(len(two["brief"].splitlines()), 4)
        self.assertLessEqual(len(small["brief"]), 600)
        self.assertEqual(small["count"], 1)
        self.assertEqual(len(small["brief"].splitlines()), 2)
        self.assertEqual(none, {"count": 0, "brief": ""})

    async def test_related_scene_lines_fit_the_card_rendering_budget(self):
        cards = [_card(1, "long " * 100), _card(2)]
        related = "   related to 2: s2:scene:linked (2026-07-14)"
        result = {**_cards_result(cards), "related_lines": [{"card": 2, "text": related}]}
        with patch.object(mcp_server, "retrieve_memory_brief", return_value=result):
            full = await mcp_server.query_memories(query="storage", force_full=True)
            small = await mcp_server.query_memories(query="storage", max_chars=200, force_full=True)
        self.assertIn(related, full["brief"])
        self.assertEqual(small["count"], 1)
        self.assertIn("1. ", small["brief"])
        self.assertNotIn("related to", small["brief"])
        self.assertLessEqual(len(small["brief"]), 200)

    async def test_memories_are_whole_passages_clipped_and_foreign_sources_named(self):
        fact = "f" * 600
        passage = {"source_agent": AGENT, "scene_id": "s1:scene:e-9", "result_kind": "source_passage",
                   "role": "assistant", "text": "p" * 500, "source_event_ids": ["e-9"]}
        cards = [_card(1, fact, source_agent="pi"), passage, _card(2, "word " * 200)]
        with patch.object(mcp_server, "retrieve_memory_brief", return_value=_cards_result(cards)):
            payload = await mcp_server.query_memories(query="storage", max_chars=5000)
        lines = payload["brief"].splitlines()
        self.assertTrue(lines[0].endswith(fact))
        self.assertIn("agent=pi", lines[1])
        self.assertTrue(lines[2].endswith("…"))
        self.assertLess(len(lines[2]), 360)
        self.assertTrue(lines[4].endswith("…"))

    async def test_full_detail_still_returns_public_records(self):
        records = {"count": 1, "memories": [{**_card(1), "embedding": [0.1]}], "scenes": [], "scene_refs": []}
        with patch.object(mcp_server, "retrieve_memory_brief", return_value=records) as recall:
            payload = await mcp_server.query_memories(query="storage", detail="full")
        self.assertEqual(recall.call_args.kwargs["detail"], "full")
        self.assertEqual(payload["memories"][0]["text"], _card(1)["text"])
        self.assertNotIn("embedding", payload["memories"][0])


class SceneContextTests(unittest.IsolatedAsyncioTestCase):
    def _session_scenes(self):
        return [SimpleNamespace(model_dump=lambda scene=_scene(i): dict(scene)) for i in range(1, 6)]

    async def test_neighbors_default_to_zero_and_are_opt_in_headers(self):
        with patch.object(mcp_server, "build_scene_context", return_value={"scene": _scene(3)}), patch(
            "app.save_pipeline.pipeline.get_session_scenes", return_value=self._session_scenes()
        ) as session_scenes:
            plain = await mcp_server.get_scene_context("s1:scene:e-3")
            session_scenes.assert_not_called()
            widened = await mcp_server.get_scene_context("s1:scene:e-3", neighbors=1)

        self.assertEqual(set(plain), {"scene"})
        self.assertIn("user: Question 3 about SQLite.", plain["scene"])
        self.assertEqual(widened["neighbors"].splitlines(), [
            "-1 s1:scene:e-2 | 2026-07-12T10:02 | Question 2 about SQLite.",
            "+1 s1:scene:e-4 | 2026-07-12T10:04 | Question 4 about SQLite.",
        ])
        # The transcript was already delivered; only the headers are new.
        self.assertEqual(widened["scene"], "[Already returned earlier in this session: s1:scene:e-3]")

    async def test_neighbour_cache_key_excludes_the_scene_body(self):
        scene = {**_scene(3), "raw_events": [{"payload": {"content": "r" * 200_000}}]}
        adjacent = [{"offset": 1, "scene": _scene(4)}]
        with patch.object(mcp_server, "build_scene_context", return_value={"scene": scene}), patch.object(
            mcp_server, "get_scene_neighbors", return_value=adjacent
        ) as lookup:
            first = await mcp_server.get_scene_context("s1:scene:e-3", neighbors=1)
            again = await mcp_server.get_scene_context("s1:scene:e-3", neighbors=1, force_full=True)

        self.assertEqual(lookup.call_count, 1)
        self.assertEqual(first["neighbors"], again["neighbors"])
        neighbour_keys = [key for key in get_read_cache()._entries if key[0] is lookup]
        self.assertEqual(len(neighbour_keys), 1)
        key = neighbour_keys[0]
        self.assertEqual(key[3:], (AGENT, "s1:scene:e-3", "s1", 1))
        self.assertNotIn("rrrr", repr(key[3:]))
        self.assertLess(len(repr(key[3:])), 200)

    async def test_scene_text_respects_max_chars(self):
        long_scene = _scene(1, "y" * 20_000)
        with patch.object(mcp_server, "build_scene_context", return_value={"scene": long_scene}):
            payload = await mcp_server.get_scene_context("s1:scene:e-1", max_chars=1000)
        self.assertLess(len(payload["scene"]), 1400)
        self.assertIn("[truncated:", payload["scene"])

    async def test_invalid_scene_arguments_are_rejected(self):
        with patch.object(mcp_server, "build_scene_context") as build:
            for kwargs in ({"detail": "verbose"}, {"neighbors": -1}, {"neighbors": 11}, {"max_chars": -1}):
                with self.subTest(kwargs=kwargs):
                    payload = await mcp_server.get_scene_context("s1:scene:e-1", **kwargs)
                    self.assertEqual(payload["status_code"], 400)
            build.assert_not_called()


class SessionDedupTests(unittest.IsolatedAsyncioTestCase):
    async def test_repeated_search_items_become_pointers_unless_forced(self):
        with patch.object(mcp_server, "retrieve_memory_brief", return_value=_cards_result([_card(1), _card(2)])):
            first = await mcp_server.query_memories(query="storage")
            second = await mcp_server.query_memories(query="storage")
            forced = await mcp_server.query_memories(query="storage", force_full=True)

        self.assertIn("Decision number 1", first["brief"])
        self.assertEqual(second["brief"].splitlines(), [
            "1. [Already returned earlier in this session: s1:1:0]",
            "2. [Already returned earlier in this session: s1:2:0]",
        ])
        self.assertEqual(forced["brief"], first["brief"])

    async def test_passage_pointer_names_its_scene(self):
        passage = {"source_agent": AGENT, "scene_id": "s1:scene:e-9", "result_kind": "source_passage",
                   "role": "assistant", "text": "Passage text", "source_event_ids": ["e-9"]}
        with patch.object(mcp_server, "retrieve_memory_brief", return_value=_cards_result([passage])):
            await mcp_server.query_memories(query="storage")
            again = await mcp_server.query_memories(query="storage")
        self.assertEqual(again["brief"], "1. [Already returned earlier in this session: s1:scene:e-9]")

    async def test_repeated_cards_keep_owning_agent_for_shared_ids(self):
        cards = [_card(1, source_agent=source) for source in ("foreign-one", "foreign-two")]
        with patch.object(mcp_server, "retrieve_memory_brief", return_value=_cards_result(cards)):
            await mcp_server.query_memories(query="storage")
            again = await mcp_server.query_memories(query="storage")

        self.assertEqual(again["brief"].splitlines(), [
            "1. [Already returned earlier in this session: s1:1:0] agent=foreign-one",
            "2. [Already returned earlier in this session: s1:1:0] agent=foreign-two",
        ])

    async def test_repeated_scene_becomes_pointer_unless_forced(self):
        with patch.object(mcp_server, "build_scene_context", return_value={"scene": _scene(1)}):
            first = await mcp_server.get_scene_context("s1:scene:e-1")
            second = await mcp_server.get_scene_context("s1:scene:e-1")
            forced = await mcp_server.get_scene_context("s1:scene:e-1", force_full=True)

        self.assertEqual(second, {"scene": "[Already returned earlier in this session: s1:scene:e-1]"})
        self.assertEqual(forced, first)

    async def test_repeated_full_scene_returns_records_in_cards_mode(self):
        record = {"scene": _scene(1)}
        with patch.object(mcp_server, "build_scene_context", return_value=record):
            first = await mcp_server.get_scene_context("s1:scene:e-1", detail="full")
            second = await mcp_server.get_scene_context("s1:scene:e-1", detail="full")
        self.assertEqual(first, record)
        self.assertEqual(second, record)

    async def test_compact_then_full_is_not_suppressed(self):
        with patch.object(mcp_server, "build_scene_context", return_value={"scene": _scene(1)}):
            await mcp_server.get_scene_context("s1:scene:e-1")
            full = await mcp_server.get_scene_context("s1:scene:e-1", detail="full")
            compact_again = await mcp_server.get_scene_context("s1:scene:e-1")
        self.assertEqual(full["scene"]["scene_id"], "s1:scene:e-1")
        self.assertIn("Already returned", compact_again["scene"])

        cards = _cards_result([_card(1)])
        records = {"count": 1, "memories": [_card(1)], "scenes": [], "scene_refs": []}
        with patch.object(mcp_server, "retrieve_memory_brief", side_effect=[cards, records]):
            await mcp_server.query_memories(query="storage")
            full_search = await mcp_server.query_memories(query="storage", detail="full")
        self.assertEqual(full_search["memories"][0]["text"], _card(1)["text"])

    async def test_truncated_scene_is_resent_for_a_larger_budget(self):
        with patch.object(mcp_server, "build_scene_context", return_value={"scene": _scene(1, "z" * 9000)}):
            await mcp_server.get_scene_context("s1:scene:e-1", max_chars=1000)
            larger = await mcp_server.get_scene_context("s1:scene:e-1", max_chars=8000)
            smaller = await mcp_server.get_scene_context("s1:scene:e-1", max_chars=500)
        self.assertNotIn("Already returned", larger["scene"])
        self.assertIn("Already returned", smaller["scene"])

    async def test_idle_gap_resets_the_session(self):
        session = get_read_session()
        with patch.object(mcp_server, "retrieve_memory_brief", return_value=_cards_result([_card(1)])):
            await mcp_server.query_memories(query="storage")
            session._last_activity = time.monotonic() - session.idle_reset_seconds - 1
            after_idle = await mcp_server.query_memories(query="storage")
        self.assertIn("Decision number 1", after_idle["brief"])

    async def test_dedup_can_be_disabled(self):
        with patch.dict(os.environ, {"TITAN_SESSION_DEDUP": "0"}):
            session = build_read_session({})
        with patch.object(mcp_server, "get_read_session", return_value=session), patch.object(
            mcp_server, "retrieve_memory_brief", return_value=_cards_result([_card(1)])
        ):
            first = await mcp_server.query_memories(query="storage")
            second = await mcp_server.query_memories(query="storage")
        self.assertEqual(first, second)


class BudgetFooterTests(unittest.IsolatedAsyncioTestCase):
    async def test_footer_appears_only_from_the_soft_ratio_and_is_one_line(self):
        session = ReadSession(char_budget=1000, soft_ratio=0.7)
        with patch.object(mcp_server, "get_read_session", return_value=session), patch.object(
            mcp_server, "build_scene_context", side_effect=lambda scene_id: {"scene": _scene(int(scene_id[-1]), "q" * 150)}
        ):
            first = await mcp_server.get_scene_context("s1:scene:e-1")
            self.assertLess(session.returned_chars, 700)
            self.assertNotIn("note", first)
            seen = [first]
            for index in range(2, 9):
                seen.append(await mcp_server.get_scene_context(f"s1:scene:e-{index}"))
                if session.returned_chars >= 700:
                    break

        self.assertGreaterEqual(session.returned_chars, 700)
        notes = [payload.get("note") for payload in seen]
        self.assertTrue(notes[-1])
        self.assertNotIn("\n", notes[-1])
        self.assertIn("synthesize from the scenes already opened", notes[-1])
        self.assertTrue(all(note is None for note in notes[:-1]))

    def test_footer_threshold_and_disable(self):
        session = ReadSession(char_budget=100, soft_ratio=0.7)
        session.record_chars(69)
        self.assertIsNone(session.budget_footer())
        session.record_chars(1)
        self.assertIn("70% used", session.budget_footer())
        self.assertIsNone(ReadSession(char_budget=0).budget_footer())

    def test_settings_block_configures_the_session(self):
        session = build_read_session({"read_session": {"char_budget": 500, "soft_ratio": 0.5,
                                                       "idle_reset_seconds": 0, "dedup_enabled": False}})
        self.assertEqual((session.char_budget, session.soft_ratio, session.idle_reset_seconds, session.dedup_enabled),
                         (500, 0.5, 0, False))


class RenderCardTests(unittest.TestCase):
    def test_rendering_is_deterministic(self):
        cards = [_card(i) for i in range(4)]
        self.assertEqual(render_cards(cards, active_agent=AGENT), render_cards(cards, active_agent=AGENT))


class ToolSchemaDeterminismTests(unittest.TestCase):
    SCRIPT = (
        "import asyncio,json; from entrypoints.mcp_server import server; "
        "tools=asyncio.run(server.list_tools()); "
        "print(json.dumps([t.model_dump(mode='json', exclude_none=True) for t in tools], ensure_ascii=False))"
    )

    def _list_tools(self, profile: str, seed: str) -> str:
        with tempfile.TemporaryDirectory() as home:
            env = {key: value for key, value in os.environ.items() if not key.startswith("TITAN_")}
            env.update({"HOME": home, "TITAN_HOME": home, "TITAN_SHARED_HOME": home, "TITAN_BASE_DIR": home,
                        "TITAN_MCP_TOOL_PROFILE": profile, "PYTHONHASHSEED": seed})
            env.setdefault("PYTHONUSERBASE", site.getuserbase())
            result = subprocess.run([sys.executable, "-c", self.SCRIPT], cwd=ROOT, env=env,
                                    capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_list_tools_is_byte_identical_across_hash_seeds(self):
        def has_title_key(node):
            if isinstance(node, dict):
                return any((key == "title" and isinstance(value, str)) or has_title_key(value)
                           for key, value in node.items())
            if isinstance(node, list):
                return any(has_title_key(item) for item in node)
            return False

        for profile in ("core", "full"):
            with self.subTest(profile=profile):
                first = self._list_tools(profile, "1")
                second = self._list_tools(profile, "2024")
                self.assertEqual(first, second)
                tools = json.loads(first)
                self.assertFalse(any(has_title_key(tool["inputSchema"]) for tool in tools))
                if profile == "full":
                    # A parameter that is itself named "title" survives.
                    create = next(tool for tool in tools if tool["name"] == "pattern_create")
                    self.assertIn("title", create["inputSchema"]["properties"])
                    self.assertIn("title", create["inputSchema"]["required"])

    def test_slimming_tolerates_missing_private_attributes(self):
        with patch.object(mcp_server, "server", SimpleNamespace()):
            mcp_server._slim_tool_schemas()
        with patch.object(mcp_server, "server", SimpleNamespace(_tool_manager=SimpleNamespace(_tools=None))):
            mcp_server._slim_tool_schemas()


class ReadCacheTests(unittest.IsolatedAsyncioTestCase):
    def _isolated_context(self, root: Path):
        memories_dir = root / "agents" / AGENT / "out" / "memories"
        memories_dir.mkdir(parents=True)
        context = dataclasses.replace(
            mcp_server._RUNTIME_CONTEXT,
            memory_db_path=memories_dir / "memory_store.db",
            shared_home=root,
        )
        return context, memories_dir

    def _memory(self, index: int) -> dict:
        return {
            "id": f"cache:{index}:0", "text": f"Cached decision {index}.", "type": "decision",
            "stream": "learnings", "embedding": [1.0, 0.0], "ts": "2026-11-08T00:00:00+00:00",
            "session_id": "cache", "turn": index, "scene_id": f"cache-scene-{index}",
            "source_type": "user", "source_reliability": 0.9, "verification_status": "unverified",
        }

    async def test_repeat_search_hits_and_local_writes_invalidate(self):
        from app.storage.memories import SqliteMemoryRepository
        from app.storage.scenes import SqliteSceneRepository
        from tests.test_storage_integrity import _complete_scene

        with tempfile.TemporaryDirectory() as tmp_dir:
            context, memories_dir = self._isolated_context(Path(tmp_dir))
            memory_repo = SqliteMemoryRepository(context.memory_db_path)
            scene_repo = SqliteSceneRepository(context.memory_db_path)
            with patch.object(mcp_server, "_RUNTIME_CONTEXT", context), patch.object(
                mcp_server, "retrieve_memory_brief", return_value=_cards_result([_card(1)])
            ) as recall:
                await mcp_server.query_memories(query="storage")
                await mcp_server.query_memories(query="storage", force_full=True)
                self.assertEqual(recall.call_count, 1)

                seed_and_append(memory_repo, [self._memory(1)])
                await mcp_server.query_memories(query="storage", force_full=True)
                self.assertEqual(recall.call_count, 2)

                scene_repo.append_scenes([_complete_scene()])
                await mcp_server.query_memories(query="storage", force_full=True)
                self.assertEqual(recall.call_count, 3)

                # An identical replay writes nothing and keeps the cache warm.
                seed_and_append(memory_repo, [self._memory(1)])
                await mcp_server.query_memories(query="storage", force_full=True)
                self.assertEqual(recall.call_count, 3)

    async def test_write_from_another_repository_instance_invalidates_by_fingerprint(self):
        from app.storage.memories import SqliteMemoryRepository

        with tempfile.TemporaryDirectory() as tmp_dir:
            context, _memories_dir = self._isolated_context(Path(tmp_dir))
            seed_and_append(SqliteMemoryRepository(context.memory_db_path), [self._memory(1)])
            with patch.object(mcp_server, "_RUNTIME_CONTEXT", context), patch.object(
                mcp_server, "retrieve_memory_brief", return_value=_cards_result([_card(1)])
            ) as recall:
                await mcp_server.query_memories(query="storage")
                # Simulate another process: no in-process write counter bump.
                with patch("app.storage.memories.bump_store_version"):
                    seed_and_append(SqliteMemoryRepository(context.memory_db_path), [self._memory(2)])
                await mcp_server.query_memories(query="storage", force_full=True)
        self.assertEqual(recall.call_count, 2)

    async def test_scene_reads_are_cached_and_cache_can_be_disabled(self):
        with patch.object(mcp_server, "build_scene_context", return_value={"scene": _scene(1)}) as build:
            await mcp_server.get_scene_context("s1:scene:e-1")
            await mcp_server.get_scene_context("s1:scene:e-1", force_full=True)
        self.assertEqual(build.call_count, 1)
        self.assertGreaterEqual(get_read_cache().hits, 1)

        from app.runtime.read_cache import reset_read_cache
        with patch.dict(os.environ, {"TITAN_READ_CACHE_SIZE": "0"}):
            reset_read_cache()
            with patch.object(mcp_server, "build_scene_context", return_value={"scene": _scene(1)}) as build:
                await mcp_server.get_scene_context("s1:scene:e-1", force_full=True)
                await mcp_server.get_scene_context("s1:scene:e-1", force_full=True)
            self.assertEqual(build.call_count, 2)

    async def test_results_with_patterns_are_cached_and_replay_bookkeeping(self):
        result = {**_cards_result([_card(1)]), "pattern_brief": "Pattern: run focused tests.",
                  "pattern_refs": [{"id": "p1", "source_agent": AGENT}]}
        with patch.object(mcp_server, "retrieve_memory_brief", return_value=result) as recall, patch(
            "app.patterns.retrieval.record_pattern_applications"
        ) as recorded:
            first = await mcp_server.query_memories(query="storage")
            await mcp_server.query_memories(query="storage")
        self.assertEqual(recall.call_count, 1)
        recorded.assert_called_once_with("storage", [{"pattern": {"id": "p1"}}])
        self.assertTrue(first["brief"].startswith("Pattern: run focused tests."))
        self.assertEqual(first["pattern_refs"], [{"id": "p1", "source_agent": AGENT}])


class CardPatternTests(unittest.IsolatedAsyncioTestCase):
    """Relevant accepted patterns get a small reserved share of a card result
    (at most two items / 300 characters, taken from the card budget), so cards
    never suppress them. A cached result replays its pattern-application
    bookkeeping, keeping a hit equivalent to an uncached call."""

    def _hits(self, count: int) -> list:
        return [{"score": 0.9, "memory": {**_card(i), "session_id": "s1"}} for i in range(count)]

    async def _search(self, hits: list, patterns: list, **kwargs):
        with patch("app.retrieval_pipeline.retriever.retrieve_memories", return_value=hits) as retrieve, patch(
            "app.save_pipeline.pipeline.route_query", return_value={"use_memory": True, "mode": "both"}
        ), patch("app.save_pipeline.pipeline.load_settings", return_value={}), patch(
            "app.retrieval_pipeline.federated.get_federated_recall",
            side_effect=lambda active_agent: SimpleNamespace(sources=lambda sources: [active_agent]),
        ), patch("app.patterns.retrieval.retrieve_accepted_patterns", return_value=patterns), patch(
            "app.patterns.retrieval.record_pattern_applications"
        ) as recorded:
            first = await mcp_server.query_memories(query="storage", force_full=True, **kwargs)
            second = await mcp_server.query_memories(query="storage", force_full=True, **kwargs)
        return first, second, retrieve, recorded

    def _pattern(self, pattern_id: str = "p1") -> dict:
        return {"pattern": {"id": pattern_id, "title": "Run focused tests", "kind": "workflow",
                            "scope": "repo", "summary": "Run pytest for changed modules.",
                            "recommended_behavior": "Run pytest for changed modules."},
                "matched_terms": ["storage"]}

    async def test_patterns_keep_a_reserved_share_even_with_a_full_card_budget(self):
        patterns = [self._pattern("p1"), self._pattern("p2"), self._pattern("p3")]
        first, second, retrieve, recorded = await self._search(self._hits(8), patterns)

        pattern_brief, cards = first["brief"].split("\n\n", 1)
        self.assertTrue(pattern_brief.startswith("PATTERN BRIEF:"))
        self.assertLessEqual(len(pattern_brief), 300)
        self.assertLessEqual(len(first["pattern_refs"]), 2)
        self.assertEqual(first["pattern_refs"][0], {"id": "p1", "source_agent": AGENT})
        self.assertEqual(first["count"], 6)
        self.assertEqual(first, second)
        # The repeat is a cache hit that still records the pattern applications.
        self.assertEqual(retrieve.call_count, 1)
        self.assertEqual(recorded.call_count, 2)
        self.assertEqual([hit["pattern"]["id"] for hit in recorded.call_args_list[1].args[1]],
                         [ref["id"] for ref in first["pattern_refs"]])

    async def test_no_relevant_pattern_leaves_the_cards_alone(self):
        first, second, retrieve, recorded = await self._search(self._hits(8), [])

        self.assertNotIn("PATTERN BRIEF:", first["brief"])
        self.assertNotIn("pattern_refs", first)
        self.assertEqual(first["count"], 6)
        self.assertEqual(retrieve.call_count, 1)
        recorded.assert_not_called()


class LegacyFormatTests(unittest.IsolatedAsyncioTestCase):
    """TITAN_MCP_READ_FORMAT=legacy: argument-free calls answer as before cards,
    with no pointers and no budget note, while still counting characters."""

    def setUp(self):
        legacy = patch.dict(os.environ, {"TITAN_MCP_READ_FORMAT": "legacy"})
        legacy.start()
        self.addCleanup(legacy.stop)
        self.session = ReadSession(char_budget=10, soft_ratio=0.1)
        tight = patch.object(mcp_server, "get_read_session", return_value=self.session)
        tight.start()
        self.addCleanup(tight.stop)

    def _memory(self, index: int) -> dict:
        return {
            "id": f"s1:{index}:0", "text": f"Legacy decision number {index}.", "type": "decision",
            "stream": "learnings", "embedding": [1.0, 0.0], "ts": f"2026-11-08T00:00:{index:02d}+00:00",
            "session_id": "s1", "turn": index, "scene_id": f"scene-{index}", "source_type": "user",
            "source_reliability": 0.9, "verification_status": "unverified",
        }

    async def test_query_default_is_the_old_compact_payload(self):
        from app.save_pipeline.pipeline import retrieve_memory_brief
        from app.storage.memories import SqliteMemoryRepository
        from app.storage.scenes import SqliteSceneRepository

        with tempfile.TemporaryDirectory() as tmp_dir:
            repo = SqliteMemoryRepository(Path(tmp_dir) / "legacy.db")
            seed_and_append(repo, [self._memory(i) for i in range(8)])
            scenes = SqliteSceneRepository(Path(tmp_dir) / "legacy.db")
            with (
                patch("app.storage.memories.get_memory_repository", return_value=repo),
                patch("app.storage.scenes.get_scene_repository", return_value=scenes),
                patch("app.retrieval_pipeline.federated.get_federated_recall",
                      side_effect=lambda active_agent: SimpleNamespace(sources=lambda sources: [active_agent])),
                patch("app.save_pipeline.pipeline.route_query",
                      return_value={"use_memory": True, "mode": "both", "intent": "balanced"}),
                patch("app.save_pipeline.pipeline.get_scene_references", return_value=[]),
                patch("app.retrieval_pipeline.config.load_settings", return_value={"retrieval": {"min_reliability": 0}}),
                patch("app.retrieval_pipeline.retriever.embed") as embed,
            ):
                direct = retrieve_memory_brief(query="", session_id=None, mode=None, limit=20,
                                               include_scenes=False, detail="compact")
                first = await mcp_server.query_memories()
                again = await mcp_server.query_memories()
        self.assertEqual(first, direct)
        self.assertEqual(again, direct)
        self.assertEqual(set(first), {"query", "mode", "count", "memories", "scene_refs", "brief", "route", "pattern_refs"})
        self.assertNotIn("note", first)
        self.assertGreater(self.session.returned_chars, self.session.char_budget)
        embed.assert_not_called()

    async def test_explicit_compact_and_full_ignore_the_format(self):
        expected = {"count": 1, "brief": "MEMORY BRIEF:\n1. x", "memories": [{"id": "m1"}], "scene_refs": []}
        with patch.dict(os.environ, {"TITAN_MCP_READ_FORMAT": "cards"}), patch.object(
            mcp_server, "retrieve_memory_brief", side_effect=lambda **kwargs: dict(expected)
        ) as recall:
            compact = await mcp_server.query_memories(query="x", detail="compact")
            full = await mcp_server.query_memories(query="x", detail="full")
        self.assertEqual(compact, expected)
        with patch.object(mcp_server, "retrieve_memory_brief", side_effect=lambda **kwargs: dict(expected)) as again:
            await mcp_server.query_memories(query="x", detail="compact")
            await mcp_server.query_memories(query="x", detail="compact")
        self.assertEqual(again.call_count, 2, "legacy shapes are never served from the read cache")
        self.assertEqual(recall.call_args_list[0].kwargs["detail"], "compact")
        self.assertEqual(recall.call_args_list[0].kwargs["limit"], 20)
        self.assertEqual(full["memories"][0]["id"], "m1")
        self.assertNotIn("note", full)

    async def test_recent_default_is_full_records_with_limit_20(self):
        records = [{"id": "s1:1:0", "text": "remember this", "scene_id": "scene-1", "session_id": "s1",
                    "ts": "2026-06-11T00:00:00+00:00", "stream": "rough", "type": "decision"}]
        with patch.object(mcp_server, "load_recent_memories", return_value=records) as recent:
            first = await mcp_server.get_recent_memories()
            again = await mcp_server.get_recent_memories()
        recent.assert_called_with(limit=20, session_id=None)
        self.assertEqual(first, {"count": 1, "memories": [mcp_server.serialize_public_memory(records[0])]})
        self.assertEqual(again, first)

    async def test_scene_default_is_the_stored_record_unchanged(self):
        record = {"scene": _scene(1)}
        with patch.object(mcp_server, "build_scene_context", side_effect=lambda *a, **k: {"scene": dict(record["scene"])}) as build:
            first = await mcp_server.get_scene_context("s1:scene:e-1")
            again = await mcp_server.get_scene_context("s1:scene:e-1")
            foreign = await mcp_server.get_scene_context("s1:scene:e-1", source_agent="pi")
        self.assertEqual(first, record)
        self.assertEqual(again, record)
        self.assertEqual(foreign, record)
        self.assertEqual(build.call_args_list[0].args, ("s1:scene:e-1",))
        self.assertEqual(build.call_args_list[2].kwargs, {"source_agent": "pi"})
        self.assertEqual(build.call_count, 3)

    async def test_new_formats_still_dedup_under_legacy(self):
        with patch.object(mcp_server, "build_scene_context", return_value={"scene": _scene(1)}):
            await mcp_server.get_scene_context("s1:scene:e-1", detail="transcript")
            again = await mcp_server.get_scene_context("s1:scene:e-1", detail="transcript")
        self.assertIn("Already returned", again["scene"])

    async def test_doctor_reports_the_read_format(self):
        with tempfile.TemporaryDirectory() as tmp_dir, patch.object(
            mcp_server, "_current_titan_home", return_value=Path(tmp_dir)
        ), patch.object(mcp_server, "get_memory_count", return_value=0), patch.object(
            mcp_server, "get_memory_repository"
        ), patch.object(mcp_server, "_default_recall_sources", return_value=[AGENT]), patch.object(
            mcp_server, "_cross_agent_memory_status", return_value={}
        ), patch.dict(
            os.environ, {"TITAN_SPOOL_DIR": tmp_dir}
        ):
            legacy = await mcp_server.doctor()
            with patch.dict(os.environ):
                os.environ.pop("TITAN_MCP_READ_FORMAT", None)
                default = await mcp_server.doctor()
            with patch.dict(os.environ, {"TITAN_MCP_READ_FORMAT": "unknown"}):
                fallback = await mcp_server.doctor()
        self.assertEqual(legacy["mcp_read_format"], "legacy")
        self.assertEqual(default["mcp_read_format"], "cards")
        self.assertEqual(fallback["mcp_read_format"], "cards")


@pytest.mark.parametrize("backend,force_full", [("sqlite", False), ("json", True)])
def test_scene_read_observes_cross_process_evidence_upgrade(backend, force_full, tmp_path, monkeypatch):
    from app.runtime.context import get_runtime_context
    from app.storage.scenes import append_scenes, get_scene
    from mcp.shared.memory import create_connected_server_and_client_session
    from tests.test_storage_integrity import _partial_scene

    for name, value in {
        "TITAN_HOME": tmp_path,
        "TITAN_BASE_DIR": tmp_path,
        "TITAN_SHARED_HOME": tmp_path,
        "TITAN_SPOOL_DIR": tmp_path / "traces",
        "TITAN_MEMORY_DB_PATH": tmp_path / "custom" / "memory.db",
        "TITAN_MEMORY_BACKEND": backend,
    }.items():
        monkeypatch.setenv(name, str(value))
    monkeypatch.setattr(mcp_server, "_RUNTIME_CONTEXT", get_runtime_context())

    async def read_during_upgrade():
        partial = _partial_scene()
        append_scenes([partial])
        arguments = {"scene_id": partial["scene_id"], "force_full": force_full}
        async with create_connected_server_and_client_session(mcp_server.server) as client:
            first = await client.call_tool("get_scene_context", arguments)
            assert "evidence partial" in json.loads(first.content[0].text)["scene"]
            subprocess.run(
                [sys.executable, "-c", "from app.storage.scenes import append_scenes; "
                 "from tests.test_storage_integrity import _complete_scene; "
                 "append_scenes([_complete_scene()])"],
                cwd=ROOT, check=True, timeout=30,
            )
            assert get_scene(partial["scene_id"]).evidence_status == "complete"
            second = await client.call_tool("get_scene_context", arguments)
            assert "Use the stable event ID." in json.loads(second.content[0].text)["scene"]

    asyncio.run(read_during_upgrade())


class ConversationIsolationTests(unittest.IsolatedAsyncioTestCase):
    class _Connection:
        """Stands in for an MCP ServerSession (hashable, weakly referenceable)."""

    def _ctx(self, connection):
        return SimpleNamespace(session=connection)

    async def _search(self, **kwargs):
        with patch.object(mcp_server, "retrieve_memory_brief", return_value=_cards_result([_card(1)])):
            return await mcp_server.query_memories(query="storage", **kwargs)

    async def test_each_connection_has_its_own_dedup_state(self):
        first, second = self._Connection(), self._Connection()
        await self._search(ctx=self._ctx(first))
        other = await self._search(ctx=self._ctx(second))
        repeat = await self._search(ctx=self._ctx(first))
        process = await self._search()

        self.assertIn("Decision number 1", other["brief"])
        self.assertIn("Already returned", repeat["brief"])
        self.assertIn("Decision number 1", process["brief"])

    async def test_real_mcp_connections_are_isolated(self):
        from mcp.shared.memory import create_connected_server_and_client_session

        async def call(client):
            result = await client.call_tool("query_memories", {"query": "storage"})
            return json.loads(result.content[0].text)["brief"]

        with patch.object(mcp_server, "retrieve_memory_brief", return_value=_cards_result([_card(1)])):
            async with create_connected_server_and_client_session(mcp_server.server) as first:
                async with create_connected_server_and_client_session(mcp_server.server) as second:
                    first_brief = await call(first)
                    second_brief = await call(second)
                    repeat = await call(first)
        self.assertIn("Decision number 1", first_brief)
        self.assertIn("Decision number 1", second_brief)
        self.assertIn("Already returned", repeat)

    async def test_connection_state_is_released_with_the_connection(self):
        import gc
        from app.runtime import read_session

        connection = self._Connection()
        await self._search(ctx=self._ctx(connection))
        self.assertEqual(len(read_session._CONNECTION_SESSIONS), 1)
        del connection
        gc.collect()
        self.assertEqual(len(read_session._CONNECTION_SESSIONS), 0)

    async def test_context_outside_a_request_uses_the_process_state(self):
        class NoRequest:
            @property
            def session(self):
                raise ValueError("Context is not available outside of a request")

        await self._search(ctx=NoRequest())
        repeat = await self._search()
        self.assertIn("Already returned", repeat["brief"])

    async def test_epoch_change_delivers_the_next_repeat_in_full(self):
        from app.runtime.conversation_epoch import bump_epoch, epoch_path

        with tempfile.TemporaryDirectory() as tmp_dir:
            context = dataclasses.replace(mcp_server._RUNTIME_CONTEXT, trace_dir=Path(tmp_dir))
            with patch.object(mcp_server, "_RUNTIME_CONTEXT", context):
                bump_epoch(epoch_path(Path(tmp_dir)))
                await self._search()
                held = await self._search()
                bump_epoch(epoch_path(Path(tmp_dir)))
                after_boundary = await self._search()
                held_again = await self._search()
        self.assertIn("Already returned", held["brief"])
        self.assertIn("Decision number 1", after_boundary["brief"])
        self.assertIn("Already returned", held_again["brief"])

    def _ingest(self, tmp_path: Path, events: list, checkpoints: Optional[dict] = None):
        from app.storage import traces

        # Settle path refreshes first; a refresh while the constants are patched
        # would leave the module pointing at a stale root for later tests.
        traces.refresh_trace_paths()
        if checkpoints is not None:
            (tmp_path / "checkpoints.json").write_text(json.dumps(checkpoints), encoding="utf-8")
        with (
            patch.object(traces, "EVENT_LEDGER_FILE", tmp_path / "events.jsonl"),
            patch.object(traces, "EVENT_INDEX_FILE", tmp_path / "event_index.json"),
            patch.object(traces, "CHECKPOINT_FILE", tmp_path / "checkpoints.json"),
        ):
            return traces.append_events_batch(events)

    def test_ingest_bumps_the_epoch_on_boundaries_only(self):
        from app.runtime.conversation_epoch import epoch_path, read_epoch

        def event(session, event_id, event_type):
            return {"session_id": session, "event_id": event_id, "event_type": event_type, "payload": {}}

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            marker = epoch_path(tmp_path)
            self._ingest(tmp_path, [event("s1", "e1", "user_message")])
            first_seen = read_epoch(marker)
            self.assertIsNotNone(first_seen, "a new session starts a conversation")

            self._ingest(tmp_path, [event("s1", "e2", "assistant_message")], checkpoints={"s1": 1})
            self.assertEqual(read_epoch(marker), first_seen)

            self._ingest(tmp_path, [event("s1", "e2", "assistant_message")])  # duplicate
            self.assertEqual(read_epoch(marker), first_seen)

            self._ingest(tmp_path, [event("s1", "e3", "session_compacted")])
            compacted = read_epoch(marker)
            self.assertNotEqual(compacted, first_seen)

            self._ingest(tmp_path, [event("s1", "e4", "session_created")])
            self.assertNotEqual(read_epoch(marker), compacted)

    async def test_ingested_boundary_resets_dedup_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            context = dataclasses.replace(mcp_server._RUNTIME_CONTEXT, trace_dir=tmp_path)
            event = {"session_id": "s1", "event_id": "e1", "event_type": "session_created", "payload": {}}
            with patch.object(mcp_server, "_RUNTIME_CONTEXT", context):
                await self._search()
                self._ingest(tmp_path, [event])
                after_start = await self._search()
                held = await self._search()
                self._ingest(tmp_path, [{**event, "event_id": "e2", "event_type": "session_compacted"}])
                after_compaction = await self._search()
        self.assertIn("Decision number 1", after_start["brief"])
        self.assertIn("Already returned", held["brief"])
        self.assertIn("Decision number 1", after_compaction["brief"])

    async def test_kill_switch_still_disables_dedup(self):
        with patch.dict(os.environ, {"TITAN_SESSION_DEDUP": "0"}):
            from app.runtime.read_session import reset_read_session
            reset_read_session()
            await self._search()
            repeat = await self._search()
        self.assertIn("Decision number 1", repeat["brief"])


class ReadQualityParityTests(unittest.IsolatedAsyncioTestCase):
    async def test_cards_deliver_the_legacy_compact_ids_in_order(self):
        import re
        from app.save_pipeline.pipeline import retrieve_memory_brief
        from app.storage.memories import SqliteMemoryRepository
        from app.storage.scenes import SqliteSceneRepository

        texts = ["Use focused checks for retrieval changes.", "Retrieval changes need a focused benchmark.",
                 "Focused checks run before every retrieval release.", "Retrieval checks stay focused on recall.",
                 "A focused retrieval check failed once on recall."]
        records = [{
            "id": f"s1:{i}:0", "text": text, "type": "decision", "stream": "learnings",
            "embedding": [1.0, 0.1 * i], "ts": f"2026-11-08T00:00:{i:02d}+00:00", "session_id": "s1",
            "turn": i, "scene_id": f"scene-{i}", "source_type": "user", "source_reliability": 0.9,
            "verification_status": "unverified",
        } for i, text in enumerate(texts)]
        with tempfile.TemporaryDirectory() as tmp_dir:
            repo = SqliteMemoryRepository(Path(tmp_dir) / "parity.db")
            seed_and_append(repo, records)
            scenes = SqliteSceneRepository(Path(tmp_dir) / "parity.db")
            with (
                patch("app.storage.memories.get_memory_repository", return_value=repo),
                patch("app.storage.scenes.get_scene_repository", return_value=scenes),
                patch("app.retrieval_pipeline.federated.get_federated_recall",
                      side_effect=lambda active_agent: SimpleNamespace(sources=lambda sources: [active_agent])),
                patch("app.save_pipeline.pipeline.route_query",
                      return_value={"use_memory": True, "mode": "both", "intent": "balanced"}),
                patch("app.save_pipeline.pipeline.get_scene_references", return_value=[]),
                patch("app.retrieval_pipeline.config.load_settings", return_value={
                    "retrieval_min_similarity": 0.1, "retrieval": {"min_reliability": 0},
                    "retrieval_selection": {"enabled": False},
                }),
                patch("app.retrieval_pipeline.retriever.embed", return_value=[np.array([1.0, 0.0])]),
                patch("app.patterns.retrieval.retrieve_accepted_patterns", return_value=[]),
            ):
                legacy = retrieve_memory_brief(query="focused retrieval checks", limit=20,
                                               include_scenes=False, detail="compact")
                cards = await mcp_server.query_memories(query="focused retrieval checks")
        legacy_ids = [memory["id"] for memory in legacy["memories"]]
        card_ids = re.findall(r"id=(\S+)", cards["brief"])
        self.assertGreaterEqual(len(legacy_ids), 3)
        self.assertTrue(_is_subsequence(legacy_ids, card_ids), (legacy_ids, card_ids))
        self.assertEqual(card_ids, legacy_ids)  # no passages here, so nothing is added

    def _brief_patches(self, hits, patterns=()):
        return (
            patch("app.retrieval_pipeline.retriever.retrieve_memories", return_value=hits),
            patch("app.save_pipeline.pipeline.route_query", return_value={"use_memory": True, "mode": "both"}),
            patch("app.retrieval_pipeline.federated.get_federated_recall",
                  side_effect=lambda active_agent: SimpleNamespace(sources=lambda sources: [active_agent])),
            patch("app.save_pipeline.pipeline.get_scene_references", return_value=[]),
            patch("app.patterns.retrieval.retrieve_accepted_patterns", return_value=list(patterns)),
            patch("app.patterns.retrieval.record_pattern_applications"),
        )

    def _key(self, memory):
        return memory.get("id") or f"passage@{memory.get('scene_id')}"

    def test_cards_add_skipped_passages_without_dropping_a_legacy_item(self):
        from contextlib import ExitStack
        from app.save_pipeline.pipeline import retrieve_memory_brief

        facts = [{"score": 0.9 - i / 100, "memory": {**_card(i, f"Fact {i} about the storage layer rollout."),
                                                     "session_id": "s1"}} for i in range(7)]
        passages = [{"score": 0.5, "result_kind": "source_passage", "memory": {
            "result_kind": "source_passage", "role": "assistant", "text": f"passage {i} " + "w" * 480,
            "scene_id": f"s1:scene:p-{i}", "session_id": "s1", "source_event_ids": [f"p-{i}"],
            "ts": "2026-07-01T00:00:00+00:00"}} for i in range(3)]
        with ExitStack() as stack:
            for item in self._brief_patches(facts + passages):
                stack.enter_context(item)
            legacy = retrieve_memory_brief(query="storage rollout", limit=20, include_scenes=False, detail="compact")
            cards = retrieve_memory_brief(query="storage rollout", limit=20, include_scenes=False, detail="cards")
        legacy_keys = [self._key(memory) for memory in legacy["memories"]]
        card_keys = [self._key(card) for card in cards["cards"]]
        added = [key for key in card_keys if key not in legacy_keys]
        self.assertTrue(_is_subsequence(legacy_keys, card_keys), (legacy_keys, card_keys))
        self.assertTrue(added and all(key.startswith("passage@") for key in added), added)
        self.assertLessEqual(len(added), 2)

    def test_cards_show_every_pattern_the_legacy_brief_would_show(self):
        from contextlib import ExitStack
        from app.save_pipeline.pipeline import retrieve_memory_brief

        hits = [{"score": 0.9, "memory": {**_card(1, "Short fact."), "session_id": "s1"}}]
        patterns = [{"pattern": {"id": f"p{i}", "title": f"Pattern {i}", "kind": "workflow", "scope": "repo",
                                 "summary": "s", "recommended_behavior": "Run pytest."},
                     "matched_terms": ["storage"]} for i in range(4)]
        with ExitStack() as stack:
            for item in self._brief_patches(hits, patterns):
                stack.enter_context(item)
            legacy = retrieve_memory_brief(query="storage", limit=20, include_scenes=False, detail="compact")
            cards = retrieve_memory_brief(query="storage", limit=20, include_scenes=False, detail="cards")
        legacy_refs = [ref["id"] for ref in legacy["pattern_refs"]]
        card_refs = [ref["id"] for ref in cards["pattern_refs"]]
        self.assertGreater(len(legacy_refs), 2)
        self.assertTrue(_is_subsequence(legacy_refs, card_refs), (legacy_refs, card_refs))
        for ref in card_refs:
            self.assertIn(f"Pattern {ref[1:]}", cards["pattern_brief"])


class QueryEmbeddingCacheTests(unittest.TestCase):
    CONFIG = {"current": "ollama", "ollama": {"base_url": "http://local", "model": "embed-a"}}

    def setUp(self):
        self.calls = []

        def fake_provider(texts, model, base_url):
            self.calls.append((model, list(texts)))
            return [np.array([float(len(text)), 1.0 if model == "embed-a" else 2.0], dtype=np.float32)
                    for text in texts]

        self.config = dict(self.CONFIG)
        patches = [
            patch("app.embedding.embedder.load_embedding_config", side_effect=lambda: self.config),
            patch("app.embedding.embedder.ollama_embed", side_effect=fake_provider),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def test_retriever_passes_the_real_provider(self):
        from app.retrieval_pipeline import retriever

        self.assertIs(retriever.embed, embedder._REAL_EMBED)

    def test_hits_embed_only_missing_texts_in_order_and_return_copies(self):
        first = embedder.embed_query_inputs(["alpha", "be"], embedder.embed)
        first[0][0] = -1.0
        second = embedder.embed_query_inputs(["be", "gamma", "alpha"], embedder.embed)

        self.assertEqual(self.calls, [("embed-a", ["alpha", "be"]), ("embed-a", ["gamma"])])
        self.assertEqual([vector[0] for vector in second], [2.0, 5.0, 5.0])

    def test_mocked_embed_function_bypasses_the_cache(self):
        with patch("app.retrieval_pipeline.retriever.embed", return_value=[np.array([1.0, 0.0])]) as mocked:
            from app.retrieval_pipeline import retriever

            embedder.embed_query_inputs(["alpha"], retriever.embed)
            embedder.embed_query_inputs(["alpha"], retriever.embed)
        self.assertEqual(mocked.call_count, 2)
        self.assertEqual(len(embedder._query_embedding_cache()), 0)

    def test_provider_identity_change_never_reuses_a_vector(self):
        embedder.embed_query_inputs(["alpha"], embedder.embed)
        self.config = {"current": "ollama", "ollama": {"base_url": "http://local", "model": "embed-b"}}
        changed = embedder.embed_query_inputs(["alpha"], embedder.embed)

        self.assertEqual(self.calls, [("embed-a", ["alpha"]), ("embed-b", ["alpha"])])
        self.assertEqual(changed[0][1], 2.0)

    def test_size_zero_disables_and_reuse_scope_still_works(self):
        with patch.dict(os.environ, {"TITAN_QUERY_EMBED_CACHE_SIZE": "0"}):
            embedder.clear_query_embedding_cache()
            embedder.embed_query_inputs(["alpha"], embedder.embed)
            with embedder.query_embedding_reuse_scope():
                embedder.embed_query_inputs(["alpha"], embedder.embed)
                embedder.embed_query_inputs(["alpha"], embedder.embed)
        self.assertEqual(len(self.calls), 2)

    def test_invalid_provider_vectors_are_not_cached(self):
        with patch("app.embedding.embedder.ollama_embed", return_value=[np.array([np.nan, 1.0])]):
            with self.assertRaises(ValueError):
                embedder.embed_query_inputs(["alpha"], embedder.embed)
        self.assertEqual(len(embedder._query_embedding_cache()), 0)

    def test_lru_evicts_oldest_entries(self):
        with patch.dict(os.environ, {"TITAN_QUERY_EMBED_CACHE_SIZE": "2"}):
            embedder.clear_query_embedding_cache()
            embedder.embed_query_inputs(["a", "bb", "ccc"], embedder.embed)
            embedder.embed_query_inputs(["a"], embedder.embed)
        self.assertEqual(self.calls, [("embed-a", ["a", "bb", "ccc"]), ("embed-a", ["a"])])


if __name__ == "__main__":
    unittest.main()
