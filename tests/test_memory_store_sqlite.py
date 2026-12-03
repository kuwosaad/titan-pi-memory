from tests.provenance_fixture import seed_and_append
import tempfile
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from app.retrieval_pipeline.retriever import retrieve_memories
import app.storage.memories as memories
from app.storage.repository import CandidateFilters
from app.storage.sqlite import sqlite_connection


def _sample_records() -> list[dict]:
    return [
        {
            "id": "s1:1:0",
            "text": "Use event_id + session_id for idempotency.",
            "type": "decision",
            "stream": "learnings",
            "embedding": [1.0, 0.0, 0.5],
            "ts": "2026-02-01T00:00:00+00:00",
            "session_id": "s1",
            "turn": 1,
            "scene_id": "s1:scene:e-1",
            "provenance": {"user": "u1", "assistant": "a1"},
            "source_event_ids": ["e-1"],
            "source_type": "user",
            "source_reliability": 0.9,
            "verification_status": "unverified",
            "fallback_generated": False,
        },
        {
            "id": "s1:2:0",
            "text": "Track retry queue dedupe failures.",
            "type": "fact",
            "stream": "rough",
            "embedding": [0.3, 0.2, 0.1],
            "ts": "2026-02-02T00:00:00+00:00",
            "session_id": "s1",
            "turn": 2,
            "scene_id": "s1:scene:e-2",
            "provenance": {"user": "u2", "assistant": "a2"},
            "source_event_ids": ["e-2"],
            "source_type": "assistant",
            "source_reliability": 0.6,
            "verification_status": "unverified",
            "fallback_generated": False,
        },
    ]


class MemoryStoreSqliteTests(unittest.TestCase):
    def setUp(self) -> None:
        memories._REPO_CACHE = None
        memories._REPO_CACHE_KEY = None

    def test_get_recent_memories_normalizes_legacy_memory_kind(self):
        class StubRepo:
            def get_recent_memories(self, limit: int = 8, session_id: str | None = None):
                return [
                    {
                        "id": "s1:1:0",
                        "text": "Constraint: the pipeline must stay idempotent.",
                        "type": "constraint",
                        "stream": "learnings",
                        "ts": "2026-02-01T00:00:00+00:00",
                        "session_id": "s1",
                        "turn": 1,
                        "provenance": {"user": "u1", "assistant": "a1"},
                        "source_event_ids": ["e-1"],
                        "source_type": "mixed",
                        "source_reliability": 0.9,
                        "verification_status": "unverified",
                        "fallback_generated": False,
                        "speaker_focus": "system",
                        "memory_kind": "constraint",
                    }
                ]

        with patch.object(memories, "get_memory_repository", return_value=StubRepo()):
            recent = memories.get_recent_memories(limit=1)

        self.assertEqual(len(recent), 1)
        self.assertEqual(recent[0].memory_kind, "decision")

    def test_get_recent_memories_normalizes_legacy_speaker_focus(self):
        class StubRepo:
            def get_recent_memories(self, limit: int = 8, session_id: str | None = None):
                return [
                    {
                        "id": "s1:1:0",
                        "text": "The user and agent worked together on the graph.",
                        "type": "fact",
                        "stream": "rough",
                        "ts": "2026-02-01T00:00:00+00:00",
                        "session_id": "s1",
                        "turn": 1,
                        "provenance": {"user": "u1", "assistant": "a1"},
                        "source_event_ids": ["e-1"],
                        "source_type": "mixed",
                        "source_reliability": 0.9,
                        "verification_status": "unverified",
                        "fallback_generated": False,
                        "speaker_focus": "mixed",
                        "memory_kind": "workflow",
                    }
                ]

        with patch.object(memories, "get_memory_repository", return_value=StubRepo()):
            recent = memories.get_recent_memories(limit=1)

        self.assertEqual(len(recent), 1)
        self.assertEqual(recent[0].speaker_focus, "shared")

    def test_get_recent_memories_accepts_neutral_assistant_focus(self):
        class StubRepo:
            def get_recent_memories(self, limit: int = 8, session_id: str | None = None):
                record = _sample_records()[0]
                return [{**record, "speaker_focus": "assistant"}]

        with patch.object(memories, "get_memory_repository", return_value=StubRepo()):
            recent = memories.get_recent_memories(limit=1)

        self.assertEqual(recent[0].speaker_focus, "assistant")

    def test_get_recent_memories_drops_unknown_legacy_focus(self):
        class StubRepo:
            def get_recent_memories(self, limit: int = 8, session_id: str | None = None):
                record = _sample_records()[0]
                return [{**record, "speaker_focus": "legacy-personal-alias"}]

        with patch.object(memories, "get_memory_repository", return_value=StubRepo()):
            recent = memories.get_recent_memories(limit=1)

        self.assertIsNone(recent[0].speaker_focus)

    def test_blob_pack_unpack_roundtrip(self):
        vector = np.array([0.1, -0.2, 0.3], dtype=np.float32)
        blob, dim, dtype = memories.pack_embedding(vector)
        self.assertEqual(dim, 3)
        self.assertEqual(dtype, "f32")
        decoded = memories.unpack_embedding(blob, dim, dtype)
        self.assertTrue(np.allclose(decoded, vector, atol=1e-7))

    def test_sqlite_connection_commits_and_closes_on_success(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            sqlite_file = Path(tmp_dir) / "memory_store.db"
            with sqlite_connection(sqlite_file) as conn:
                conn.execute("CREATE TABLE values_table (value INTEGER NOT NULL)")
                conn.execute("INSERT INTO values_table VALUES (1)")

            with self.assertRaises(sqlite3.ProgrammingError):
                conn.execute("SELECT 1")

            verification = sqlite3.connect(sqlite_file)
            try:
                self.assertEqual(verification.execute("SELECT value FROM values_table").fetchone()[0], 1)
            finally:
                verification.close()

    def test_sqlite_connection_rolls_back_and_closes_on_error(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            sqlite_file = Path(tmp_dir) / "memory_store.db"
            with sqlite_connection(sqlite_file) as conn:
                conn.execute("CREATE TABLE values_table (value INTEGER NOT NULL)")

            with self.assertRaisesRegex(RuntimeError, "abort transaction"):
                with sqlite_connection(sqlite_file) as failed_conn:
                    failed_conn.execute("INSERT INTO values_table VALUES (1)")
                    raise RuntimeError("abort transaction")

            with self.assertRaises(sqlite3.ProgrammingError):
                failed_conn.execute("SELECT 1")

            verification = sqlite3.connect(sqlite_file)
            try:
                self.assertEqual(verification.execute("SELECT COUNT(*) FROM values_table").fetchone()[0], 0)
            finally:
                verification.close()

    def test_json_and_sqlite_repository_parity_for_recent_and_count(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            json_file = tmp_path / "memories.json"
            sqlite_file = tmp_path / "memory_store.db"
            records = _sample_records()

            with patch.object(memories, "MEMORIES_FILE", json_file):
                json_repo = memories.JsonMemoryRepository()
                sqlite_repo = memories.SqliteMemoryRepository(sqlite_file)
                seed_and_append(json_repo, records)
                seed_and_append(sqlite_repo, records)

                self.assertEqual(json_repo.get_memory_count(), sqlite_repo.get_memory_count())
                json_recent = [item["id"] for item in json_repo.get_recent_memories(limit=2)]
                sqlite_recent = [item["id"] for item in sqlite_repo.get_recent_memories(limit=2)]
                self.assertEqual(json_recent, sqlite_recent)

    def test_sqlite_query_candidates_filters(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            sqlite_file = Path(tmp_dir) / "memory_store.db"
            repo = memories.SqliteMemoryRepository(sqlite_file)
            seed_and_append(repo, _sample_records())

            filters = CandidateFilters(
                recency_days=None,
                session_id="s1",
                session_bias=True,
                memory_types=["decision"],
                mode="learnings",
                min_reliability=0.5,
            )
            candidates = repo.query_candidates(filters)
            self.assertEqual(len(candidates), 1)
            self.assertEqual(candidates[0]["id"], "s1:1:0")
            self.assertEqual(candidates[0]["scene_id"], "s1:scene:e-1")

    def test_retrieve_memories_preserves_full_sqlite_candidate_payload(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            sqlite_file = Path(tmp_dir) / "memory_store.db"
            repo = memories.SqliteMemoryRepository(sqlite_file)
            record = {
                **_sample_records()[0],
                "h": 0.25,
                "tau": 0.75,
                "outgoing_weights": {"s1:2:0": 0.4},
                "incoming_weights": {"s0:9:0": 0.2},
            }
            seed_and_append(repo, [record])
            settings = {
                "retrieval_top_k": 1,
                "retrieval_min_similarity": 0.0,
                "retrieval_recency_days": None,
                "retrieval_session_bias": False,
                "retrieval": {"min_reliability": 0.0},
                "retrieval_dedup": {"enabled": False},
                "retrieval_selection": {"enabled": False},
            }

            with patch(
                "app.retrieval_pipeline.config.load_settings",
                return_value=settings,
            ), patch(
                "app.retrieval_pipeline.retriever.embed",
                return_value=[np.array([1.0, 0.0, 0.5], dtype=np.float32)],
            ):
                hits = retrieve_memories(
                    "idempotency",
                    repository=repo,
                    top_k=1,
                    min_similarity=0.0,
                )

            self.assertEqual(len(hits), 1)
            memory = hits[0]["memory"]
            self.assertEqual(memory["provenance"], {"user": "u1", "assistant": "a1"})
            self.assertEqual(memory["h"], 0.25)
            self.assertEqual(memory["tau"], 0.75)
            self.assertEqual(memory["outgoing_weights"], {"s1:2:0": 0.4})
            self.assertEqual(memory["incoming_weights"], {"s0:9:0": 0.2})
            self.assertIsNone(memory["embedding"])
            self.assertEqual(memory["_embedding_dim"], 3)
            self.assertEqual(memory["_embedding_dtype"], "f32")
            self.assertNotIn("_retrieval_repository", memory)

    def test_retrieve_memories_hydrates_sqlite_candidates_on_early_returns(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            sqlite_file = Path(tmp_dir) / "memory_store.db"
            repo = memories.SqliteMemoryRepository(sqlite_file)
            seed_and_append(repo, [_sample_records()[0]])
            settings = {
                "retrieval_top_k": 1,
                "retrieval_min_similarity": 0.0,
                "retrieval_recency_days": None,
                "retrieval_session_bias": False,
                "retrieval": {"min_reliability": 0.0},
                "retrieval_dedup": {"enabled": False},
                "retrieval_selection": {"enabled": False},
            }

            with patch(
                "app.retrieval_pipeline.config.load_settings",
                return_value=settings,
            ):
                date_only_hits = retrieve_memories(
                    "",
                    repository=repo,
                    top_k=1,
                    min_similarity=0.0,
                )

            with patch(
                "app.retrieval_pipeline.config.load_settings",
                return_value=settings,
            ), patch(
                "app.retrieval_pipeline.retriever.embed",
                side_effect=ConnectionError("embedding unavailable"),
            ):
                fallback_hits = retrieve_memories(
                    "idempotency",
                    repository=repo,
                    top_k=1,
                    min_similarity=0.0,
                )

            expected_provenance = {"user": "u1", "assistant": "a1"}
            self.assertEqual(date_only_hits[0]["memory"]["provenance"], expected_provenance)
            self.assertEqual(fallback_hits[0]["memory"]["provenance"], expected_provenance)
            self.assertNotIn("_retrieval_repository", date_only_hits[0]["memory"])
            self.assertNotIn("_retrieval_repository", fallback_hits[0]["memory"])

    def test_sqlite_db_has_human_readable_metadata_and_memory_view(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            sqlite_file = Path(tmp_dir) / "memory_store.db"
            repo = memories.SqliteMemoryRepository(sqlite_file)
            seed_and_append(repo, _sample_records())

            with sqlite_connection(sqlite_file) as conn:
                conn.row_factory = sqlite3.Row
                metadata = {row["key"]: row["value"] for row in conn.execute("SELECT key, value FROM metadata")}
                row = conn.execute("SELECT * FROM readable_memories WHERE memory_id = ?", ("s1:1:0",)).fetchone()

            self.assertEqual(metadata["schema_name"], "titan_memory_store")
            self.assertEqual(metadata["storage_model"], "scene_first")
            self.assertEqual(metadata["portable_unit"], "memory_store.db")
            self.assertIsNotNone(row)
            assert row is not None
            self.assertEqual(row["conversation_id"], "s1")
            self.assertEqual(row["memory_text"], "Use event_id + session_id for idempotency.")

    def test_locked_sqlite_backend_does_not_fall_back_to_empty_json(self):
        memories._REPO_CACHE = None
        memories._REPO_CACHE_KEY = None

        with patch.object(memories, "_resolve_backend", return_value="sqlite"), patch.object(
            memories,
            "_resolve_sqlite_path",
            return_value=Path("/tmp/locked-memory-store.db"),
        ), patch.object(memories, "_resolve_read_fallback", return_value="json"), patch.object(
            memories,
            "SqliteMemoryRepository",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            with self.assertRaises(sqlite3.OperationalError):
                memories.get_memory_repository()

    def test_json_to_sqlite_migration_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            json_file = tmp_path / "memories.json"
            sqlite_file = tmp_path / "memory_store.db"
            records = _sample_records()

            with patch.object(memories, "MEMORIES_FILE", json_file):
                memories.write_json(json_file, records)
                first = memories.migrate_json_to_sqlite(sqlite_path=sqlite_file)
                second = memories.migrate_json_to_sqlite(sqlite_path=sqlite_file)
                repo = memories.SqliteMemoryRepository(sqlite_file)

            self.assertEqual(first["inserted"], 2)
            self.assertEqual(first["updated"], 0)
            self.assertEqual(first["skipped"], 0)
            self.assertEqual(second["inserted"], 0)
            self.assertEqual(second["updated"], 2)
            self.assertEqual(repo.get_memory_count(), 2)
            with sqlite_connection(sqlite_file, read_only=True) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM memories WHERE verification_status='legacy_unprovable'").fetchone()[0], 2)


if __name__ == "__main__":
    unittest.main()
