import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("TITAN_DEDUP_ENABLED", "false")

import pytest


def pytest_configure(config):
    """Keep a parallel worker's default store out of the shared checkout."""
    if hasattr(config, "workerinput"):
        workspace = tempfile.TemporaryDirectory(prefix="titan-pytest-", ignore_cleanup_errors=True)
        config.add_cleanup(workspace.cleanup)
        os.environ.update(TITAN_HOME=workspace.name, TITAN_BASE_DIR=workspace.name)


@pytest.fixture(autouse=True)
def _reset_process_read_state():
    """Give every test a fresh read session, read cache and query-vector cache."""

    from app.embedding.embedder import clear_query_embedding_cache
    from app.runtime.read_cache import reset_read_cache
    from app.runtime.read_session import reset_read_session

    reset_read_session()
    reset_read_cache()
    clear_query_embedding_cache()
    yield
    reset_read_session()
    reset_read_cache()
    clear_query_embedding_cache()
