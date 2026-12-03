from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import os
import threading
from datetime import date
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Annotated, Any, Optional

import yaml
from mcp.server import FastMCP
from mcp.server.fastmcp import Context
from pydantic import Field, ValidationError

ROOT_DIR = Path(__file__).resolve().parent.parent
_default_home = ROOT_DIR if (ROOT_DIR / ".git").exists() else (Path.home() / ".titan-memory")
sys.path.insert(0, str(ROOT_DIR))

from app.runtime.context import get_runtime_context, hydrate_process_environment
from app.runtime.mcp_tools import CORE_MCP_TOOLS

_RUNTIME_CONTEXT = get_runtime_context(root_dir=ROOT_DIR, default_home=_default_home)
hydrate_process_environment(_RUNTIME_CONTEXT)
TITAN_HOME = _RUNTIME_CONTEXT.titan_home
os.environ.setdefault("TITAN_BASE_DIR", str(_RUNTIME_CONTEXT.base_dir))


from app.graph.adapter import inspect_memory_clusters, analyze_memory_clusters
from app.patterns import adapter as patterns_api
from app.patterns.errors import PatternError
from app.patterns.adapter import export_pattern_bundle, import_pattern_bundle
from app.retrieval_pipeline.cards import (
    DEFAULT_SCENE_CHARS,
    card_from_memory,
    memory_key,
    neighbor_header,
    render_cards,
    render_scene,
)
from app.runtime.read_cache import freeze, get_read_cache, store_fingerprint
from app.runtime.conversation_epoch import epoch_path, read_epoch
from app.runtime.read_session import ReadSession, SceneDelivery, already_returned, get_read_session
from app.save_pipeline.pipeline import (
    get_scene_context as build_scene_context,
    get_scene_neighbors,
    handle_trace_packet,
    ingest_trace_event,
    retrieve_memory_brief,
    scene_references_from_memories,
    serialize_public_memory,
)
from app.storage.memories import get_memory_count, get_recent_memories as load_recent_memories, get_memory_repository
from app.storage.models import TraceEvent, TracePacketRequest, TraceToolCall
from app.storage.traces import sanitize_trace_value
from app.security.detector import sanitize, strict_mode
from app.save_pipeline.auto_ingest import _auto_ingest_loop
from integrations.codex_titan_plugin.pending_recovery import (
    inspect_codex_stop_hook,
    pending_recovery_enabled,
    recover_one_pending_turn,
    recover_pending_sessions,
)


DEFAULT_RECENT_CHARS = 2000
UNBOUNDED_CHARS = 10**9

server = FastMCP("titan-memory")


def _mcp_pattern_call(fn, *args, **kwargs) -> dict:
    """Translate framework-neutral Pattern errors into stable MCP payloads."""

    try:
        return fn(*args, **kwargs)
    except PatternError as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {"error": str(exc.detail)}
        return {**detail, "status_code": exc.status_code}


def _mcp_bad_request(exc: Exception) -> dict:
    """Keep malformed pattern tool arguments on the stable MCP error shape."""

    return {"error": str(exc), "status_code": 400}


def _normalize_tool_calls(tool_calls: Optional[list[dict]]) -> list[TraceToolCall]:
    if not tool_calls:
        return []
    normalized = []
    for call in tool_calls:
        name = call.get("name") or "unknown"
        raw_args = call.get("args")
        args = raw_args if isinstance(raw_args, dict) else {}
        result = call.get("result")
        normalized.append(TraceToolCall(name=name, args=dict(args), result=result))
    return normalized


def _parse_string_list(value: Any) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return []
        if raw.startswith("["):
            loaded = json.loads(raw)
            if not isinstance(loaded, list):
                raise ValueError("expected a JSON list")
            return [str(item) for item in loaded if str(item)]
        return [item for item in (part.strip() for part in raw.replace("\n", ",").split(",")) if item]
    if isinstance(value, (list, tuple, set)):
        return [str(item) for item in value if str(item)]
    return [str(value)]


def _parse_evidence_json(value: Any) -> list[dict]:
    if value is None or value == "":
        return []
    loaded = json.loads(value) if isinstance(value, str) else value
    if not isinstance(loaded, list):
        raise ValueError("evidence_json must be a JSON list")
    if not all(isinstance(item, dict) for item in loaded):
        raise ValueError("evidence_json items must be JSON objects")
    return loaded


@server.tool()
async def store_trace_packet(
    goal: str,
    thoughts: Optional[str] = None,
    tool_calls: Optional[list[dict]] = None,
    outcome: str = "",
    session_id: Optional[str] = None,
    event_id: Optional[str] = None,
    save_intent: Optional[bool] = None,
    intent_phrase: Optional[str] = None,
    context: Optional[dict] = None,
    max_text_chars: Annotated[Optional[int], Field(ge=1, le=12_000)] = None,
) -> dict:
    """Save a trace. When provided, cap goal and outcome after redacting secrets."""
    # Check full input before truncation or redaction, otherwise strict mode
    # would see only placeholders and could not block the original packet.
    blocked = strict_mode() and bool(sanitize([goal, thoughts, tool_calls, outcome, intent_phrase, context])[1])
    if max_text_chars is not None and not blocked:
        goal = sanitize_trace_value(goal).strip()[:max_text_chars].rstrip()
        outcome = sanitize_trace_value(outcome).strip()[:max_text_chars].rstrip()
    req = TracePacketRequest(
        goal=goal,
        thoughts=thoughts,
        tool_calls=_normalize_tool_calls(tool_calls),
        outcome=outcome,
        session_id=session_id,
        event_id=event_id,
        save_intent=save_intent,
        intent_phrase=intent_phrase,
        context=context,
    )
    return handle_trace_packet(req)


@server.tool()
async def store_trace_event(
    session_id: str,
    event_id: str,
    event_type: str,
    payload: Optional[dict] = None,
    ts: Optional[str] = None,
    schema_version: str = "v1",
) -> dict:
    req = TraceEvent(
        session_id=session_id,
        event_id=event_id,
        event_type=event_type,
        payload=payload or {},
        ts=ts,
        schema_version=schema_version,
    )
    return ingest_trace_event(req)


def _serialize_memory(mem: Any) -> dict:
    return serialize_public_memory(mem)


def _store_version() -> tuple:
    """Identify the current contents of every store a read can touch."""

    paths = [
        _RUNTIME_CONTEXT.memory_db_path.parent,
        _RUNTIME_CONTEXT.base_dir / "out" / "memories",
        _RUNTIME_CONTEXT.settings_path,
    ]
    if _RUNTIME_CONTEXT.embedding_config_path is not None:
        paths.append(_RUNTIME_CONTEXT.embedding_config_path)
    agents_dir = _RUNTIME_CONTEXT.shared_home / "agents"
    if agents_dir.is_dir():
        paths.extend(sorted(child / "out" / "memories" for child in agents_dir.iterdir() if child.is_dir()))
    return store_fingerprint(dict.fromkeys(paths))


def _cached_read(fn, on_hit=None, /, *args, store_version=None, **kwargs):
    """Reuse a read-only lookup until any store changes.

    The callable is part of the key, and the date bounds relative-date queries.
    ``on_hit`` replays the lookup's bookkeeping when a cached value is reused.
    """

    from app.retrieval_pipeline.retriever import track_retrieval_degradation

    version = _store_version() if store_version is None else store_version
    key = (fn, version, date.today().isoformat(), freeze(args), freeze(kwargs))
    with track_retrieval_degradation() as status:
        return get_read_cache().get_or_compute(
            key, lambda: fn(*args, **kwargs), cacheable=lambda _: not status.degraded, on_hit=on_hit,
        )


def _cached_neighbors(owner: str, scene: dict, neighbors: int, store_version: tuple) -> list:
    """Adjacent scenes, cached under small identifiers rather than the scene body."""

    key = (
        get_scene_neighbors,
        store_version,
        date.today().isoformat(),
        owner,
        str(scene.get("scene_id") or ""),
        str(scene.get("session_id") or ""),
        neighbors,
    )
    return get_read_cache().get_or_compute(key, lambda: get_scene_neighbors(scene, neighbors))


READ_FORMATS = ("cards", "legacy")
LEGACY_DEFAULT_LIMIT = 20


def _read_format() -> str:
    """Default response format of the read tools.

    ``TITAN_MCP_READ_FORMAT`` (or settings ``mcp_read_format``) selects
    ``cards`` (default) or ``legacy``. Doctor reports the value in effect.
    """

    raw = os.getenv("TITAN_MCP_READ_FORMAT") or _RUNTIME_CONTEXT.settings.get("mcp_read_format") or "cards"
    value = str(raw).strip().lower()
    return value if value in READ_FORMATS else "cards"


def _read_session(ctx: Optional[Context]) -> ReadSession:
    """Read state for the calling connection, reset at conversation boundaries."""

    connection = None
    if ctx is not None:
        try:
            connection = ctx.session
        except Exception:
            connection = None
    session = get_read_session(connection)
    session.touch(read_epoch(epoch_path(_RUNTIME_CONTEXT.trace_dir)))
    return session


def _finish_read(payload: dict, session: ReadSession, *, annotate: bool = True) -> dict:
    """Count delivered text; new formats also get the budget note once due.

    Legacy-shaped payloads are counted but never changed.
    """

    session.record_chars(len(json.dumps(payload, ensure_ascii=False, default=str)))
    footer = session.budget_footer() if annotate else None
    if footer:
        payload["note"] = footer
    return payload


def _mark_delivered_memories(session: ReadSession, memories: list) -> None:
    for memory in memories:
        if isinstance(memory, dict):
            session.mark_memory(memory_key(memory, _RUNTIME_CONTEXT.agent_name))


def _replay_pattern_applications(query: str):
    """Record pattern use again when a cached card result is reused."""

    def replay(result: dict) -> None:
        refs = result.get("pattern_refs") or []
        if refs:
            from app.patterns.retrieval import record_pattern_applications

            record_pattern_applications(query, [{"pattern": {"id": ref["id"]}} for ref in refs])

    return replay


async def _legacy_query(query, session_id, mode, sources, detail, limit, max_items, max_chars) -> dict:
    """The pre-cards query_memories, unchanged: compact brief or full records."""

    if query or detail == "compact":
        kwargs = {
            "query": query or "",
            "session_id": session_id,
            "mode": mode,
            "limit": limit,
            "include_scenes": False,
            "detail": detail,
        }
        if max_items is not None:
            kwargs["max_items"] = max_items
        if max_chars is not None:
            kwargs["max_chars"] = max_chars
        if sources is not None:
            kwargs["sources"] = sources
        payload = await asyncio.to_thread(retrieve_memory_brief, **kwargs)
        if detail == "full":
            payload["memories"] = [_serialize_memory(mem) for mem in payload.get("memories", [])]
        return payload

    kwargs = {"limit": limit, "session_id": session_id}
    if sources is not None:
        kwargs["sources"] = sources
    records = await asyncio.to_thread(load_recent_memories, **kwargs)
    memories = [_serialize_memory(mem) for mem in records]
    has_provenance = any(
        (mem.get("source_agent") if isinstance(mem, dict) else getattr(mem, "source_agent", None))
        for mem in records
    )
    if sources is not None or has_provenance:
        from app.retrieval_pipeline.federated import get_federated_recall

        scene_inputs = [
            mem if isinstance(mem, dict) else mem.model_dump()
            for mem in records
        ]
        scene_refs = await asyncio.to_thread(
            get_federated_recall(active_agent=_RUNTIME_CONTEXT.agent_name).scene_references,
            scene_inputs,
            sources=sources,
        )
    else:
        scene_refs = await asyncio.to_thread(scene_references_from_memories, memories)
    return {
        "count": len(memories),
        "memories": memories,
        "scene_refs": scene_refs,
    }


@server.tool()
async def query_memories(
    session_id: Optional[str] = None,
    limit: Optional[int] = None,
    query: Optional[str] = None,
    mode: Optional[str] = None,
    sources: Optional[list[str] | str] = None,
    detail: Optional[str] = None,
    max_items: Optional[int] = None,
    max_chars: Optional[int] = None,
    force_full: bool = False,
    ctx: Optional[Context] = None,
) -> dict:
    """Search memories; no query lists recent memories.

    detail: "cards" (two-line cards: date, kind, text; id, scene), "compact"
    (brief + pointer records) or "full" (records); the default is set by
    TITAN_MCP_READ_FORMAT. Open evidence with get_scene_context. Cards already
    returned this session come back as pointers unless force_full. A
    "related to N:" line lists source scenes linked to card N.
    """
    if detail is None:
        detail = "cards" if _read_format() == "cards" else "compact"
    limit = LEGACY_DEFAULT_LIMIT if limit is None else limit
    if detail not in ("cards", "compact", "full"):
        return _mcp_bad_request(ValueError("detail must be 'cards', 'compact', or 'full'"))
    for name, value, minimum, maximum in (("limit", limit, 1, 100), ("max_items", max_items, 0, 100), ("max_chars", max_chars, 0, 20000)):
        if value is not None and not minimum <= value <= maximum:
            return _mcp_bad_request(ValueError(f"{name} must be between {minimum} and {maximum}"))
    session = _read_session(ctx)
    if detail != "cards":
        payload = await _legacy_query(query, session_id, mode, sources, detail, limit, max_items, max_chars)
        if detail == "full":
            _mark_delivered_memories(session, payload.get("memories") or [])
        return _finish_read(payload, session, annotate=False)

    kwargs = {
        "query": query or "",
        "session_id": session_id,
        "mode": mode,
        "limit": limit,
        "include_scenes": False,
        "detail": "cards",
    }
    # The default selection is the legacy brief plus a few passages, so it is
    # bounded by construction; explicit budgets only trim the rendering.
    if max_items is not None:
        kwargs["max_items"] = max_items
    if max_chars is not None:
        kwargs["max_chars"] = max_chars
    if sources is not None:
        kwargs["sources"] = sources
    result = await asyncio.to_thread(
        _cached_read, retrieve_memory_brief, _replay_pattern_applications(query or ""), **kwargs
    )
    cards = result.get("cards") or []
    pattern_brief = result.get("pattern_brief") or ""
    pattern_refs = result.get("pattern_refs") or []
    if max_chars is None:
        card_chars = UNBOUNDED_CHARS
    else:
        # An explicit budget covers patterns and cards together.
        card_chars = max(0, max_chars - len(pattern_brief) - 2) if pattern_brief else max_chars
    text, delivered, shown = render_cards(
        cards,
        active_agent=_RUNTIME_CONTEXT.agent_name,
        max_items=len(cards) if max_items is None else max(0, max_items - len(pattern_refs)),
        max_chars=card_chars,
        is_seen=None if force_full else session.memory_seen,
    )
    for key in delivered:
        session.mark_memory(key)
    parts = [pattern_brief, text or result.get("notice") or ""]
    brief = "\n\n".join(part for part in parts if part)
    if shown == len(cards):
        related = "\n".join(line["text"] for line in result.get("related_lines") or [])
        if related and (max_chars is None or len(brief) + 2 + len(related) <= max_chars):
            brief = "\n\n".join(part for part in (brief, related) if part)
    payload = {"count": shown, "brief": brief}
    if pattern_refs:
        payload["pattern_refs"] = pattern_refs
    return _finish_read(payload, session)


@server.tool()
async def get_recent_memories(
    session_id: Optional[str] = None,
    limit: Optional[int] = None,
    sources: Optional[list[str] | str] = None,
    detail: Optional[str] = None,
    max_chars: Optional[int] = None,
    force_full: bool = False,
    ctx: Optional[Context] = None,
) -> dict:
    """List recent memories, newest first: detail "cards" or "full" records.

    The default is set by TITAN_MCP_READ_FORMAT.
    """
    if detail is None:
        detail = "cards" if _read_format() == "cards" else "full"
    limit = LEGACY_DEFAULT_LIMIT if limit is None else limit
    if detail not in ("cards", "full"):
        return _mcp_bad_request(ValueError("detail must be 'cards' or 'full'"))
    if not 1 <= limit <= 100:
        return _mcp_bad_request(ValueError("limit must be between 1 and 100"))
    if max_chars is not None and not 0 <= max_chars <= 20000:
        return _mcp_bad_request(ValueError("max_chars must be between 0 and 20000"))
    session = _read_session(ctx)
    kwargs = {"limit": limit, "session_id": session_id}
    if sources is not None:
        kwargs["sources"] = sources
    records = await asyncio.to_thread(load_recent_memories, **kwargs)
    memories = [_serialize_memory(mem) for mem in records]
    if detail == "full":
        _mark_delivered_memories(session, memories)
        return _finish_read({"count": len(memories), "memories": memories}, session, annotate=False)
    text, delivered, shown = render_cards(
        [card_from_memory(memory) for memory in memories],
        active_agent=_RUNTIME_CONTEXT.agent_name,
        max_items=limit,
        max_chars=DEFAULT_RECENT_CHARS if max_chars is None else max_chars,
        is_seen=None if force_full else session.memory_seen,
    )
    for key in delivered:
        session.mark_memory(key)
    return _finish_read({"count": shown, "brief": text}, session)


def _current_titan_home() -> Path:
    return _RUNTIME_CONTEXT.titan_home


def _read_env_values(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if (value.startswith('"') and value.endswith('"')) or (value.startswith("'") and value.endswith("'")):
            value = value[1:-1]
        values[key] = value
    return values


def _load_yaml(path: Path) -> dict:
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _count_agent_namespace_memories(agent_name: str, shared_home: Optional[Path] = None) -> int:
    namespace = (shared_home or (Path.home() / ".titan")) / "agents" / agent_name
    # Agent stores live below ``out/memories``; the older sibling path caused
    # doctor to report an empty namespace even when recall could read it.
    memories_dir = namespace / "out" / "memories"
    sqlite_path = memories_dir / "memory_store.db"
    if sqlite_path.exists():
        try:
            with sqlite3.connect(sqlite_path) as conn:
                row = conn.execute("SELECT COUNT(*) FROM memories").fetchone()
                return int(row[0] or 0) if row else 0
        except Exception:
            pass

    json_path = memories_dir / "memories.json"
    if json_path.exists():
        try:
            payload = json.loads(json_path.read_text(encoding="utf-8"))
            return len(payload) if isinstance(payload, list) else 0
        except Exception:
            return 0
    return 0


def _discover_agent_namespaces(shared_home: Optional[Path] = None) -> list[str]:
    """Return valid agent namespace names present in the shared Titan home."""

    from app.retrieval_pipeline.federated import discover_agent_namespaces

    return discover_agent_namespaces(shared_home)


def _default_recall_sources(agent_name: str, shared_home: Optional[Path] = None) -> list[str]:
    """Use the real federation seam so Doctor cannot drift from recall."""

    from app.retrieval_pipeline.federated import get_federated_recall

    return get_federated_recall(
        active_agent=agent_name,
        federation_root=shared_home or (Path.home() / ".titan"),
    ).sources()


def _cross_agent_memory_status(
    agent_name: str,
    current_memory_count: int,
    shared_home: Optional[Path] = None,
) -> dict:
    discovered_agents = _discover_agent_namespaces(shared_home)
    recall_sources = _default_recall_sources(agent_name, shared_home)
    other_agents = []
    for other_agent in discovered_agents:
        if other_agent == agent_name:
            continue
        count = _count_agent_namespace_memories(other_agent, shared_home)
        if count > 0:
            other_agents.append({"agent": other_agent, "memory_count": count})

    note = None
    if agent_name == "codex" and current_memory_count == 0:
        pi_count = next((item["memory_count"] for item in other_agents if item["agent"] == "pi"), 0)
        if pi_count:
            note = (
                "Codex memory is empty, but Pi has Titan memories. "
                "Default Codex recall also searches Pi memories when available."
            )

    return {
        "default_scope": agent_name,
        "default_sources": recall_sources,
        "discovered_agents": discovered_agents,
        "other_agents_with_memories": other_agents,
        "note": note,
    }


def _provider_key_status(agent_home: Path) -> dict:
    env = {
        **_read_env_values(Path.home() / ".titan" / ".env"),
        **_read_env_values(agent_home / ".env"),
        **os.environ,
    }
    config_paths = {
        "extraction": Path(env.get("TITAN_EXTRACTION_CONFIG_PATH") or ROOT_DIR / "config" / "extraction_models.yaml"),
        "embedding": Path(env.get("TITAN_EMBEDDING_CONFIG_PATH") or ROOT_DIR / "config" / "embedding_models.yaml"),
    }
    backends: dict[str, Optional[str]] = {}
    required_envs: list[str] = []
    missing_envs: list[str] = []

    for config_name, path in config_paths.items():
        cfg = _load_yaml(path.expanduser())
        current = cfg.get("current")
        backends[config_name] = current if isinstance(current, str) else None
        block = cfg.get(current) if isinstance(current, str) else None
        api_key_env = block.get("api_key_env") if isinstance(block, dict) else None
        if not isinstance(api_key_env, str) or not api_key_env:
            continue
        required_envs.append(api_key_env)
        if not env.get(api_key_env):
            missing_envs.append(api_key_env)

    required_envs = sorted(set(required_envs))
    missing_envs = sorted(set(missing_envs))
    return {
        "ok": len(missing_envs) == 0,
        "required_envs": required_envs,
        "missing_envs": missing_envs,
        "backends": backends,
        "config_paths": {name: str(path.expanduser()) for name, path in config_paths.items()},
    }


@server.tool()
async def doctor() -> dict:
    agent_name = os.getenv("TITAN_AGENT_NAME", "codex")
    agent_home = _current_titan_home()
    shared_home = Path(os.getenv("TITAN_SHARED_HOME", str(_RUNTIME_CONTEXT.shared_home))).expanduser().resolve()
    spool_dir_env = os.getenv("TITAN_SPOOL_DIR")
    if spool_dir_env:
        trace_dir = Path(spool_dir_env).expanduser()
    else:
        trace_dir = Path.home() / ".titan" / "agents" / agent_name / "traces"
    trace_files = sorted(trace_dir.glob("*.jsonl")) if trace_dir.exists() else []
    tools = await server.list_tools()
    ingest_interval = float(os.getenv("TITAN_AUTO_INGEST_INTERVAL_SECONDS", "3"))
    config_files = {
        "settings": _RUNTIME_CONTEXT.settings_path,
        "extraction_models": _RUNTIME_CONTEXT.extraction_config_path,
        "embedding_models": _RUNTIME_CONTEXT.embedding_config_path,
    }
    required_config_files = {name: bool(path and path.exists()) for name, path in config_files.items()}
    provider_keys = _provider_key_status(agent_home)
    memory_count = get_memory_count()
    memory_repository = get_memory_repository()
    agent_namespace = agent_home
    default_recall_sources = _default_recall_sources(agent_name, shared_home)
    # Recall always goes through the read-only federation seam.  Its source
    # list may contain only the active agent when no sibling namespace exists.
    default_recall_scope = "federated"
    cross_agent_memory = _cross_agent_memory_status(agent_name, memory_count, shared_home)
    active_write_workspace = {
        "agent": agent_name,
        "home": str(agent_home),
        "path": str(agent_home),
        "namespace": str(agent_namespace),
        "base_dir": str(_RUNTIME_CONTEXT.base_dir),
        "trace_dir": str(trace_dir),
        "memory_db": str(_RUNTIME_CONTEXT.memory_db_path),
    }
    pending_recovery = {
        "enabled": False,
        "pending_sessions": 0,
        "pending_events": 0,
        "recoverable_completed_turns": 0,
        "partial_turns": 0,
        "active_turns": 0,
        "missing_transcripts": 0,
        "memoryless_recovery_scenes": 0,
    }
    hook_capture = {"plugin_enabled": False, "stop_configured": False, "stop_enabled": False}
    if agent_name == "codex":
        try:
            preview = recover_pending_sessions(apply=False)
            pending_recovery.update(
                {
                    key: int(preview.get(key) or 0)
                    for key in (
                        "pending_sessions",
                        "pending_events",
                        "recoverable_completed_turns",
                        "partial_turns",
                        "active_turns",
                        "missing_transcripts",
                        "memoryless_recovery_scenes",
                    )
                }
            )
        except Exception:
            pending_recovery["inspection_failed"] = True
        pending_recovery["enabled"] = pending_recovery_enabled()
        hook_capture = inspect_codex_stop_hook()

    return {
        "agent_name": agent_name,
        "agent_home": str(agent_home),
        "agent_namespace": str(agent_namespace),
        "titan_home": str(shared_home),
        "shared_home": str(shared_home),
        "active_write_workspace": active_write_workspace,
        "write_workspace": str(agent_home),
        "default_recall": {
            "scope": default_recall_scope,
            "sources": default_recall_sources,
            "read_only": True,
        },
        # Flat aliases make the new fields easy to consume while preserving
        # the established nested report shape for existing clients.
        "default_recall_scope": default_recall_scope,
        "default_recall_sources": default_recall_sources,
        "recall_scope": default_recall_scope,
        "recall_sources": default_recall_sources,
        "trace_dir": str(trace_dir),
        "trace_dir_exists": trace_dir.exists(),
        "trace_file_count": len(trace_files),
        "memory_count": memory_count,
        "memory_backend": str(_RUNTIME_CONTEXT.memory_backend),
        "memory_capabilities": {
            "memory_store": True,
            "adapter": memory_repository.__class__.__name__,
        },
        "cross_agent_memory": cross_agent_memory,
        "mcp_tool_count": len(tools),
        "mcp_tools": [tool.name for tool in tools],
        "mcp_read_format": _read_format(),
        "auto_ingest": {
            "starts_with_mcp_server": True,
            "spool_dir": str(Path(os.getenv("TITAN_SPOOL_DIR", str(TITAN_HOME / "traces"))).expanduser()),
            "interval_seconds": ingest_interval,
        },
        "pending_recovery": pending_recovery,
        "hook_capture": hook_capture,
        "required_config_files": required_config_files,
        "settings_scope": {
            "effective_path": str(_RUNTIME_CONTEXT.settings_path),
            "agent_local": _RUNTIME_CONTEXT.settings_path.is_relative_to(_RUNTIME_CONTEXT.base_dir),
        },
        "provider_keys": provider_keys,
        "recent_trace_files_exist": len(trace_files) > 0,
        "recent_trace_files": [path.name for path in trace_files[-5:]],
    }


@server.tool()
async def inspect_clusters(
    session_id: Optional[str] = None,
    limit: int = 0,
    cluster_id: Optional[int] = None,
    detail_limit: int = 12,
) -> dict:
    return inspect_memory_clusters(session_id=session_id, limit=limit, cluster_id=cluster_id, detail_limit=detail_limit)


@server.tool()
async def analyze_clusters(
    cluster_ids: str,
    session_id: Optional[str] = None,
    limit: int = 0,
    question: Optional[str] = None,
    detail_limit: int = 8,
) -> dict:
    return analyze_memory_clusters(cluster_ids=cluster_ids, session_id=session_id, limit=limit, question=question, detail_limit=detail_limit)


@server.tool()
async def patterns_status() -> dict:
    return _mcp_pattern_call(patterns_api.get_pattern_status)


@server.tool()
async def patterns_list(status: Optional[str] = None, scope: Optional[str] = None, limit: int = 50) -> dict:
    return _mcp_pattern_call(patterns_api.list_patterns, status=status, scope=scope, limit=limit)


@server.tool()
async def pattern_get(pattern_id: str) -> dict:
    return _mcp_pattern_call(patterns_api.get_pattern, pattern_id)


@server.tool()
async def pattern_create(
    title: str,
    summary: str,
    recommended_behavior: str,
    kind: str = "other",
    scope: str = "user",
    status: str = "candidate",
    trigger_terms: Optional[str] = None,
    evidence_json: Optional[str] = None,
    confidence: float = 0.0,
    applies_when: str = "",
    does_not_apply_when: str = "",
    actionability: float = 0.0,
    retrieval_value: float = 0.0,
    canonical_key: Optional[str] = None,
    mined_run_id: Optional[str] = None,
    last_refreshed_at: Optional[str] = None,
    last_applied_at: Optional[str] = None,
    source: str = "agent",
) -> dict:
    try:
        req = patterns_api.PatternCreateRequest(
            title=title,
            kind=kind,
            scope=scope,
            status=status,
            summary=summary,
            recommended_behavior=recommended_behavior,
            trigger_terms=_parse_string_list(trigger_terms),
            evidence=_parse_evidence_json(evidence_json),
            confidence=confidence,
            applies_when=applies_when,
            does_not_apply_when=does_not_apply_when,
            actionability=actionability,
            retrieval_value=retrieval_value,
            canonical_key=canonical_key,
            mined_run_id=mined_run_id,
            last_refreshed_at=last_refreshed_at,
            last_applied_at=last_applied_at,
            source=source,
        )
    except (ValueError, ValidationError) as exc:
        return _mcp_bad_request(exc)
    return _mcp_pattern_call(patterns_api.create_pattern, req)


@server.tool()
async def pattern_accept(pattern_id: str) -> dict:
    return _mcp_pattern_call(patterns_api.accept_pattern, pattern_id)


@server.tool()
async def pattern_reject(pattern_id: str) -> dict:
    return _mcp_pattern_call(patterns_api.reject_pattern, pattern_id)


@server.tool()
async def patterns_evidence_packet(
    batch_size: Optional[int] = None,
    context_limit: Optional[int] = None,
    session_id: Optional[str] = None,
    mode: Optional[str] = None,
    packet_type: Optional[str] = None,
    processor_version: Optional[str] = None,
    processor_config_hash: Optional[str] = None,
) -> dict:
    req = patterns_api.PatternEvidencePacketRequest(
        batch_size=batch_size,
        context_limit=context_limit,
        session_id=session_id,
        mode=mode,
        packet_type=packet_type,
        processor_version=processor_version,
        processor_config_hash=processor_config_hash,
    )
    return _mcp_pattern_call(patterns_api.get_evidence_packet, req)


@server.tool()
async def patterns_mark_processed(
    memory_ids: str,
    run_id: Optional[str] = None,
    status: str = "processed",
    pattern_ids: Optional[str] = None,
    error: Optional[str] = None,
    mode: str = "incremental",
    processor_version: Optional[str] = None,
    processor_config_hash: Optional[str] = None,
) -> dict:
    try:
        req = patterns_api.PatternMarkProcessedRequest(
            memory_ids=_parse_string_list(memory_ids),
            run_id=run_id,
            status=status,
            pattern_ids=_parse_string_list(pattern_ids),
            error=error,
            mode=mode,
            processor_version=processor_version,
            processor_config_hash=processor_config_hash,
        )
    except (ValueError, ValidationError) as exc:
        return _mcp_bad_request(exc)
    return _mcp_pattern_call(patterns_api.mark_processed, req)


@server.tool()
async def patterns_export_bundle(
    path: Optional[str] = None,
    include_candidates: bool = False,
    statuses: Optional[str] = None,
    scopes: Optional[str] = None,
    include_memory_summaries: bool = True,
    include_progress: bool = True,
    limit: int = 500,
) -> dict:
    selected_statuses = _parse_string_list(statuses) or ["accepted"]
    if include_candidates and "candidate" not in selected_statuses:
        selected_statuses.append("candidate")
    bundle = export_pattern_bundle(
        statuses=selected_statuses,
        scopes=_parse_string_list(scopes),
        include_memory_summaries=include_memory_summaries,
        include_progress=include_progress,
        limit=limit,
    )
    if not path:
        return bundle

    output_path = Path(path).expanduser()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(bundle, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {
        "path": str(output_path),
        "schema": bundle.get("schema"),
        "patterns": len(bundle.get("patterns", [])),
        "evidence": len(bundle.get("evidence", [])),
    }


@server.tool()
async def patterns_import_bundle(path: str, overwrite: bool = False, mark_progress: bool = True) -> dict:
    input_path = Path(path).expanduser()
    bundle = json.loads(input_path.read_text(encoding="utf-8"))
    return import_pattern_bundle(bundle, overwrite=overwrite, import_progress=mark_progress)


async def get_scene_context(
    scene_id: str,
    source_agent: Optional[str] = None,
    detail: Optional[str] = None,
    neighbors: int = 0,
    max_chars: Optional[int] = None,
    force_full: bool = False,
    ctx: Optional[Context] = None,
) -> dict:
    """Open a scene: detail "transcript" text or "full" stored record.

    The default is set by TITAN_MCP_READ_FORMAT. neighbors=N adds headers for
    N adjacent scenes per side; max_chars bounds the transcript (0: no limit).
    Transcript repeats can return as pointers unless force_full. Full detail
    always returns the stored record.
    """
    read_format = _read_format()
    if detail is None:
        detail = "full" if read_format == "legacy" else "transcript"
    if detail not in ("transcript", "full"):
        return _mcp_bad_request(ValueError("detail must be 'transcript' or 'full'"))
    for name, value, maximum in (("neighbors", neighbors, 10), ("max_chars", max_chars, 200000)):
        if value is not None and not 0 <= value <= maximum:
            return _mcp_bad_request(ValueError(f"{name} must be between 0 and {maximum}"))
    session = _read_session(ctx)
    # The legacy format keeps the old record, uncached and without pointers.
    legacy = detail == "full" and read_format == "legacy"
    version = _store_version() if not legacy or neighbors else ()
    char_budget = DEFAULT_SCENE_CHARS if max_chars is None else max_chars
    normalized_id = str(scene_id or "").strip()
    key = (str(source_agent or _RUNTIME_CONTEXT.agent_name), normalized_id)
    dedup = detail == "transcript" and not force_full and bool(normalized_id)
    if dedup and session.scene_covered(key, version, detail, char_budget, neighbors):
        return _finish_read({"scene": already_returned(normalized_id)}, session)
    # Asking only for more neighbours must not resend a transcript already held.
    body_held = dedup and bool(neighbors) and session.scene_covered(key, version, detail, char_budget, 0)

    if legacy:
        if source_agent is None:
            payload = await asyncio.to_thread(build_scene_context, scene_id)
        else:
            payload = await asyncio.to_thread(build_scene_context, scene_id, source_agent=source_agent)
    elif source_agent is None:
        payload = await asyncio.to_thread(_cached_read, build_scene_context, None, scene_id, store_version=version)
    else:
        payload = await asyncio.to_thread(
            _cached_read, build_scene_context, None, scene_id, source_agent=source_agent, store_version=version,
        )
    scene = payload.get("scene") if isinstance(payload, dict) else None
    if not isinstance(scene, dict):
        return _finish_read(payload, session, annotate=False) if legacy else payload

    adjacent = []
    if neighbors and source_agent in (None, _RUNTIME_CONTEXT.agent_name):
        adjacent = await asyncio.to_thread(_cached_neighbors, key[0], scene, neighbors, version)
    headers = "\n".join(neighbor_header(item["scene"], item["offset"]) for item in adjacent)

    if body_held:
        result = {"scene": already_returned(normalized_id)}
        truncated = detail != "full"
    elif detail == "full":
        result = payload if legacy else dict(payload)
        truncated = False
    else:
        text, truncated = render_scene(scene, char_budget)
        result = {"scene": text}
    if headers:
        result["neighbors"] = headers
    if not legacy:
        session.mark_scene(key, version, SceneDelivery(detail, char_budget, truncated, neighbors))
    return _finish_read(result, session, annotate=not legacy)


server.tool()(get_scene_context)


def _strip_schema_titles(node: Any) -> Any:
    """Drop generated ``title`` labels; they repeat each property's own name."""

    if isinstance(node, dict):
        return {
            key: _strip_schema_titles(value)
            for key, value in node.items()
            if not (key == "title" and isinstance(value, str))
        }
    if isinstance(node, list):
        return [_strip_schema_titles(item) for item in node]
    return node


def _slim_tool_schemas() -> None:
    """Keep the fixed per-turn schema small. Argument validation is unaffected."""

    # FastMCP keeps tools in private attributes. If a release renames them,
    # keep the generated schemas rather than failing at startup.
    tools = getattr(getattr(server, "_tool_manager", None), "_tools", None)
    if not isinstance(tools, dict):
        return
    for tool in list(tools.values()):
        parameters = getattr(tool, "parameters", None)
        if isinstance(parameters, dict):
            try:
                tool.parameters = _strip_schema_titles(parameters)
            except (AttributeError, TypeError, ValueError):
                continue


def _apply_tool_profile() -> None:
    """Apply TITAN_MCP_TOOL_PROFILE (core by default, or full for all tools)."""
    profile = os.getenv("TITAN_MCP_TOOL_PROFILE", "core").strip().lower()
    if profile not in {"full", "core"}:
        raise ValueError("TITAN_MCP_TOOL_PROFILE must be 'core' or 'full'")
    if profile == "full":
        return
    # Import can occur from an existing event loop. A worker lets the public
    # async listing API run safely in either synchronous or async callers.
    with ThreadPoolExecutor(max_workers=1) as executor:
        tools = executor.submit(lambda: asyncio.run(server.list_tools())).result()
    for tool in tools:
        if tool.name not in CORE_MCP_TOOLS:
            server.remove_tool(tool.name)


_apply_tool_profile()
_slim_tool_schemas()


def _open_active_stores() -> None:
    """Open the active agent's stores before serving.

    The first open in a process migrates the schema, which rewrites the
    database file. Doing it here keeps that write from changing the store
    version under the first cached read.
    """

    from app.storage.scenes import get_scene_repository

    for opener in (get_memory_repository, get_scene_repository):
        try:
            opener()
        except Exception:
            pass


def run() -> None:
    _open_active_stores()
    spool_dir = _RUNTIME_CONTEXT.trace_dir
    ingest_interval = float(os.getenv("TITAN_AUTO_INGEST_INTERVAL_SECONDS", "3"))
    ing_stop = threading.Event()
    threading.Thread(
        target=_auto_ingest_loop,
        args=(
            ing_stop,
            spool_dir,
            ingest_interval,
            recover_one_pending_turn if _RUNTIME_CONTEXT.agent_name == "codex" else None,
        ),
        daemon=True,
        name="titan-auto-ingest",
    ).start()

    try:
        server.run("stdio")
    finally:
        ing_stop.set()


if __name__ == "__main__":
    run()
