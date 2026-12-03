from tests.provenance_fixture import seed_and_append
import asyncio
from unittest.mock import Mock

import numpy as np

from app.retrieval_pipeline import federated, retriever
from app.runtime.context import get_runtime_context
from app.storage.memories import SqliteMemoryRepository, get_memory_repository
from app.storage.scenes import SqliteSceneRepository
from entrypoints import mcp_server
from tests.test_storage_integrity import _memory


def test_cards_search_retries_embedding_after_a_keyword_fallback(tmp_path, monkeypatch):
    for name in ("TITAN_HOME", "TITAN_BASE_DIR", "TITAN_SHARED_HOME"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv("TITAN_MEMORY_BACKEND", "sqlite")
    monkeypatch.setenv("TITAN_MEMORY_DB_PATH", str(tmp_path / "memories.db"))
    context = get_runtime_context()
    monkeypatch.setattr(mcp_server, "_RUNTIME_CONTEXT", context)
    mcp_server._open_active_stores()
    fact = "Use the stable event ID."
    seed_and_append(get_memory_repository(), [_memory(fact, embedding=[1.0, 0.0])])

    def embed_queries(texts):
        return [np.array([1.0, 0.0]) for _ in texts]

    provider = Mock(side_effect=ConnectionError("provider is temporarily unavailable"))
    monkeypatch.setattr(retriever, "embed", provider)

    async def search():
        return await mcp_server.query_memories(
            query="stable event ID", detail="cards", force_full=True, sources=[context.agent_name],
        )

    first = asyncio.run(search())
    assert fact in first["brief"]
    assert provider.call_count == 1

    provider.side_effect = embed_queries
    second = asyncio.run(search())
    third = asyncio.run(search())
    assert provider.call_count == 2
    assert fact in second["brief"]
    assert third == second


def test_cards_search_retries_an_unreadable_namespace(tmp_path, monkeypatch):
    for name in ("TITAN_HOME", "TITAN_BASE_DIR", "TITAN_SHARED_HOME"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv("TITAN_AGENT_NAME", "codex")
    monkeypatch.setenv("TITAN_MEMORY_BACKEND", "sqlite")
    monkeypatch.setenv("TITAN_MEMORY_DB_PATH", str(tmp_path / "memories.db"))
    context = get_runtime_context()
    monkeypatch.setattr(mcp_server, "_RUNTIME_CONTEXT", context)
    mcp_server._open_active_stores()
    active_fact = "Use the stable event ID."
    foreign_fact = "The stable event ID belongs to the source."
    seed_and_append(get_memory_repository(), [_memory(active_fact, embedding=[1.0, 0.0])])
    foreign_path = federated.namespace_memory_db_path("pi", tmp_path)
    seed_and_append(SqliteMemoryRepository(foreign_path), [_memory(foreign_fact, embedding=[1.0, 0.0])])
    SqliteSceneRepository(foreign_path)
    monkeypatch.setattr(retriever, "embed", lambda texts: [np.array([1.0, 0.0]) for _ in texts])

    open_store = federated._memory_repository_for_path
    attempts = Mock(side_effect=[OSError("temporarily unreadable"), open_store(foreign_path)])
    monkeypatch.setattr(federated, "_memory_repository_for_path", attempts)

    async def search():
        return await mcp_server.query_memories(
            query="stable event ID", detail="cards", force_full=True, sources=[context.agent_name, "pi"],
        )

    first = asyncio.run(search())
    assert active_fact in first["brief"]
    assert foreign_fact not in first["brief"]
    second = asyncio.run(search())
    assert active_fact in second["brief"]
    assert foreign_fact in second["brief"]
    assert asyncio.run(search()) == second
    assert attempts.call_count == 2
