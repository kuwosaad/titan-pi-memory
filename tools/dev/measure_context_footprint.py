"""Measure how much text the Titan MCP read tools put into an agent's context.

Runs a typical read sequence against an existing store and prints JSON:
characters (and tokens) returned per call, tool-schema size for the active
profile, a simulated prompt-cache metric, and search latency cold versus warm.
Each phase runs in a fresh subprocess so one phase's caches and session state
cannot leak into another. Nothing is sent over the network except to the
store's own embedding provider.

Point it at a copy of a store: searches may write retrieval bookkeeping.

    python3 tools/dev/measure_context_footprint.py \\
        --store-home /path/to/copy/agents/opencode --agent opencode \\
        [--read-format cards|legacy] [--repo /other/checkout]

The script only uses tool names and parameters present in older releases too,
so the same file can measure an older checkout via ``--repo``.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import inspect
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Optional

DEFAULT_QUERIES = (
    "Titan MCP server tool profile decision",
    "graph UI brightness experiment",
    "setup wizard model configuration",
)
SKILL_PATH = Path("integrations") / "codex_titan_plugin" / "skills" / "titan-memory-workflow" / "SKILL.md"
_SCENE_POINTER = re.compile(r"scene=(\S+)(?:.*?agent=(\S+))?")


def _serialize(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _chars(payload: Any) -> int:
    return len(_serialize(payload))


def _token_counter() -> tuple[Callable[[str], int], str]:
    """A local tokenizer when one is installed and cached, else chars/4."""

    try:
        import tiktoken  # type: ignore

        cache = os.getenv("TIKTOKEN_CACHE_DIR") or os.getenv("DATA_GYM_CACHE_DIR")
        if cache and any(Path(cache).iterdir()):
            encoding = tiktoken.get_encoding("cl100k_base")
            return (lambda text: len(encoding.encode(text))), "tiktoken cl100k_base"
    except Exception:
        pass
    return (lambda text: (len(text) + 3) // 4), "estimate: characters / 4"


def _top_scene(payload: Any, active_agent: str) -> Optional[tuple[str, Optional[str]]]:
    """First scene pointer in a search result, as (scene_id, foreign source or None)."""

    if not isinstance(payload, dict):
        return None
    for key in ("scene_refs", "memories"):
        for item in payload.get(key) or []:
            if isinstance(item, dict) and item.get("scene_id"):
                source = item.get("source_agent")
                return str(item["scene_id"]), (source if source and source != active_agent else None)
    for line in str(payload.get("brief") or "").splitlines():
        match = _SCENE_POINTER.search(line)
        if match:
            return match.group(1), match.group(2)
    return None


async def _open_scene(server: Any, pointer: tuple[str, Optional[str]]) -> Any:
    scene_id, source = pointer
    if source:
        return await server.get_scene_context(scene_id, source_agent=source)
    return await server.get_scene_context(scene_id)


async def _fixed_prefix(repo: Path) -> str:
    """What an agent resends on every turn: tool schemas plus the workflow skill."""

    from entrypoints import mcp_server

    tools = await mcp_server.server.list_tools()
    schema = _serialize([tool.model_dump(mode="json", exclude_none=True) for tool in tools])
    skill = (repo / SKILL_PATH).read_text(encoding="utf-8") if (repo / SKILL_PATH).is_file() else ""
    return schema + "\n" + skill


def _common_prefix(left: str, right: str) -> int:
    limit = min(len(left), len(right))
    index = 0
    while index < limit and left[index] == right[index]:
        index += 1
    return index


def _simulated_cache(prefix: str, results: list[str], count: Callable[[str], int]) -> dict:
    """Append-only transcript; request i = prefix + results[0..i]."""

    requests = []
    transcript = prefix
    for result in results:
        transcript = transcript + "\n" + result
        requests.append(transcript)
    shares, total, non_reusable = [], 0, 0
    previous = None
    for request in requests:
        tokens = count(request)
        reusable = count(request[:_common_prefix(previous, request)]) if previous is not None else 0
        if previous is not None:
            shares.append(reusable / tokens if tokens else 0.0)
        total += tokens
        non_reusable += tokens - reusable
        previous = request
    return {
        "label": "simulated (no provider call)",
        "requests": len(requests),
        "prefix_tokens": count(prefix),
        "mean_reusable_prefix_share": round(sum(shares) / len(shares), 4) if shares else None,
        "total_input_tokens": total,
        "total_non_reusable_tokens": non_reusable,
    }


async def _sequence_phase(queries: list[str], repo: Path) -> dict:
    from entrypoints import mcp_server

    count, tokenizer = _token_counter()
    agent = mcp_server._RUNTIME_CONTEXT.agent_name
    steps, results = [], []

    async def record(tool: str, label: str, call, target: Optional[str] = None) -> Any:
        payload = await call
        text = _serialize(payload)
        results.append(text)
        step = {"tool": tool, "label": label, "chars": len(text), "tokens": count(text),
                "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]}
        if target:
            step["target"] = target
        steps.append(step)
        return payload

    pointers = []
    for query in queries:
        payload = await record("query_memories", query, mcp_server.query_memories(query=query))
        pointers.append(_top_scene(payload, agent))
    for query, pointer in zip(queries, pointers):
        if pointer:
            await record("get_scene_context", f"top scene of: {query}", _open_scene(mcp_server, pointer), pointer[0])
    await record("query_memories", f"repeat: {queries[0]}", mcp_server.query_memories(query=queries[0]))
    if pointers and pointers[0]:
        await record("get_scene_context", f"repeat top scene of: {queries[0]}",
                     _open_scene(mcp_server, pointers[0]), pointers[0][0])

    def total(key: str, predicate) -> int:
        return sum(step[key] for step in steps if predicate(step))

    prefix = await _fixed_prefix(repo)
    return {
        "tokenizer": tokenizer,
        "steps": steps,
        "total_chars": total("chars", lambda step: True),
        "total_tokens": total("tokens", lambda step: True),
        "search_chars": total("chars", lambda step: step["tool"] == "query_memories"),
        "scene_chars": total("chars", lambda step: step["tool"] == "get_scene_context"),
        "repeat_chars": total("chars", lambda step: step["label"].startswith("repeat")),
        "simulated_prompt_cache": _simulated_cache(prefix, results, count),
        "fixed_prefix_sha256": hashlib.sha256(prefix.encode("utf-8")).hexdigest(),
    }


async def _schema_phase(queries: list[str], repo: Path) -> dict:
    from entrypoints import mcp_server

    count, tokenizer = _token_counter()
    tools = await mcp_server.server.list_tools()
    dumped = [tool.model_dump(mode="json", exclude_none=True) for tool in tools]
    prefix = await _fixed_prefix(repo)
    return {
        "profile": os.getenv("TITAN_MCP_TOOL_PROFILE", "core"),
        "tool_count": len(tools),
        "chars": _chars(dumped),
        "tokens": count(_serialize(dumped)),
        "tokenizer": tokenizer,
        "per_tool": {item["name"]: _chars(item) for item in dumped},
        "query_memories_params": list(inspect.signature(mcp_server.query_memories).parameters),
        "fixed_prefix_chars": len(prefix),
        "fixed_prefix_sha256": hashlib.sha256(prefix.encode("utf-8")).hexdigest(),
    }


async def _latency_phase(queries: list[str], repo: Path) -> dict:
    from entrypoints import mcp_server
    from app.storage.memories import get_memory_repository
    from app.storage.scenes import get_scene_repository

    # A serving process has opened (and migrated) its stores before the first
    # search; do the same so only search work is timed.
    get_memory_repository()
    get_scene_repository()

    async def timed(**kwargs) -> float:
        start = time.perf_counter()
        await mcp_server.query_memories(**kwargs)
        return round((time.perf_counter() - start) * 1000, 1)

    first = await timed(query=queries[0])
    repeat = await timed(query=queries[0])
    # A different limit misses any result cache but reuses the query vector.
    other_limit = await timed(query=queries[0], limit=7)
    new_query = await timed(query=queries[1]) if len(queries) > 1 else None
    return {
        "first_call_ms": first,
        "identical_repeat_ms": repeat,
        "same_query_other_limit_ms": other_limit,
        "warm_process_new_query_ms": new_query,
    }


_PHASES = {"sequence": _sequence_phase, "schema": _schema_phase, "latency": _latency_phase}


def _phase_env(args: argparse.Namespace) -> dict:
    store_home = Path(args.store_home).expanduser().resolve()
    env = dict(os.environ)
    env.update({"TITAN_HOME": str(store_home), "TITAN_AGENT_NAME": args.agent})
    if store_home.parent.name == "agents":
        env["TITAN_SHARED_HOME"] = str(store_home.parent.parent)
    if args.profile:
        env["TITAN_MCP_TOOL_PROFILE"] = args.profile
    if args.read_format:
        env["TITAN_MCP_READ_FORMAT"] = args.read_format
    return env


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--store-home", required=True, help="agent home, e.g. <titan>/agents/<agent> (use a copy)")
    parser.add_argument("--agent", required=True, help="agent name owning the store")
    parser.add_argument("--query", action="append", dest="queries", help="search query (repeatable)")
    parser.add_argument("--profile", choices=["core", "full"], help="TITAN_MCP_TOOL_PROFILE for the schema count")
    parser.add_argument("--read-format", choices=["cards", "legacy"],
                        help="TITAN_MCP_READ_FORMAT (ignored by checkouts without read formats)")
    parser.add_argument("--repo", default=str(Path(__file__).resolve().parents[2]),
                        help="Titan checkout to measure (defaults to this one)")
    parser.add_argument("--_phase", choices=sorted(_PHASES), help=argparse.SUPPRESS)
    args = parser.parse_args()
    queries = list(args.queries or DEFAULT_QUERIES)
    repo = Path(args.repo).expanduser().resolve()

    if args._phase:
        # Child process: the environment already names the store.
        sys.path.insert(0, str(repo))
        os.chdir(repo)
        print(json.dumps(asyncio.run(_PHASES[args._phase](queries, repo)), ensure_ascii=False))
        return 0

    env = _phase_env(args)
    results: dict[str, Any] = {
        "repo": str(repo),
        "store_home": env["TITAN_HOME"],
        "agent": args.agent,
        "read_format": args.read_format or "default",
        "queries": queries,
    }
    for phase in ("sequence", "schema", "latency"):
        command = [sys.executable, str(Path(__file__).resolve()), "--store-home", args.store_home,
                   "--agent", args.agent, "--repo", str(repo), "--_phase", phase]
        for query in queries:
            command += ["--query", query]
        completed = subprocess.run(command, env=env, capture_output=True, text=True, check=False)
        if completed.returncode != 0:
            results[phase] = {"error": completed.stderr.strip().splitlines()[-1:] or ["failed"]}
            continue
        results[phase] = json.loads(completed.stdout.strip().splitlines()[-1])
    sequence, schema = results.get("sequence", {}), results.get("schema", {})
    if "fixed_prefix_sha256" in sequence and "fixed_prefix_sha256" in schema:
        results["fixed_prefix_identical_across_processes"] = (
            sequence["fixed_prefix_sha256"] == schema["fixed_prefix_sha256"]
        )
    print(json.dumps(results, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
