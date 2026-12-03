from __future__ import annotations

import argparse
import asyncio
import hashlib
import getpass
import importlib.util
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sqlite3
import sys
import selectors
import threading
import time
import webbrowser
from pathlib import Path
from typing import Dict, List, Optional, TypedDict
from urllib.parse import urlencode
from uuid import uuid4

import yaml


ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

DEFAULT_AGENT_NAME = "opencode"
CODEX_AGENT_NAME = "codex"
CODEX_PLUGIN_ID = "titan-memory@titan-pi-memory"
CODEX_LEGACY_PLUGIN_IDS = (
    "titan-memory@titan-local",
    "titan-memory@titan-memory-codex",
    "titan-memory@titan-karu-lab",
)
CODEX_LEGACY_MARKETPLACE_NAMES = (
    "titan-karu-lab",
    "titan-local",
    "titan-memory-codex",
)
CODEX_PLUGIN_DIR = ROOT_DIR / "integrations" / "codex_titan_plugin"
CODEX_MARKETPLACE_DIR = Path.home() / ".titan" / "codex-marketplace"
CODEX_MARKETPLACE_PATH = CODEX_MARKETPLACE_DIR / ".agents" / "plugins" / "marketplace.json"
CODEX_MCP_TIMEOUT_SEC = 120
CLAUDE_AGENT_NAME = "claude-code"
CLAUDE_MARKETPLACE_NAME = "titan-pi-memory"
CLAUDE_PLUGIN_ID = f"titan-memory@{CLAUDE_MARKETPLACE_NAME}"
CLAUDE_PLUGIN_DIR = ROOT_DIR / "integrations" / "claude_titan_plugin"
CLAUDE_MARKETPLACE_DIR = Path.home() / ".titan" / "claude-marketplace"
CLAUDE_MARKETPLACE_PATH = CLAUDE_MARKETPLACE_DIR / ".claude-plugin" / "marketplace.json"
DEFAULT_GRAPH_PORT = 8010
_explicit_titan_home = os.getenv("TITAN_HOME")
_explicit_titan_base_dir = os.getenv("TITAN_BASE_DIR")
_default_home = Path.home() / ".titan"
TITAN_HOME = Path(_explicit_titan_home or str(_default_home)).expanduser()
os.environ.setdefault("TITAN_BASE_DIR", str(TITAN_HOME))

from app.runtime.mcp_tools import CORE_MCP_TOOLS
from app.storage.models import TracePacketRequest
from app.storage.permissions import private_mkdir, private_tree, repair_private_tree, secure_directory
from tools.cli import titan_voice as voice
from tools.opencode.install_plugin import InstallScope, install_opencode_plugin

_REQUIREMENTS_IMPORT_MAP = {
    "pyyaml": "yaml",
}


class EnvWriteResult(TypedDict):
    updated_keys: List[str]
    created: bool


class SmokeTestResult(TypedDict):
    ok: bool
    issues: List[str]
    detail: str
    ingest_status: str
    retrieval_count: int


class DoctorSummary(TypedDict):
    ok: bool
    issues: List[str]
    warnings: List[str]
    plugin_path: str
    trace_dir: str
    detail: str


class OpenCodeConfigPatchResult(TypedDict):
    ok: bool
    path: str
    backup_path: Optional[str]
    status: str
    detail: str


class CodexConfigPatchResult(TypedDict):
    ok: bool
    path: str
    backup_path: Optional[str]
    status: str
    detail: str


def _normalize_agent_name(agent: str) -> str:
    normalized = re.sub(r"[^a-z0-9]+", "-", agent.strip().lower()).strip("-")
    if not normalized:
        raise ValueError("Agent name must contain at least one letter or number.")
    return normalized


def resolve_agent_titan_home(agent: Optional[str] = None) -> Path:
    if _explicit_titan_home:
        return TITAN_HOME
    if not agent:
        return TITAN_HOME
    return TITAN_HOME / "agents" / _normalize_agent_name(agent)


def bootstrap_agent_home(agent: Optional[str] = None) -> Path:
    agent_home = resolve_agent_titan_home(agent)
    if not _explicit_titan_home:
        secure_directory(TITAN_HOME)
        if agent:
            secure_directory(TITAN_HOME / "agents")
        shared_issues = repair_private_tree(TITAN_HOME / ".env")
        if shared_issues:
            raise OSError("Cannot secure Titan data: " + "; ".join(shared_issues))
    secure_directory(agent_home)
    issues = repair_private_tree(agent_home)
    if issues:
        raise OSError("Cannot secure Titan data: " + "; ".join(issues))

    shared_env = TITAN_HOME / ".env"
    agent_env = agent_home / ".env"
    if agent and agent_home != TITAN_HOME and shared_env.exists():
        if not agent_env.exists():
            with shared_env.open("rb") as source:
                fd = os.open(agent_env, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
                with os.fdopen(fd, "wb") as target:
                    shutil.copyfileobj(source, target)
        else:
            shared_values = load_env_file(shared_env)
            agent_values = load_env_file(agent_env)
            missing_values = {key: value for key, value in shared_values.items() if value and not agent_values.get(key)}
            if missing_values:
                upsert_env_keys(agent_env, missing_values)

    return agent_home


def configure_runtime_for_agent(agent: Optional[str] = None) -> Path:
    agent_home = bootstrap_agent_home(agent)
    os.environ["TITAN_HOME"] = str(agent_home)
    os.environ["TITAN_BASE_DIR"] = str(agent_home)
    if agent:
        os.environ["TITAN_AGENT_NAME"] = _normalize_agent_name(agent)
    else:
        os.environ.pop("TITAN_AGENT_NAME", None)
    return agent_home


def resolve_agent_trace_dir(agent: Optional[str] = None) -> Path:
    return resolve_agent_titan_home(agent) / "traces"


def resolve_effective_spool_dir(agent: Optional[str] = None) -> Path:
    return Path(os.getenv("TITAN_SPOOL_DIR", str(resolve_agent_trace_dir(agent)))).expanduser()


def _normalize_yes_no(value: str) -> Optional[bool]:
    lowered = value.strip().lower()
    if lowered in {"y", "yes"}:
        return True
    if lowered in {"n", "no", ""}:
        return False
    return None


def load_env_file(path: Path) -> Dict[str, str]:
    data: Dict[str, str] = {}
    if not path.exists():
        return data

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
        data[key] = value
    return data


def _parse_env_keys_from_example(path: Path) -> List[str]:
    keys: List[str] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _ = line.split("=", 1)
        key = key.strip()
        if key:
            keys.append(key)
    return keys


def upsert_env_keys(path: Path, updates: Dict[str, str]) -> EnvWriteResult:
    updates = {k: v for k, v in updates.items() if v}
    if not updates:
        return {"updated_keys": [], "created": not path.exists()}

    existing_lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    existing_map: Dict[str, int] = {}
    key_pattern = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=")

    for idx, line in enumerate(existing_lines):
        match = key_pattern.match(line)
        if match:
            existing_map[match.group(1)] = idx

    updated_keys: List[str] = []
    for key, value in updates.items():
        rendered = f"{key}={value}"
        if key in existing_map:
            existing_lines[existing_map[key]] = rendered
        else:
            existing_lines.append(rendered)
        updated_keys.append(key)

    path.parent.mkdir(parents=True, exist_ok=True)
    payload = "\n".join(existing_lines).rstrip() + "\n"
    from app.storage.sessions import atomic_write_text

    atomic_write_text(path, payload)
    return {"updated_keys": updated_keys, "created": not bool(existing_map)}


def _load_yaml(path: Path) -> dict:
    if not path.exists():
        return {}
    content = yaml.safe_load(path.read_text(encoding="utf-8"))
    return content or {}


def _resolve_current_backend_key_env(config: dict, config_name: str) -> Dict[str, Optional[str]]:
    current = config.get("current")
    if not isinstance(current, str) or not current:
        return {"backend": None, "required_env": None, "warning": f"{config_name} current backend not set"}

    backend_cfg = config.get(current)
    if not isinstance(backend_cfg, dict):
        return {"backend": current, "required_env": None, "warning": f"{config_name} backend '{current}' missing config block"}

    env_name = backend_cfg.get("api_key_env")
    if isinstance(env_name, str) and env_name:
        return {"backend": current, "required_env": env_name, "warning": None}
    if current == "ollama":
        return {"backend": current, "required_env": None, "warning": None}
    return {
        "backend": current,
        "required_env": None,
        "warning": f"{config_name} backend '{current}' has no api_key_env; test may fail until credentials are configured",
    }


def get_required_provider_envs(root_dir: Path, env: Optional[Dict[str, str]] = None) -> Dict[str, object]:
    env = env or {}
    extraction_path = Path(env.get("TITAN_EXTRACTION_CONFIG_PATH", "")).expanduser() if env.get("TITAN_EXTRACTION_CONFIG_PATH") else root_dir / "config" / "extraction_models.yaml"
    embedding_path = Path(env.get("TITAN_EMBEDDING_CONFIG_PATH", "")).expanduser() if env.get("TITAN_EMBEDDING_CONFIG_PATH") else root_dir / "config" / "embedding_models.yaml"
    extraction_cfg = _load_yaml(extraction_path)
    embedding_cfg = _load_yaml(embedding_path)

    extraction_info = _resolve_current_backend_key_env(extraction_cfg, "extraction")
    embedding_info = _resolve_current_backend_key_env(embedding_cfg, "embedding")

    required = []
    warnings = []
    for info in (extraction_info, embedding_info):
        env_name = info.get("required_env")
        warning = info.get("warning")
        if isinstance(env_name, str):
            required.append(env_name)
        if isinstance(warning, str):
            warnings.append(warning)

    return {
        "required_envs": sorted(set(required)),
        "warnings": warnings,
        "extraction_backend": extraction_info.get("backend"),
        "embedding_backend": embedding_info.get("backend"),
        "extraction_config_path": str(extraction_path),
        "embedding_config_path": str(embedding_path),
    }


def verify_python_dependencies(requirements_path: Path) -> List[str]:
    missing: List[str] = []
    deps: List[str] = []
    saw_requirement = False
    if requirements_path.exists():
        for raw_line in requirements_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            requirement, _, marker = line.partition(";")
            if requirement.strip():
                saw_requirement = True
            if marker:
                match = re.fullmatch(r"\s*python_version\s*([<>=!]+)\s*['\"]([^'\"]+)['\"]\s*", marker)
                if match:
                    current = tuple(sys.version_info[:2])
                    target = tuple(int(part) for part in match.group(2).split(".")[:2])
                    applies = {
                        "<": current < target,
                        "<=": current <= target,
                        "==": current == target,
                        "!=": current != target,
                        ">=": current >= target,
                        ">": current > target,
                    }.get(match.group(1), True)
                    if not applies:
                        continue
            package = re.split(r"[<>=!~\[]", requirement, maxsplit=1)[0].strip()
            if package:
                deps.append(package)
    if not deps and not saw_requirement:
        deps = ["fastapi", "uvicorn", "requests", "pyyaml", "numpy", "networkx", "pydantic", "mcp"]
    for package in deps:
        module_name = _REQUIREMENTS_IMPORT_MAP.get(package.lower(), package.replace("-", "_"))
        if importlib.util.find_spec(module_name) is None:
            missing.append(package)
    return missing


AGENT_CONFIG_PATHS = {
    "opencode": [
        Path.home() / ".config" / "opencode" / "opencode.json",
        Path.home() / ".config" / "opencode" / "config.json",
    ],
    "claude-code": [
        Path.home() / ".claude" / "projects",
        Path.home() / ".config" / "claude-code" / "settings.json",
    ],
}


def _find_agent_config(agent: str) -> tuple[Optional[Path], bool]:
    """
    Find the config file for the given agent.
    Returns (path, confirmed) where confirmed=True means the user already confirmed.
    """
    normalized = _normalize_agent_name(agent)
    candidates = AGENT_CONFIG_PATHS.get(normalized, [])

    found_path: Optional[Path] = None
    for candidate in candidates:
        if candidate.exists() and candidate.is_file():
            found_path = candidate
            break

    if found_path is None:
        for candidate in candidates:
            if candidate.exists() and candidate.is_dir():
                found_path = candidate
                break

    return found_path, False


def _check_required_ollama_models(models: List[str]) -> tuple[bool, List[str]]:
    seen: set[str] = set()
    for model in models:
        if not model or model in seen:
            continue
        seen.add(model)
        ok, guidance = _check_ollama_status(model)
        if not ok:
            return ok, guidance
    return True, []


def _check_ollama_status(required_embedding_model: str = "nomic-embed-text:v1.5") -> tuple[bool, List[str]]:
    """
    Check if Ollama is running and has the required model.
    Returns (ok, guidance_lines) where guidance_lines tells the user how to fix.
    """
    import subprocess

    guidance: List[str] = []

    sock_ok = False
    try:
        with socket.create_connection(("localhost", 11434), timeout=3.0) as sock:
            sock_ok = True
    except OSError:
        pass

    if not sock_ok:
        guidance.append("I don't see Ollama running on your system.")
        guidance.append("1. Install it: brew install ollama  (Mac)")
        guidance.append("   or: curl -fsSL https://ollama.ai/install.sh | sh  (Linux)")
        guidance.append("2. Start it: ollama serve")
        guidance.append("3. Pull the model: ollama pull " + required_embedding_model)
        return False, guidance

    list_ok = False
    installed_models: List[str] = []
    try:
        result = subprocess.run(
            ["ollama", "list"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 0:
            list_ok = True
            for line in result.stdout.splitlines()[1:]:
                line = line.strip()
                if line:
                    installed_models.append(line.split()[0])
    except (subprocess.TimeoutExpired, FileNotFoundError):
        pass

    if required_embedding_model not in installed_models:
        guidance.append(f"You're running Ollama, but I need: {required_embedding_model}")
        guidance.append(f"Run: ollama pull {required_embedding_model}")
        return False, guidance

    return True, []


def _get_ollama_installed_models() -> List[str]:
    import subprocess

    try:
        with socket.create_connection(("localhost", 11434), timeout=2.0):
            pass
    except OSError:
        return []

    try:
        result = subprocess.run(["ollama", "list"], capture_output=True, text=True, timeout=8)
        if result.returncode != 0:
            return []
        models: List[str] = []
        for line in result.stdout.splitlines()[1:]:
            line = line.strip()
            if line:
                models.append(line.split()[0])
        return models
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return []


def _prompt_api_key_for_provider(provider: str, key_env: str, agent_home: Path) -> bool:
    from app.storage.sessions import BASE_DIR

    if os.environ.get(key_env):
        return True
    agent_env = _read_agent_effective_env(agent_home, {})
    if agent_env.get(key_env):
        os.environ[key_env] = agent_env[key_env]
        return True

    import tools.cli.titan_voice as voice
    value = voice.api_key_prompt(provider)
    if not value:
        voice.warn(f"I won't be able to use {provider} without a key.")
        return False
    os.environ[key_env] = value
    upsert_env_keys(agent_home / ".env", {key_env: value})
    voice.key_saved(provider)
    return True


def _ollama_model_picker(title: str, recommended: List[tuple[str, str]], agent_home: Path) -> Optional[str]:
    import subprocess
    import tools.cli.titan_voice as voice

    installed = _get_ollama_installed_models()

    options: List[tuple[str, str]] = []
    seen = set()
    for name, desc in recommended:
        if name not in seen:
            exists = name in installed
            label = f"{desc} {CHECK if exists else '(not installed — I can download it)'}"
            options.append((name, label))
            seen.add(name)
    for installed_name in installed:
        if installed_name not in seen:
            options.append((installed_name, f"{installed_name} (installed)"))
            seen.add(installed_name)

    voice.section(title)
    for i, (_key, desc) in enumerate(options, 1):
        voice.info(f"[{i}] {desc}")
    voice.info("[c] Type a custom model name")

    def _pull_model(name: str) -> bool:
        voice.step(f"Downloading {name}...")
        try:
            subprocess.run(["ollama", "pull", name], check=True, text=True, timeout=300)
            voice.check(True, f"{name} is ready")
            return True
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError):
            voice.warn(f"Could not download {name}. Run: ollama pull {name}")
            return False

    while True:
        raw = voice.prompt("Pick a model number, or type a model name:")
        if not raw:
            return recommended[0][0] if recommended else None
        if raw.lower() == "c":
            custom = voice.prompt("Enter model name:")
            if custom:
                return custom
            continue
        try:
            idx = int(raw) - 1
            if 0 <= idx < len(options):
                chosen = options[idx][0]
                if chosen not in installed:
                    _pull_model(chosen)
                return chosen
        except ValueError:
            pass
        if raw and ":" not in raw:
            raw = raw.strip()
            if raw not in installed:
                _pull_model(raw)
            return raw
        voice.info("Hmm, pick a number or type a name.")


def generate_mcp_block(agent: str = DEFAULT_AGENT_NAME, mode: str = "stdio") -> str:
    if mode != "stdio":
        raise ValueError(f"Unsupported mode: {mode}")

    normalized_agent = _normalize_agent_name(agent)
    command = generate_agent_runtime_command(normalized_agent)
    payload = {
        "$schema": "https://opencode.ai/config.json",
        "mcp": {
            "titan-memory": {
                "type": "local",
                "command": command,
                "enabled": True,
            }
        },
    }
    return json.dumps(payload, indent=2)


def generate_agent_runtime_command(agent: str = DEFAULT_AGENT_NAME) -> List[str]:
    normalized_agent = _normalize_agent_name(agent)
    wrapper_command = os.getenv("TITAN_CLI_WRAPPER_COMMAND")
    if not wrapper_command and shutil.which("titan"):
        wrapper_command = "titan"
    if wrapper_command:
        return [wrapper_command, "mcp", "--agent", normalized_agent]
    return ["python3", str(ROOT_DIR / "tools" / "cli" / "titan.py"), "mcp", "--agent", normalized_agent]


def _doctor_command_for_agent(agent: str = DEFAULT_AGENT_NAME) -> str:
    normalized_agent = _normalize_agent_name(agent)
    if normalized_agent == CODEX_AGENT_NAME:
        return "titan codex doctor"
    if normalized_agent == DEFAULT_AGENT_NAME:
        return "titan doctor"
    return f"titan doctor {normalized_agent}"


def generate_agent_connection_guide(example_agent: str = DEFAULT_AGENT_NAME) -> str:
    normalized_agent = _normalize_agent_name(example_agent)
    mcp_block = generate_mcp_block(agent=normalized_agent, mode="stdio")
    return "\n".join(
        [
            "Paste this into OpenCode config, then restart OpenCode:",
            "",
            "```json",
            mcp_block,
            "```",
            "",
            "After restart, use OpenCode normally.",
            f"Titan will store this agent's traces under {resolve_agent_trace_dir(normalized_agent)}.",
            f"Run `{_doctor_command_for_agent(normalized_agent)}` any time to verify setup.",
        ]
    )


def generate_graph_url(*, host: str = "127.0.0.1", port: int = DEFAULT_GRAPH_PORT, session_id: Optional[str] = None, agent: Optional[str] = None) -> str:
    base = f"http://{host}:{port}/graph"
    params = {key: value for key, value in (("session_id", session_id), ("agent", agent)) if value}
    return f"{base}?{urlencode(params)}" if params else base


def generate_pattern_graph_url(*, host: str = "127.0.0.1", port: int = DEFAULT_GRAPH_PORT, limit: Optional[int] = None) -> str:
    base = f"http://{host}:{port}/pattern-graph"
    if limit is None:
        return base
    return f"{base}?{urlencode({'limit': limit})}"


def _is_tcp_port_available(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
        except OSError:
            return False
    return True


def _select_graph_port(host: str, preferred_port: int, attempts: int = 20) -> tuple[int, bool]:
    if _is_tcp_port_available(host, preferred_port):
        return preferred_port, False
    for port in range(preferred_port + 1, preferred_port + attempts + 1):
        if _is_tcp_port_available(host, port):
            return port, True
    raise RuntimeError(f"No free port found starting from {preferred_port} on {host}.")


def run_graph(
    *,
    agent: str = DEFAULT_AGENT_NAME,
    session_id: Optional[str] = None,
    open_browser: bool = False,
    host: str = "127.0.0.1",
    port: int = DEFAULT_GRAPH_PORT,
) -> int:
    if host not in {"127.0.0.1", "localhost"}:
        raise ValueError("Graph servers can only bind to 127.0.0.1 or localhost")
    normalized_agent = _normalize_agent_name(agent)
    agent_home = configure_runtime_for_agent(normalized_agent)
    selected_port, used_fallback_port = _select_graph_port(host, port)
    url = generate_graph_url(host=host, port=selected_port, session_id=session_id, agent=normalized_agent)

    from app.storage.memories import get_memory_count, list_memory_session_ids

    memory_count = get_memory_count(session_id=session_id)
    session_ids = list_memory_session_ids(limit=5)

    print(f"[titan] Starting graph server for agent '{normalized_agent}'")
    print(f"[titan] Agent home: {agent_home}")
    print(f"[titan] Memory count: {memory_count}")
    if session_ids:
        preview = ", ".join(session_ids[:5])
        print(f"[titan] Sessions: {preview}")
    if used_fallback_port:
        print(f"[titan] Port {port} is busy. Using {selected_port} instead.")
    from app.api.security import browser_token, http_token
    print(f"[titan] Graph URL: {url}")
    print(f"[titan] Browser sign-in (valid 30 minutes): username titan, password {browser_token(http_token(agent_home))}")
    if session_id:
        print(f"[titan] Viewing session: {session_id}")
    if open_browser:
        webbrowser.open(url)

    import uvicorn

    os.environ.setdefault("TITAN_AUTO_INGEST_ENABLED", "0")
    try:
        uvicorn.run("entrypoints.main:app", host=host, port=selected_port, reload=False)
    except KeyboardInterrupt:
        print("[titan] Graph server stopped.")
    return 0


def run_pattern_graph(
    *,
    agent: str = DEFAULT_AGENT_NAME,
    open_browser: bool = False,
    host: str = "127.0.0.1",
    port: int = DEFAULT_GRAPH_PORT,
    limit: int = 500,
) -> int:
    if host not in {"127.0.0.1", "localhost"}:
        raise ValueError("Graph servers can only bind to 127.0.0.1 or localhost")
    normalized_agent = _normalize_agent_name(agent)
    agent_home = configure_runtime_for_agent(normalized_agent)
    selected_port, used_fallback_port = _select_graph_port(host, port)
    url = generate_pattern_graph_url(host=host, port=selected_port, limit=limit)

    from app.patterns.store import PatternStore
    from app.storage.memories import _resolve_sqlite_path
    from app.storage.sqlite import sqlite_connection

    db_path = _resolve_sqlite_path()
    PatternStore(db_path)  # ensures pattern tables exist before counting
    with sqlite_connection(db_path, read_only=True) as conn:
        accepted_count = conn.execute("SELECT COUNT(*) FROM patterns WHERE status = 'accepted'").fetchone()[0]
        candidate_count = conn.execute("SELECT COUNT(*) FROM patterns WHERE status = 'candidate'").fetchone()[0]

    print(f"[titan] Starting pattern graph server for agent '{normalized_agent}'")
    print(f"[titan] Agent home: {agent_home}")
    print(f"[titan] Patterns: {accepted_count} accepted, {candidate_count} candidate")
    if used_fallback_port:
        print(f"[titan] Port {port} is busy. Using {selected_port} instead.")
    from app.api.security import browser_token, http_token
    print(f"[titan] Pattern graph URL: {url}")
    print(f"[titan] Browser sign-in (valid 30 minutes): username titan, password {browser_token(http_token(agent_home))}")
    if open_browser:
        webbrowser.open(url)

    import uvicorn

    os.environ.setdefault("TITAN_AUTO_INGEST_ENABLED", "0")
    try:
        uvicorn.run("entrypoints.main:app", host=host, port=selected_port, reload=False)
    except KeyboardInterrupt:
        print("[titan] Pattern graph server stopped.")
    return 0


def run_onboarding_smoke_test(
    session_id: Optional[str] = None,
    plugin_path: Optional[Path] = None,
    agent: Optional[str] = None,
) -> SmokeTestResult:
    issues: List[str] = []
    test_session = session_id or f"titan-init-{uuid4().hex[:8]}"

    configure_runtime_for_agent(agent)

    if plugin_path is not None and not plugin_path.exists():
        issues.append("plugin path issue")

    try:
        import entrypoints.main  # noqa: F401
    except Exception:
        issues.append("server startup issue")
        return {
            "ok": False,
            "issues": issues,
            "detail": "Failed to import server entrypoint.",
            "ingest_status": "error",
            "retrieval_count": 0,
        }

    try:
        from app.save_pipeline.pipeline import handle_trace_packet, retrieve_memory_brief

        ingest = handle_trace_packet(
            TracePacketRequest(
                goal="Verify Titan init save/retrieve pipeline",
                thoughts="Smoke test trace packet",
                tool_calls=[],
                outcome="Stored onboarding validation memory.",
                session_id=test_session,
                save_intent=True,
                intent_phrase="onboarding smoke test",
                context={"source": "titan_init"},
            )
        )
        ingest_status = str(ingest.get("memory_status") or "unknown")
    except Exception as exc:
        message = str(exc).lower()
        if "missing required env var" in message or "api key" in message:
            issues.append("env key issue")
        else:
            issues.append("server startup issue")
        return {
            "ok": False,
            "issues": issues,
            "detail": f"Ingest failed: {exc}",
            "ingest_status": "error",
            "retrieval_count": 0,
        }

    try:
        result = retrieve_memory_brief(
            query="onboarding validation memory",
            session_id=test_session,
            mode="both",
            limit=5,
        )
    except Exception as exc:
        message = str(exc).lower()
        if "missing required env var" in message or "api key" in message:
            issues.append("env key issue")
        else:
            issues.append("server startup issue")
        return {
            "ok": False,
            "issues": issues,
            "detail": f"Retrieve failed: {exc}",
            "ingest_status": ingest_status,
            "retrieval_count": 0,
        }

    count = int(result.get("count") or 0)
    brief = str(result.get("brief") or "").strip()
    if count <= 0 and not brief:
        causes: List[str] = []
        if ingest_status in ("error", "unknown"):
            causes.append("brain could not extract memories")
        if ingest_status == "stored":
            causes.append("memory was saved but retrieval came back empty")
        cause = ", ".join(causes) if causes else "no memories found"
        issues.append(f"retrieval returned empty: {cause} (ingest: {ingest_status})")

    return {
        "ok": len(issues) == 0,
        "issues": issues,
        "detail": "Smoke test passed." if not issues else "Smoke test finished with issues.",
        "ingest_status": ingest_status,
        "retrieval_count": count,
    }


def run_connected_loop_test(
    spool_dir: Optional[Path] = None,
    plugin_path: Optional[Path] = None,
    agent: Optional[str] = None,
) -> SmokeTestResult:
    issues: List[str] = []
    configure_runtime_for_agent(agent)
    if plugin_path is not None and not plugin_path.exists():
        issues.append("plugin path issue")

    try:
        import entrypoints.main  # noqa: F401
    except Exception:
        issues.append("server startup issue")
        return {
            "ok": False,
            "issues": issues,
            "detail": "Failed to import server entrypoint.",
            "ingest_status": "error",
            "retrieval_count": 0,
        }

    from app.save_pipeline.auto_ingest import discover_spool_sessions
    from app.save_pipeline.pipeline import ingest_spool_session, retrieve_memory_brief
    from app.storage.memories import get_recent_memories

    effective_spool_dir = spool_dir or resolve_effective_spool_dir(agent)
    sessions = discover_spool_sessions(effective_spool_dir)
    if not sessions:
        return {
            "ok": False,
            "issues": ["no plugin events found"],
            "detail": f"No OpenCode events found in {effective_spool_dir}. Open OpenCode, send one message, then rerun `{_doctor_command_for_agent(agent or DEFAULT_AGENT_NAME)}`.",
            "ingest_status": "error",
            "retrieval_count": 0,
        }

    # Pick most recently touched session spool file.
    sessions.sort(
        key=lambda sid: (effective_spool_dir / f"{sid}.jsonl").stat().st_mtime if (effective_spool_dir / f"{sid}.jsonl").exists() else 0.0,
        reverse=True,
    )
    session_id = sessions[0]

    max_batches_raw = os.getenv("TITAN_CONNECTED_TEST_MAX_BATCHES", "10")
    try:
        max_batches = max(1, int(max_batches_raw))
    except ValueError:
        max_batches = 10

    aggregate = {
        "processed_events": 0,
        "prompt_candidates": 0,
        "stored_memories": 0,
        "fallback_memories": 0,
        "queued_retries": 0,
        "skipped_low_signal": 0,
    }
    processed_sessions: set[str] = set()
    batches_processed = 0
    last_ingest_result: Dict[str, object] = {}

    try:
        for _ in range(max_batches):
            ingest_result = ingest_spool_session(session_id=session_id, spool_dir=str(effective_spool_dir))
            last_ingest_result = ingest_result
            batches_processed += 1

            for key in aggregate:
                aggregate[key] += int(ingest_result.get(key) or 0)
            for sid in ingest_result.get("processed_sessions") or []:
                if isinstance(sid, str) and sid:
                    processed_sessions.add(sid)

            if aggregate["stored_memories"] > 0:
                break
            if int(ingest_result.get("processed_events") or 0) <= 0:
                break
    except Exception as exc:
        message = str(exc).lower()
        if "missing required env var" in message or "api key" in message:
            issues.append("env key issue")
        else:
            issues.append("server startup issue")
        return {
            "ok": False,
            "issues": issues,
            "detail": f"Spool ingest failed: {exc}",
            "ingest_status": "error",
            "retrieval_count": 0,
        }

    candidate_sessions = [session_id] + [sid for sid in sorted(processed_sessions) if sid != session_id]
    recent = []
    retrieval_session_id = session_id
    for candidate in candidate_sessions:
        records = get_recent_memories(limit=1, session_id=candidate)
        if records:
            recent = records
            retrieval_session_id = candidate
            break

    if not recent and aggregate["stored_memories"] <= 0:
        issues.append("retrieval returned empty")
        if aggregate["prompt_candidates"] <= 0:
            detail = (
                f"No prompt candidates were found after {batches_processed} ingest batch(es). "
                "The captured events did not contain extractable user/assistant text pairs."
            )
        else:
            detail = (
                f"Prompt candidates were found ({aggregate['prompt_candidates']}) but no memories were stored after "
                f"{batches_processed} batch(es). This usually means extraction returned empty or low-signal output."
            )
        processed_sessions_list = last_ingest_result.get("processed_sessions") or candidate_sessions
        return {
            "ok": False,
            "issues": issues,
            "detail": f"{detail} Processed sessions: {processed_sessions_list}.",
            "ingest_status": "ingested",
            "retrieval_count": 0,
        }

    query = "what happened earlier"
    if recent:
        query = str(recent[0].text).strip()[:60] or query

    try:
        result = retrieve_memory_brief(
            query=query,
            session_id=retrieval_session_id,
            mode="both",
            limit=5,
        )
    except Exception as exc:
        message = str(exc).lower()
        if "missing required env var" in message or "api key" in message:
            issues.append("env key issue")
        else:
            issues.append("server startup issue")
        return {
            "ok": False,
            "issues": issues,
            "detail": f"Retrieve failed: {exc}",
            "ingest_status": "ingested",
            "retrieval_count": 0,
        }

    count = int(result.get("count") or 0)
    brief = str(result.get("brief") or "").strip()
    if count <= 0 and not brief:
        issues.append("retrieval returned empty")

    return {
        "ok": len(issues) == 0,
        "issues": issues,
        "detail": (
            f"Connected loop tested for session '{session_id}' over {batches_processed} batch(es); "
            f"retrieval session '{retrieval_session_id}'."
        ),
        "ingest_status": "ingested",
        "retrieval_count": count,
    }


def _prompt_missing_keys(missing_keys: List[str]) -> Dict[str, str]:
    updates: Dict[str, str] = {}
    if not missing_keys:
        return updates

    print("[titan] API key setup:")
    for key in missing_keys:
        value = input(f"Enter {key} (or press Enter to skip): ").strip()
        if value:
            updates[key] = value
    return updates


def _prompt_required_provider_keys(required_keys: List[str]) -> Dict[str, str]:
    updates: Dict[str, str] = {}
    if not required_keys:
        return updates

    print("[titan] Provider key confirmation:")
    for key in required_keys:
        while True:
            value = input(f"Enter {key} (required): ").strip()
            if value:
                updates[key] = value
                break
            print(f"[titan] {key} is required for the current backend. Please enter a value.")
    return updates


def _prompt_choice(title: str, options: List[tuple[str, str]], default: int = 1) -> str:
    print(title)
    for idx, (value, label) in enumerate(options, start=1):
        suffix = " [recommended]" if idx == default else ""
        print(f"  {idx}. {label}{suffix}")

    while True:
        raw = input(f"Choose (1-{len(options)}) [{default}]: ").strip()
        if not raw:
            return options[default - 1][0]
        try:
            idx = int(raw)
            if 1 <= idx <= len(options):
                return options[idx - 1][0]
        except ValueError:
            pass
        print("[titan] Invalid choice.")


def _choose_model(provider: str, models: List[tuple[str, str]], default: int = 1) -> str:
    choice = _prompt_choice(f"Choose {provider} model:", models + [("custom", "Custom model name")], default=default)
    if choice != "custom":
        return choice
    while True:
        model = input("Model name: ").strip()
        if model:
            return model
        print("[titan] Model name cannot be empty.")


def _set_config_backend_model(config: dict, backend: str, model: str) -> dict:
    updated = dict(config)
    block = dict(updated.get(backend, {}))
    block["enabled"] = True
    block["model"] = model
    updated[backend] = block
    updated["current"] = backend
    return updated


def _write_agent_model_configs(agent_home: Path, extraction_cfg: dict, embedding_cfg: dict) -> tuple[Path, Path]:
    config_dir = agent_home / "config"
    from app.storage.sessions import atomic_write_text

    private_mkdir(config_dir)
    extraction_path = config_dir / "extraction_models.yaml"
    embedding_path = config_dir / "embedding_models.yaml"
    atomic_write_text(extraction_path, yaml.safe_dump(extraction_cfg, sort_keys=False))
    atomic_write_text(embedding_path, yaml.safe_dump(embedding_cfg, sort_keys=False))
    return extraction_path, embedding_path


def _list_yaml_choices(cfg: dict, config_name: str) -> List[tuple[str, str, bool, Optional[str]]]:
    choices = []
    for name, block in cfg.items():
        if name == "current" or not isinstance(block, dict):
            continue
        enabled = block.get("enabled", False)
        api_key_env = block.get("api_key_env")
        model = block.get("model", "unknown")
        choices.append((name, model, enabled, api_key_env))
    return choices


def _print_model_row(name: str, model: str, enabled: bool, api_key_env: Optional[str], current_name: str) -> None:
    marker = " (active)" if name == current_name else ""
    status = "enabled" if enabled else "disabled"
    key_info = f", key={api_key_env}" if api_key_env else ""
    print(f"  [{status}] {name}{marker} — {model}{key_info}")


def run_config_show() -> int:
    extraction_cfg = _load_yaml(ROOT_DIR / "config" / "extraction_models.yaml")
    embedding_cfg = _load_yaml(ROOT_DIR / "config" / "embedding_models.yaml")
    current_extraction = extraction_cfg.get("current", "unknown")
    current_embedding = embedding_cfg.get("current", "unknown")

    print("[titan] Model configuration")
    print()
    print("Extraction models:")
    for name, model, enabled, key_env in _list_yaml_choices(extraction_cfg, "extraction"):
        _print_model_row(name, model, enabled, key_env, current_extraction)

    print()
    print("Embedding models:")
    for name, model, enabled, key_env in _list_yaml_choices(embedding_cfg, "embedding"):
        _print_model_row(name, model, enabled, key_env, current_embedding)

    print()
    provider_info = get_required_provider_envs(ROOT_DIR, env=_read_effective_env(TITAN_HOME / ".env", {}))
    required = provider_info["required_envs"]
    warnings = provider_info["warnings"]
    if required:
        print(f"Required API keys: {', '.join(required)}")
    for w in warnings:
        print(f"[titan] Warning: {w}")
    return 0


def _prompt_model_choice(prompt_prefix: str, choices: List[tuple[str, str, bool, Optional[str]]], current_name: str) -> Optional[str]:
    active_idx = None
    for i, (name, model, enabled, key_env) in enumerate(choices):
        marker = " (active)" if name == current_name else ""
        status = "enabled" if enabled else "disabled"
        key_info = f", needs {key_env}" if key_env else ""
        print(f"  {i + 1}. {name}{marker} — {model} [{status}]{key_info}")
        if name == current_name:
            active_idx = i + 1

    while True:
        raw = input(f"{prompt_prefix} (1-{len(choices)}) [{active_idx}]: ").strip()
        if not raw:
            return current_name
        try:
            idx = int(raw)
            if 1 <= idx <= len(choices):
                return choices[idx - 1][0]
        except ValueError:
            pass
        print("[titan] Invalid choice.")


def run_config_set_model() -> int:
    extraction_cfg = _load_yaml(ROOT_DIR / "config" / "extraction_models.yaml")
    embedding_cfg = _load_yaml(ROOT_DIR / "config" / "embedding_models.yaml")
    current_extraction = extraction_cfg.get("current", "unknown")
    current_embedding = embedding_cfg.get("current", "unknown")

    print("[titan] Set model configuration")
    print()

    extraction_choices = _list_yaml_choices(extraction_cfg, "extraction")
    embedding_choices = _list_yaml_choices(embedding_cfg, "embedding")

    chosen_extraction = _prompt_model_choice("Extraction model", extraction_choices, current_extraction)
    chosen_embedding = _prompt_model_choice("Embedding model", embedding_choices, current_embedding)

    extraction_cfg["current"] = chosen_extraction
    embedding_cfg["current"] = chosen_embedding

    (ROOT_DIR / "config" / "extraction_models.yaml").write_text(
        yaml.safe_dump(extraction_cfg, sort_keys=False), encoding="utf-8"
    )
    (ROOT_DIR / "config" / "embedding_models.yaml").write_text(
        yaml.safe_dump(embedding_cfg, sort_keys=False), encoding="utf-8"
    )

    print(f"[titan] Extraction model set to: {chosen_extraction}")
    print(f"[titan] Embedding model set to: {chosen_embedding}")

    extraction_key_env = next((v[3] for v in extraction_choices if v[0] == chosen_extraction), None)
    embedding_key_env = next((v[3] for v in embedding_choices if v[0] == chosen_embedding), None)

    for key_env, model_name in [(extraction_key_env, chosen_extraction), (embedding_key_env, chosen_embedding)]:
        if key_env:
            env_val = os.getenv(key_env)
            if not env_val:
                existing = None
                check_paths = [TITAN_HOME / ".env"]
                agent_name = os.getenv("TITAN_AGENT_NAME")
                if agent_name:
                    check_paths.append(TITAN_HOME / "agents" / agent_name / ".env")
                for p in check_paths:
                    if p.exists():
                        existing = load_env_file(p).get(key_env)
                        if existing:
                            break
                if not existing:
                    response = input(f"[titan] {key_env} is needed for {model_name}. Enter now (or press Enter to skip): ").strip()
                    if response:
                        upsert_env_keys(TITAN_HOME / ".env", {key_env: response})
                        print(f"[titan] Saved {key_env}")

    print("[titan] Model configuration updated.")
    return 0


def run_set_key(*, key_name: str, value: Optional[str] = None, agent: Optional[str] = None) -> int:
    import tools.cli.titan_voice as voice

    key_name = key_name.strip().upper()
    if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", key_name):
        voice.error(f"That's not a valid key name: {key_name}")
        return 2

    key_value = value
    if not key_value:
        provider = key_name.replace("_API_KEY", "")
        voice.step(f"Updating your {provider} key")
        while True:
            entered = getpass.getpass(f"Enter {key_name}: ").strip()
            if entered:
                key_value = entered
                break
            print("[titan] Value cannot be empty.")

    if agent:
        normalized_agent = _normalize_agent_name(agent)
        agent_home = bootstrap_agent_home(normalized_agent)
        env_files = [agent_home / ".env"]
    else:
        env_files = [TITAN_HOME / ".env"]
        agents_dir = TITAN_HOME / "agents"
        if agents_dir.exists():
            env_files.extend(sorted(path / ".env" for path in agents_dir.iterdir() if path.is_dir()))

    updated_files = []
    for env_file in env_files:
        result = upsert_env_keys(env_file, {key_name: key_value})
        if result["updated_keys"]:
            updated_files.append(env_file)

    if updated_files:
        provider = key_name.replace("_API_KEY", "")
        voice.success(f"Got it — {provider} key saved.")
        return 0
    voice.error(f"Something went wrong — I couldn't save {key_name}.")
    return 1


def run_setup(
    *,
    agent: str = DEFAULT_AGENT_NAME,
    scope: InstallScope = "global",
    non_interactive: bool = False,
    yes: bool = False,
    config_path: Optional[Path] = None,
    cli_keys: Optional[List[str]] = None,
) -> int:
    import tools.cli.titan_voice as voice

    normalized_agent = _normalize_agent_name(agent)
    voice.section(f"Setting up Titan for {normalized_agent}...")

    agent_home = bootstrap_agent_home(normalized_agent)
    effective_env = _read_agent_effective_env(agent_home, {})

    if cli_keys:
        for item in cli_keys:
            if "=" not in item:
                voice.warn(f"Skipping malformed key entry (expected NAME=VALUE): {item}")
                continue
            key_name, key_value = item.split("=", 1)
            key_name = key_name.strip()
            key_value = key_value.strip()
            if not key_name or not key_value:
                continue
            os.environ[key_name] = key_value
            upsert_env_keys(agent_home / ".env", {key_name: key_value})
            voice.success(f"Key saved: {key_name}")

    voice.step("Checking Python dependencies")
    missing_deps = verify_python_dependencies(ROOT_DIR / "requirements.txt")
    if missing_deps:
        voice.check(False, f"Python dependencies — I'm missing: {', '.join(missing_deps)}")
        voice.outro_blocked(
            "I need those Python packages to run.",
            [
                f"Run: pip install -r requirements.txt",
                f"Then: titan setup {normalized_agent}",
            ],
        )
        return 1
    voice.check(True, "Python dependencies — looks good")

    voice.step("Finding OpenCode on your system")
    config_candidate: Optional[Path]
    if config_path is not None:
        config_candidate = config_path
    else:
        config_candidate, _ = _find_agent_config(normalized_agent)
    if config_candidate is None:
        voice.agent_not_found(normalized_agent)
        return 1
    voice.agent_found(normalized_agent, str(config_candidate), confirmed=True)

    provider_info: Optional[Dict[str, object]] = None
    if non_interactive:
        provider_info = get_required_provider_envs(ROOT_DIR)
        effective_env = _read_agent_effective_env(agent_home, {})
        missing_keys = [k for k in provider_info.get("required_envs", []) if not effective_env.get(k)]
        if missing_keys:
            voice.error(
                f"Missing required key(s): {', '.join(missing_keys)}",
                fix=f"titan key set {missing_keys[0]} --agent {normalized_agent}",
            )
            return 1

    extraction_cfg = _load_yaml(ROOT_DIR / "config" / "extraction_models.yaml")
    embedding_cfg = _load_yaml(ROOT_DIR / "config" / "embedding_models.yaml")

    if non_interactive:
        provider_info = provider_info or {}
        extraction_choice = str(provider_info.get("extraction_backend") or extraction_cfg.get("current", ""))
        extraction_model = extraction_cfg.get(extraction_choice, {}).get("model", "")
        embedding_choice = str(provider_info.get("embedding_backend") or embedding_cfg.get("current", ""))
        embedding_model = embedding_cfg.get(embedding_choice, {}).get("model", "")
    else:
        voice.section(
            "I need a brain to read your conversations and extract memories from them.\n"
            "Think of it as the part that understands what's happening in your chats."
        )
        extraction_choice = voice.prompt_choice(
            "How should the brain work?",
            [
                ("ollama", "Local — free, private, runs on your machine (Ollama)"),
                ("openai", "Cloud — fast, no setup, uses your API key (OpenAI)"),
                ("gemini", "Cloud — Gemini"),
                ("openrouter", "Cloud — OpenRouter"),
            ],
            default=1,
        )

        if extraction_choice == "ollama":
            extraction_model = _ollama_model_picker(
                "Pick a local brain model — installed models are marked with ✓:",
                [
                    ("llama3.1:8b", "llama3.1:8b (recommended)"),
                    ("qwen2.5:7b", "qwen2.5:7b"),
                    ("mistral", "mistral"),
                ],
                agent_home,
            ) or "llama3.1:8b"
        else:
            provider_map = {"openai": ("OpenAI", "OPENAI_API_KEY"), "gemini": ("Gemini", "GEMINI_API_KEY"), "openrouter": ("OpenRouter", "OPENROUTER_API_KEY")}
            prov_name, key_env = provider_map.get(extraction_choice, ("", ""))
            if prov_name and key_env:
                _prompt_api_key_for_provider(prov_name, key_env, agent_home)

            if extraction_choice == "openai":
                extraction_model = voice.prompt_choice(
                    "Which OpenAI model?",
                    [
                        ("gpt-4o-mini", "gpt-4o-mini (recommended)"),
                        ("gpt-4.1-mini", "gpt-4.1-mini"),
                        ("gpt-4.1", "gpt-4.1"),
                    ],
                    default=1,
                )
            elif extraction_choice == "gemini":
                extraction_model = voice.prompt_choice(
                    "Which Gemini model?",
                    [
                        ("gemini-2.5-flash", "gemini-2.5-flash (recommended)"),
                        ("gemini-2.5-pro", "gemini-2.5-pro"),
                    ],
                    default=1,
                )
            else:
                extraction_model = voice.prompt_choice(
                    "Which OpenRouter model?",
                    [
                        ("anthropic/claude-3.5-sonnet", "claude-3.5-sonnet (recommended)"),
                        ("openai/gpt-4o-mini", "gpt-4o-mini"),
                        ("google/gemini-2.5-flash", "gemini-2.5-flash"),
                    ],
                    default=1,
                )

        voice.section(
            "Now I need a way to search through your memories by meaning, not just keywords.\n"
            "That's what this next part does."
        )
        embedding_choice = voice.prompt_choice(
            "How should memory search work?",
            [
                ("ollama", "Local with Ollama (recommended — fast, free, private)"),
                ("openai", "Cloud — OpenAI embeddings"),
            ],
            default=1,
        )

        if embedding_choice == "openai":
            _prompt_api_key_for_provider("OpenAI", "OPENAI_API_KEY", agent_home)
            embedding_model = "text-embedding-3-small"
        else:
            embedding_model = _ollama_model_picker(
                "Pick a local search model — installed models are marked with ✓:",
                [
                    ("nomic-embed-text:v1.5", "nomic-embed-text:v1.5 (recommended)"),
                    ("mxbai-embed-large", "mxbai-embed-large"),
                ],
                agent_home,
            ) or "nomic-embed-text:v1.5"

    extraction_cfg = _set_config_backend_model(extraction_cfg, extraction_choice, extraction_model)
    embedding_cfg = _set_config_backend_model(embedding_cfg, embedding_choice, embedding_model)

    extraction_path, embedding_path = _write_agent_model_configs(agent_home, extraction_cfg, embedding_cfg)

    env_updates: Dict[str, str] = {
        "TITAN_EXTRACTION_CONFIG_PATH": str(extraction_path),
        "TITAN_EMBEDDING_CONFIG_PATH": str(embedding_path),
    }

    required_keys: List[str] = []
    for cfg, backend in ((extraction_cfg, extraction_choice), (embedding_cfg, embedding_choice)):
        key_name = cfg.get(backend, {}).get("api_key_env")
        if isinstance(key_name, str) and key_name and key_name not in required_keys:
            required_keys.append(key_name)

    new_env = _read_agent_effective_env(agent_home, env_updates)
    missing_keys = [key for key in required_keys if not new_env.get(key)]
    if missing_keys:
        voice.warn(f"Missing key(s): {', '.join(missing_keys)}. Your brain may not work until you set them.")
        for key in missing_keys:
            voice.info(f"Run: titan key set {key} --agent {normalized_agent}")

    _save_env_updates_for_agent(agent_home, env_updates)

    voice.step("Writing your configuration")
    voice.success(f"Config saved to {agent_home}")

    voice.step("Installing OpenCode plugin")
    install_result = install_opencode_plugin(
        scope=scope, root_dir=ROOT_DIR,
        global_config_root=config_path.parent if config_path else None,
    )
    plugin_path = Path(install_result["target_path"])
    voice.success(f"Plugin installed at {plugin_path}")

    target_config = config_path or config_candidate
    if not yes:
        if non_interactive:
            voice.warn("OpenCode config changes need approval. Rerun with --yes to patch automatically.")
            _print_manual_opencode_config(normalized_agent)
            return 1
        voice.section(
            f"I found OpenCode config at:\n  {target_config}\n\n"
            "I will add Titan's MCP server and create a backup first."
        )
        if not voice.confirm("Continue?", default_yes=True):
            voice.warn("No problem — I left your OpenCode config unchanged.")
            _print_manual_opencode_config(normalized_agent)
            return 1

    patch_result = patch_opencode_config(agent=normalized_agent, config_path=target_config)
    if patch_result["ok"]:
        voice.success(f"OpenCode config patched: {patch_result['path']}")
    else:
        voice.warn("I couldn't safely edit OpenCode config automatically.")
        _print_manual_opencode_config(normalized_agent)

    voice.step("Testing your memory brain")
    smoke = run_onboarding_smoke_test(plugin_path=plugin_path, agent=normalized_agent)
    if not smoke["ok"]:
        issue_summary = ", ".join(smoke["issues"])
        detail = str(smoke.get("detail") or "").strip()
        if detail:
            voice.warn(f"Brain not ready yet: {detail}")
        else:
            voice.warn(f"Brain not ready yet: {issue_summary}")
        voice.info(f"Everything else is wired up. Run {_doctor_command_for_agent(normalized_agent)} to check your brain.")
        return 0

    voice.outro_success(
        "You're all set!",
        [
            f"Brain: {extraction_model} ({extraction_choice})",
            f"Search: {embedding_model} ({embedding_choice})",
            f"Agent: {normalized_agent}",
        ],
        f"Restart OpenCode, send one message, then run: {_doctor_command_for_agent(normalized_agent)}\n"
        "I'll keep your memories safe from here. \U0001f9e0",
    )
    return 0


def _read_effective_env(path: Path, pending_updates: Dict[str, str]) -> Dict[str, str]:
    merged = load_env_file(path)
    for key, value in os.environ.items():
        if value:
            merged[key] = value
    merged.update({k: v for k, v in pending_updates.items() if v})
    return merged


def _read_agent_effective_env(agent_home: Path, pending_updates: Dict[str, str]) -> Dict[str, str]:
    merged = load_env_file(TITAN_HOME / ".env")
    merged.update(load_env_file(agent_home / ".env"))
    for key, value in os.environ.items():
        if value:
            merged[key] = value
    merged.update({k: v for k, v in pending_updates.items() if v})
    return merged


def _default_opencode_config_path() -> Path:
    return Path.home() / ".config" / "opencode" / "opencode.json"


def patch_opencode_config(*, agent: str = DEFAULT_AGENT_NAME, config_path: Optional[Path] = None) -> OpenCodeConfigPatchResult:
    target = config_path or _default_opencode_config_path()
    target.parent.mkdir(parents=True, exist_ok=True)

    existing = {}
    backup_path: Optional[Path] = None
    if target.exists():
        try:
            existing = json.loads(target.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            return {
                "ok": False,
                "path": str(target),
                "backup_path": None,
                "status": "manual_required",
                "detail": f"Could not parse existing OpenCode config: {exc}",
            }
        if not isinstance(existing, dict):
            return {
                "ok": False,
                "path": str(target),
                "backup_path": None,
                "status": "manual_required",
                "detail": "Existing OpenCode config is not a JSON object.",
            }
        backup_path = target.with_name(f"{target.name}.titan-backup")
        shutil.copyfile(target, backup_path)

    desired = json.loads(generate_mcp_block(agent=agent, mode="stdio"))
    mcp = existing.get("mcp")
    if not isinstance(mcp, dict):
        mcp = {}
    mcp["titan-memory"] = desired["mcp"]["titan-memory"]
    existing["$schema"] = existing.get("$schema", desired["$schema"])
    existing["mcp"] = mcp

    before = target.read_text(encoding="utf-8") if target.exists() else None
    rendered = json.dumps(existing, indent=2) + "\n"
    if before == rendered:
        return {
            "ok": True,
            "path": str(target),
            "backup_path": str(backup_path) if backup_path else None,
            "status": "already_configured",
            "detail": "OpenCode config already contains Titan MCP bridge.",
        }

    target.write_text(rendered, encoding="utf-8")
    return {
        "ok": True,
        "path": str(target),
        "backup_path": str(backup_path) if backup_path else None,
        "status": "configured" if before is None else "updated",
        "detail": "OpenCode config now contains Titan MCP bridge.",
    }


def _default_codex_config_path() -> Path:
    return Path.home() / ".codex" / "config.toml"


def validate_codex_marketplace(payload: object) -> tuple[bool, str]:
    """Validate the small official Codex marketplace snapshot we ship."""
    if not isinstance(payload, dict):
        return False, "marketplace must be a JSON object"
    if not isinstance(payload.get("name"), str) or not payload["name"].strip():
        return False, "marketplace.name is required"
    interface = payload.get("interface")
    if not isinstance(interface, dict) or not isinstance(interface.get("displayName"), str):
        return False, "marketplace.interface.displayName is required"
    plugins = payload.get("plugins")
    if not isinstance(plugins, list) or not plugins:
        return False, "marketplace.plugins must be a non-empty array"
    for plugin in plugins:
        if not isinstance(plugin, dict) or not isinstance(plugin.get("name"), str):
            return False, "every marketplace plugin needs a name"
        source = plugin.get("source")
        if not isinstance(source, dict) or source.get("source") not in {"local", "url", "github"}:
            return False, "every marketplace plugin needs an official source object"
        source_kind = source["source"]
        source_field = {"local": "path", "url": "url", "github": "repo"}[source_kind]
        if not isinstance(source.get(source_field), str) or not source[source_field].strip():
            return False, f"{source_kind} marketplace source needs {source_field}"
        if source_kind == "local":
            local_path = Path(source[source_field])
            if local_path.is_absolute() or ".." in local_path.parts:
                return False, "local marketplace source path must stay inside the marketplace root"
        policy = plugin.get("policy")
        if not isinstance(policy, dict) or not isinstance(policy.get("installation"), str):
            return False, "every marketplace plugin needs an installation policy"
    return True, "ok"


def _codex_marketplace_digest(root: Path) -> str:
    """Hash the complete marketplace payload, not only its manifest."""
    digest = hashlib.sha256()
    for path in sorted(path for path in root.rglob("*") if path.is_file()):
        relative = path.relative_to(root).as_posix()
        if relative == ".titan-marketplace-digest":
            continue
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _claude_marketplace_payload(source: str = "./plugins/titan-memory") -> Dict[str, object]:
    """Load canonical marketplace metadata and rewrite only its local source."""

    manifest = ROOT_DIR / ".claude-plugin" / "marketplace.json"
    try:
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        plugins = payload["plugins"]
        if not isinstance(plugins, list) or len(plugins) != 1 or not isinstance(plugins[0], dict):
            raise ValueError("expected exactly one plugin")
        plugins[0]["source"] = source
        return payload
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError(f"canonical Claude marketplace is invalid ({manifest}: {exc})") from exc


def validate_claude_marketplace(payload: object) -> tuple[bool, str]:
    """Validate the local Claude marketplace shape before invoking Claude Code."""
    if not isinstance(payload, dict):
        return False, "marketplace must be a JSON object"
    if payload.get("name") != CLAUDE_MARKETPLACE_NAME:
        return False, f"marketplace.name must be {CLAUDE_MARKETPLACE_NAME}"
    owner = payload.get("owner")
    if not isinstance(owner, dict) or not isinstance(owner.get("name"), str) or not owner["name"].strip():
        return False, "marketplace.owner.name is required"
    plugins = payload.get("plugins")
    if not isinstance(plugins, list) or len(plugins) != 1:
        return False, "marketplace must contain exactly one Titan plugin"
    plugin = plugins[0]
    if not isinstance(plugin, dict) or plugin.get("name") != "titan-memory":
        return False, "marketplace plugin must be named titan-memory"
    source = plugin.get("source")
    if not isinstance(source, str) or not source.strip():
        return False, "marketplace plugin source must be a path string"
    source_path = Path(source)
    if source_path.is_absolute() or ".." in source_path.parts:
        return False, "marketplace plugin source must stay inside the marketplace root"
    return True, "ok"


_CLAUDE_PLUGIN_RELEASE_FILES = (
    ".claude-plugin/plugin.json",
    ".mcp.json",
    ".claude-plugin/icon.png",
    "scripts/titan_claude_launcher.py",
    "scripts/titan_runtime.py",
    "scripts/titan_engine.zip",
    "README.md",
    "PRIVACY.md",
    "hooks/hooks.json",
    "scripts/titan_claude_hook.py",
    "scripts/titan_secret_detector.py",
    "scripts/titan_claude_mcp.py",
    "runtime/__init__.py",
    "runtime/client.py",
    "runtime/common.py",
    "runtime/daemon.py",
    "runtime/proxy.py",
    "skills/titan-memory-workflow/SKILL.md",
    "skills/titan-patterns-workflow/SKILL.md",
    "skills/setup/SKILL.md",
)


def _copy_claude_plugin_release(source_root: Path, destination_root: Path) -> None:
    """Copy only reviewed production files into the installable snapshot."""

    for relative in _CLAUDE_PLUGIN_RELEASE_FILES:
        source = source_root / relative
        if not source.is_file() or source.is_symlink():
            raise FileNotFoundError(f"required Claude plugin file is missing or unsafe: {source}")
        destination = destination_root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)


def ensure_claude_marketplace_snapshot(*, target: Optional[Path] = None) -> tuple[bool, str]:
    """Materialize a private, stable Claude marketplace containing the full plugin."""
    destination = target or CLAUDE_MARKETPLACE_DIR
    if destination.suffix == ".json":
        destination = destination.parents[1]
    destination_plugin = destination / "plugins" / "titan-memory"
    destination_manifest = destination / ".claude-plugin" / "marketplace.json"
    try:
        if not (CLAUDE_PLUGIN_DIR / ".claude-plugin" / "plugin.json").exists():
            return False, f"bundled Claude plugin is incomplete: {CLAUDE_PLUGIN_DIR}"
        payload = _claude_marketplace_payload()
        valid, reason = validate_claude_marketplace(payload)
        if not valid:
            return False, f"bundled Claude marketplace is invalid: {reason}"
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.parent / f".{destination.name}.tmp-{os.getpid()}"
        if temporary.exists():
            shutil.rmtree(temporary)
        (temporary / ".claude-plugin").mkdir(parents=True)
        destination_plugin_root = temporary / "plugins" / "titan-memory"
        destination_plugin_root.mkdir(parents=True)
        _copy_claude_plugin_release(CLAUDE_PLUGIN_DIR, destination_plugin_root)
        (temporary / ".claude-plugin" / "marketplace.json").write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        if destination_manifest.exists() and destination_plugin.exists():
            if _codex_marketplace_digest(destination) == _codex_marketplace_digest(temporary):
                shutil.rmtree(temporary)
                return True, str(destination)
        try:
            temporary.chmod(0o700)
            for path in temporary.rglob("*"):
                path.chmod(0o600 if path.is_file() else 0o700)
        except OSError:
            pass
        if destination.exists():
            backup = destination.with_name(f"{destination.name}.previous-{os.getpid()}")
            if backup.exists():
                shutil.rmtree(backup)
            os.replace(destination, backup)
        os.replace(temporary, destination)
        return True, str(destination)
    except (OSError, ValueError) as exc:
        return False, f"could not install Claude marketplace snapshot at {destination}: {exc}"


def resolve_claude_marketplace_plugin_source(*, marketplace_root: Optional[Path] = None) -> Path:
    root = (marketplace_root or CLAUDE_MARKETPLACE_DIR).resolve()
    manifest_path = root / ".claude-plugin" / "marketplace.json"
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    valid, reason = validate_claude_marketplace(payload)
    if not valid:
        raise ValueError(reason)
    resolved = (root / str(payload["plugins"][0]["source"])).resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError("marketplace plugin source must stay inside the marketplace root") from exc
    if not (resolved / ".claude-plugin" / "plugin.json").exists():
        raise FileNotFoundError(f"marketplace plugin source is missing: {resolved}")
    return resolved


def ensure_codex_marketplace_snapshot(*, target: Optional[Path] = None) -> tuple[bool, str]:
    """Copy the complete bundled marketplace tree to a stable location."""
    source_root = CODEX_PLUGIN_DIR
    source = source_root / ".agents" / "plugins" / "marketplace.json"
    destination = target or CODEX_MARKETPLACE_DIR
    if destination.suffix == ".json":
        destination = destination.parent
    destination_manifest = destination / ".agents" / "plugins" / "marketplace.json"
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
        valid, reason = validate_codex_marketplace(payload)
        if not valid:
            return False, f"bundled Codex marketplace is invalid: {reason}"
        if destination_manifest.exists() and (destination / ".codex-plugin" / "plugin.json").exists():
            if _codex_marketplace_digest(destination) == _codex_marketplace_digest(source_root):
                return True, str(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.parent / f".{destination.name}.tmp-{os.getpid()}"
        if temporary.exists():
            shutil.rmtree(temporary)
        shutil.copytree(source_root, temporary)
        try:
            temporary.chmod(0o700)
            for path in temporary.rglob("*"):
                if path.is_file():
                    path.chmod(0o600)
                elif path.is_dir():
                    path.chmod(0o700)
        except OSError:
            pass
        if destination.exists():
            backup = destination.with_name(f"{destination.name}.previous-{os.getpid()}")
            os.replace(destination, backup)
        os.replace(temporary, destination)
        return True, str(destination)
    except (OSError, json.JSONDecodeError) as exc:
        return False, f"could not install Codex marketplace snapshot at {destination}: {exc}"


def resolve_codex_marketplace_plugin_source(*, marketplace_root: Optional[Path] = None) -> Path:
    """Resolve the plugin source exactly as `codex plugin marketplace add` does."""
    root = marketplace_root or CODEX_MARKETPLACE_DIR
    manifest_path = root / ".agents" / "plugins" / "marketplace.json"
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    valid, reason = validate_codex_marketplace(payload)
    if not valid:
        raise ValueError(reason)
    source = payload["plugins"][0]["source"]
    if source.get("source") != "local":
        raise ValueError("Codex connector requires a local marketplace source")
    resolved = (root / str(source["path"])).resolve()
    try:
        resolved.relative_to(root.resolve())
    except ValueError as exc:
        raise ValueError("local marketplace source path must stay inside the marketplace root") from exc
    if not (resolved / ".codex-plugin" / "plugin.json").exists():
        raise FileNotFoundError(f"marketplace plugin source is missing: {resolved}")
    return resolved


def generate_codex_mcp_enable_block() -> str:
    return "\n".join(
        [
            f'[plugins."{CODEX_PLUGIN_ID}".mcp_servers."titan-memory"]',
            "enabled = true",
            'default_tools_approval_mode = "prompt"',
            "",
        ]
    )


def patch_codex_config(*, config_path: Optional[Path] = None) -> CodexConfigPatchResult:
    target = config_path or _default_codex_config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    before = target.read_text(encoding="utf-8") if target.exists() else ""
    backup_path: Optional[Path] = None
    headers = [f'[plugins."{plugin_id}".mcp_servers."titan-memory"]' for plugin_id in (CODEX_PLUGIN_ID, *CODEX_LEGACY_PLUGIN_IDS)]
    desired_block = generate_codex_mcp_enable_block().rstrip()

    lines = before.splitlines()
    replacement = desired_block.splitlines()
    rendered_lines: list[str] = []
    inserted = False
    idx = 0
    while idx < len(lines):
        if lines[idx].strip() in headers:
            if not inserted:
                rendered_lines.extend(replacement)
                inserted = True
            idx += 1
            while idx < len(lines):
                stripped = lines[idx].strip()
                if stripped.startswith("[") and stripped.endswith("]"):
                    break
                idx += 1
            continue
        rendered_lines.append(lines[idx])
        idx += 1
    if not inserted:
        rendered = before.rstrip()
        rendered = f"{rendered}\n\n{desired_block}\n" if rendered else f"{desired_block}\n"
    else:
        rendered = "\n".join(rendered_lines).rstrip() + "\n"

    if rendered == before:
        return {
            "ok": True,
            "path": str(target),
            "backup_path": None,
            "status": "already_configured",
            "detail": "Codex config already enables Titan MCP.",
        }

    if target.exists():
        backup_path = target.with_name(f"{target.name}.titan-backup")
        shutil.copyfile(target, backup_path)
    target.write_text(rendered, encoding="utf-8")
    return {
        "ok": True,
        "path": str(target),
        "backup_path": str(backup_path) if backup_path else None,
        "status": "configured" if not before else "updated",
        "detail": "Codex config now enables Titan MCP.",
    }


async def _list_titan_mcp_tools() -> List[str]:
    from entrypoints import mcp_server

    tools = await mcp_server.server.list_tools()
    return [tool.name for tool in tools]


async def list_titan_mcp_tools_async(agent: str = CODEX_AGENT_NAME) -> List[str]:
    configure_runtime_for_agent(agent)
    return await _list_titan_mcp_tools()


def list_titan_mcp_tools_for_agent(agent: str = CODEX_AGENT_NAME) -> List[str]:
    configure_runtime_for_agent(agent)
    return asyncio.run(_list_titan_mcp_tools())


def _contains_legacy_plugin_root(value: object) -> bool:
    if isinstance(value, str):
        return "${PLUGIN_ROOT}" in value
    if isinstance(value, dict):
        return any(_contains_legacy_plugin_root(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_legacy_plugin_root(item) for item in value)
    return False


def _validate_codex_mcp_transport(transport: object, *, source: str, plugin_root: Optional[Path] = None) -> dict:
    if _contains_legacy_plugin_root(transport):
        raise ValueError(
            f"Codex MCP config still uses the unsupported ${{PLUGIN_ROOT}} placeholder: {source}"
        )
    if not isinstance(transport, dict):
        raise ValueError(f"Codex MCP transport is not an object: {source}")
    if transport.get("type", "stdio") != "stdio":
        raise ValueError(f"Codex MCP transport must be stdio: {source}")
    command = transport.get("command")
    args = transport.get("args", [])
    cwd = transport.get("cwd", ".")
    env = transport.get("env", {})
    if not isinstance(command, str) or not command.strip():
        raise ValueError(f"Codex MCP transport needs a command: {source}")
    if not isinstance(args, list) or not all(isinstance(item, str) for item in args):
        raise ValueError(f"Codex MCP transport args must be an array of strings: {source}")
    if not isinstance(cwd, str) or not cwd:
        raise ValueError(f"Codex MCP transport cwd must be a path: {source}")
    cwd_path = Path(cwd)
    if plugin_root is not None:
        if cwd_path.is_absolute() or ".." in cwd_path.parts or (cwd != "." and not cwd.startswith("./")):
            raise ValueError(f"Codex MCP transport cwd must stay inside the plugin root: {source}")
    elif not cwd_path.is_absolute():
        raise ValueError(f"Codex MCP effective transport cwd must be absolute: {source}")
    if not isinstance(env, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in env.items()
    ):
        raise ValueError(f"Codex MCP transport env must be an object of strings: {source}")
    return {
        "command": command,
        "args": list(args),
        "cwd": cwd,
        "env": dict(env),
        "plugin_root": plugin_root,
        "config_path": Path(source),
    }


def load_codex_effective_mcp_transport(
    *, server_name: str = "titan-memory", run_fn=None
) -> dict:
    """Read the transport Codex will actually execute from its effective config."""
    runner = run_fn or subprocess.run
    try:
        result = runner(
            ["codex", "mcp", "get", server_name, "--json"],
            cwd=ROOT_DIR,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"could not query Codex MCP server '{server_name}': {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.strip() or f"exit code {result.returncode}"
        raise ValueError(f"Codex MCP server lookup failed: {detail}")
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Codex MCP server lookup returned invalid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("Codex MCP server lookup returned a non-object")
    return _validate_codex_mcp_transport(payload.get("transport"), source=f"codex mcp get {server_name}")


def load_codex_mcp_contract(*, plugin_root: Path, server_name: str = "titan-memory") -> dict:
    """Load the plugin-local MCP contract using Codex's materialized paths.

    Codex runs an MCP server with the plugin directory as its working root.
    It does not expand the old ``${PLUGIN_ROOT}`` placeholder in this file,
    so accepting that form here would make Doctor report a false green result.
    """
    root = plugin_root.expanduser().resolve()
    config_path = root / ".mcp.json"
    try:
        payload = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Codex MCP config is unreadable ({config_path}: {exc})") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("mcpServers"), dict):
        raise ValueError(f"Codex MCP config has no mcpServers object: {config_path}")
    server = payload["mcpServers"].get(server_name)
    if not isinstance(server, dict):
        raise ValueError(f"Codex MCP server '{server_name}' is missing: {config_path}")
    return _validate_codex_mcp_transport(server, source=str(config_path), plugin_root=root)


def codex_mcp_stdio_handshake(
    *,
    agent: str = CODEX_AGENT_NAME,
    timeout_sec: float = CODEX_MCP_TIMEOUT_SEC,
    popen_fn=subprocess.Popen,
    plugin_root: Optional[Path] = None,
    transport: Optional[dict] = None,
) -> tuple[bool, List[str], str]:
    """Exercise an MCP stdio contract through initialize/tools-list."""
    try:
        contract = transport or (
            load_codex_mcp_contract(plugin_root=plugin_root)
            if plugin_root is not None
            else load_codex_effective_mcp_transport()
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return False, [], str(exc)
    env = dict(os.environ)
    env.update(contract["env"])
    env["TITAN_AGENT_NAME"] = _normalize_agent_name(agent)
    env["TITAN_HOME"] = str(resolve_agent_titan_home(agent))
    env["TITAN_BASE_DIR"] = env["TITAN_HOME"]
    command = [contract["command"], *contract["args"]]
    cwd = (
        (contract["plugin_root"] / contract["cwd"]).resolve()
        if contract["plugin_root"] is not None
        else Path(contract["cwd"]).expanduser().resolve()
    )
    try:
        if contract["plugin_root"] is not None:
            cwd.relative_to(contract["plugin_root"])
    except ValueError:
        return False, [], "Codex MCP server cwd must stay inside the plugin root"
    process = None
    selector = selectors.DefaultSelector()
    response_queue = None
    reader_thread = None
    try:
        process = popen_fn(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=env,
            cwd=str(cwd),
        )
        if process.stdin is None or process.stdout is None:
            return False, [], "Codex MCP launcher did not expose stdio pipes"
        try:
            selector.register(process.stdout, selectors.EVENT_READ)
        except (OSError, ValueError):
            selector = None

        def start_stdout_reader() -> None:
            nonlocal response_queue, reader_thread
            if response_queue is not None:
                return
            # Windows pipes cannot be registered with ``select``. A dedicated
            # daemon reader keeps the blocking pipe operation away from the
            # handshake thread, so the configured timeout remains effective.
            response_queue = queue.Queue()

            def read_stdout() -> None:
                try:
                    while True:
                        line = process.stdout.readline()
                        if not line:
                            break
                        response_queue.put(("line", line))
                except Exception as exc:  # pragma: no cover - pipe failures are platform-specific
                    response_queue.put(("error", exc))
                finally:
                    response_queue.put(("eof", None))

            reader_thread = threading.Thread(target=read_stdout, name="titan-codex-mcp-reader", daemon=True)
            reader_thread.start()

        if selector is None:
            start_stdout_reader()

        def request(payload: dict, expected_id: int | None) -> dict:
            nonlocal selector
            process.stdin.write(json.dumps(payload) + "\n")
            process.stdin.flush()
            deadline = time.monotonic() + timeout_sec
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("timed out waiting for Codex MCP response")
                if selector is not None:
                    try:
                        ready = selector.select(remaining)
                    except (OSError, ValueError):
                        # Some Windows selector implementations accept a pipe
                        # during registration but fail once select() runs.
                        # Switch to the queue reader without restarting the
                        # deadline or consuming the child's output.
                        failed_selector = selector
                        selector = None
                        try:
                            failed_selector.close()
                        except Exception:
                            pass
                        start_stdout_reader()
                        continue
                    if not ready:
                        raise TimeoutError("timed out waiting for Codex MCP response")
                if selector is None:
                    try:
                        kind, payload = response_queue.get(timeout=remaining)
                    except queue.Empty as exc:
                        raise TimeoutError("timed out waiting for Codex MCP response") from exc
                    if kind == "error":
                        raise payload
                    if kind == "eof":
                        raise RuntimeError("Codex MCP launcher exited before responding")
                    line = payload
                else:
                    line = process.stdout.readline()
                if not line:
                    raise RuntimeError("Codex MCP launcher exited before responding")
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if expected_id is None or message.get("id") == expected_id:
                    return message

        initialize = request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "titan-doctor", "version": "1"},
                },
            },
            1,
        )
        if "error" in initialize:
            return False, [], f"Codex MCP initialize failed: {initialize['error']}"
        process.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}) + "\n")
        process.stdin.flush()
        listing = request({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}, 2)
        if "error" in listing:
            return False, [], f"Codex MCP tools/list failed: {listing['error']}"
        tools = listing.get("result", {}).get("tools", [])
        names = [tool.get("name") for tool in tools if isinstance(tool, dict) and isinstance(tool.get("name"), str)]
        return True, names, f"stdio handshake succeeded ({len(names)} tools)"
    except Exception as exc:
        return False, [], f"Codex MCP stdio handshake failed: {exc}"
    finally:
        if selector is not None:
            selector.close()
        if process is not None:
            try:
                process.terminate()
            except Exception:
                pass
            try:
                process.wait(timeout=2)
            except Exception:
                try:
                    process.kill()
                except Exception:
                    pass
                try:
                    process.wait(timeout=2)
                except Exception:
                    pass
        if reader_thread is not None:
            reader_thread.join(timeout=2)
        for stream_name in ("stdin", "stdout", "stderr"):
            stream = getattr(process, stream_name, None) if process is not None else None
            close = getattr(stream, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass


CODEX_REQUIRED_MCP_TOOLS = sorted(CORE_MCP_TOOLS)


def _codex_plugin_files_ok() -> tuple[bool, List[str]]:
    required_paths = [
        CODEX_PLUGIN_DIR / ".codex-plugin" / "plugin.json",
        CODEX_PLUGIN_DIR / ".mcp.json",
        CODEX_PLUGIN_DIR / "hooks" / "hooks.json",
        CODEX_PLUGIN_DIR / "scripts" / "titan_codex_hook.py",
        CODEX_PLUGIN_DIR / "scripts" / "titan_secret_detector.py",
        CODEX_PLUGIN_DIR / "scripts" / "titan_first_run.py",
        CODEX_PLUGIN_DIR / "scripts" / "titan_runtime.py",
        CODEX_PLUGIN_DIR / "README.md",
        CODEX_PLUGIN_DIR / "PRIVACY.md",
        CODEX_PLUGIN_DIR / "TERMS.md",
        CODEX_PLUGIN_DIR / ".agents" / "plugins" / "marketplace.json",
        CODEX_PLUGIN_DIR / "skills" / "titan-memory-workflow" / "SKILL.md",
    ]
    missing = [str(path) for path in required_paths if not path.exists()]
    return not missing, missing


def run_codex_list_tools(*, json_output: bool = False) -> int:
    tools = list_titan_mcp_tools_for_agent(CODEX_AGENT_NAME)
    if json_output:
        print(json.dumps({"server": "titan-memory", "count": len(tools), "tools": tools}, indent=2, sort_keys=True))
    else:
        print(f"titan-memory: {len(tools)} tools")
        for tool in tools:
            print(tool)
    return 0


def _safe_pending_recovery_report(report: object, *, apply: bool) -> Dict[str, object]:
    """Keep the recovery CLI to dry-run state and non-sensitive counters."""
    safe: Dict[str, object] = {"dry_run": not apply}
    if not isinstance(report, dict):
        return safe
    allowed = (
        "pending_sessions",
        "pending_events",
        "recoverable_completed_turns",
        "partial_turns",
        "active_turns",
        "missing_transcripts",
        "applied_turns",
        "stored_memories",
        "recovered_retries",
        "reconciled_extractions",
        "memoryless_recovery_scenes",
    )
    for key in allowed:
        value = report.get(key)
        if isinstance(value, (bool, int, float)):
            safe[key] = value
    return safe


def run_codex_recover_pending(*, apply: bool = False, session_ids: Optional[List[str]] = None) -> int:
    """Preview or apply recovery of pending Codex session events."""
    try:
        configure_runtime_for_agent(CODEX_AGENT_NAME)
        from app.runtime.context import get_runtime_context, hydrate_process_environment, reset_runtime_context_cache

        reset_runtime_context_cache()
        hydrate_process_environment(get_runtime_context())
        from integrations.codex_titan_plugin.pending_recovery import recover_pending_sessions

        report = recover_pending_sessions(
            apply=apply,
            session_ids=session_ids,
            pending_file=resolve_effective_spool_dir(CODEX_AGENT_NAME) / "pending_user_messages.json",
        )
    except (ImportError, OSError, RuntimeError, ValueError):
        print(json.dumps({"dry_run": not apply, "error": "pending recovery unavailable"}, sort_keys=True))
        return 1
    print(json.dumps(_safe_pending_recovery_report(report, apply=apply), indent=2, sort_keys=True))
    return 0


def run_codex_reinstall_plugin(*, dry_run: bool = False, config_path: Optional[Path] = None) -> int:
    config_target = config_path or _default_codex_config_path()
    marketplace_command = ["codex", "plugin", "marketplace", "add", str(CODEX_MARKETPLACE_DIR), "--json"]
    marketplace_cleanup = [
        ["codex", "plugin", "marketplace", "remove", name, "--json"]
        for name in CODEX_LEGACY_MARKETPLACE_NAMES
    ]
    plugin_cleanup = [
        ["codex", "plugin", "remove", plugin_id, "--json"]
        for plugin_id in (CODEX_PLUGIN_ID, *CODEX_LEGACY_PLUGIN_IDS)
    ]
    commands = [marketplace_command, *marketplace_cleanup, *plugin_cleanup]
    commands.append(["codex", "plugin", "add", CODEX_PLUGIN_ID, "--json"])
    if dry_run:
        print("[titan] Codex plugin reinstall plan:")
        for command in commands:
            print("  " + " ".join(command))
        print(f"  after final plugin add: patch Codex config {config_target}")
        return 0

    marketplace_ok, marketplace_detail = ensure_codex_marketplace_snapshot()
    if not marketplace_ok:
        print(f"[titan] {marketplace_detail}")
        return 1

    if shutil.which("codex") is None:
        print("[titan] Codex CLI not found on PATH.")
        print("[titan] Install Codex, then rerun: titan codex reinstall-plugin")
        return 1

    for idx, command in enumerate(commands):
        result = subprocess.run(command, cwd=ROOT_DIR, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            if idx == 0:
                print(f"[titan] Codex marketplace registration exited {result.returncode}.")
                if result.stderr.strip():
                    print(f"  stderr: {result.stderr.strip()}")
                return result.returncode
            is_marketplace_cleanup = command[1:4] == ["plugin", "marketplace", "remove"]
            if is_marketplace_cleanup or idx < len(commands) - 1:
                print(f"[titan] Warning: cleanup command exited {result.returncode} — the item may not be installed.")
                if result.stderr.strip():
                    print(f"  stderr: {result.stderr.strip()}")
            else:
                if result.stderr.strip():
                    print(result.stderr.strip())
                return result.returncode
    patch_result = patch_codex_config(config_path=config_target)
    print(f"[titan] {patch_result['detail']} ({patch_result['path']})")
    if patch_result["backup_path"]:
        print(f"[titan] Backup: {patch_result['backup_path']}")
    print(f"[titan] Codex plugin installed: {CODEX_PLUGIN_ID}")
    return 0


def _codex_plugin_registration_status() -> tuple[bool, str]:
    """Confirm Codex has exactly the canonical Titan plugin registration."""
    try:
        result = subprocess.run(
            ["codex", "plugin", "list", "--json"],
            cwd=ROOT_DIR,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"could not query Codex plugin registrations: {exc}"
    if result.returncode != 0:
        detail = result.stderr.strip() or f"exit code {result.returncode}"
        return False, f"could not query Codex plugin registrations: {detail}"
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        return False, f"Codex plugin list returned invalid JSON: {exc}"
    installed = payload.get("installed") if isinstance(payload, dict) else None
    if not isinstance(installed, list):
        return False, "Codex plugin list did not contain an installed array"
    canonical = next(
        (item for item in installed if isinstance(item, dict) and item.get("pluginId") == CODEX_PLUGIN_ID),
        None,
    )
    if not canonical or canonical.get("installed") is not True or canonical.get("enabled") is not True:
        return False, f"{CODEX_PLUGIN_ID} is not installed and enabled; run `titan codex reinstall-plugin`"
    legacy = sorted(
        str(item.get("pluginId"))
        for item in installed
        if isinstance(item, dict) and item.get("pluginId") in CODEX_LEGACY_PLUGIN_IDS
    )
    if legacy:
        return False, "legacy Titan plugin registrations remain: " + ", ".join(legacy)
    return True, f"{CODEX_PLUGIN_ID} is installed and enabled"


def run_codex_verify(*, config_path: Optional[Path] = None) -> int:
    config_target = config_path or _default_codex_config_path()
    trace_dir = resolve_effective_spool_dir(CODEX_AGENT_NAME)
    ok = True

    print("[titan] Codex verification")
    if shutil.which("codex"):
        print("[ok] Codex CLI found")
    else:
        ok = False
        print("[missing] Codex CLI not found on PATH")

    if shutil.which("codex"):
        registration_ok, registration_detail = _codex_plugin_registration_status()
        if registration_ok:
            print(f"[ok] Codex plugin registration: {registration_detail}")
        else:
            ok = False
            print(f"[missing] Codex plugin registration: {registration_detail}")

    plugin_ok, missing_plugin_files = _codex_plugin_files_ok()
    if plugin_ok:
        print(f"[ok] Codex plugin files: {CODEX_PLUGIN_DIR}")
    else:
        ok = False
        print("[missing] Codex plugin files:")
        for path in missing_plugin_files:
            print(f"  {path}")

    marketplace_path = CODEX_MARKETPLACE_DIR / ".agents" / "plugins" / "marketplace.json"
    marketplace_source: Optional[Path] = None
    if marketplace_path.exists():
        try:
            marketplace_payload = json.loads(marketplace_path.read_text(encoding="utf-8"))
            marketplace_ok, marketplace_reason = validate_codex_marketplace(marketplace_payload)
        except (OSError, json.JSONDecodeError) as exc:
            marketplace_ok, marketplace_reason = False, str(exc)
        if marketplace_ok:
            try:
                source_path = resolve_codex_marketplace_plugin_source(marketplace_root=CODEX_MARKETPLACE_DIR)
                marketplace_source = source_path
            except (OSError, ValueError, KeyError, TypeError) as exc:
                marketplace_ok, marketplace_reason = False, str(exc)
            if marketplace_ok:
                print(f"[ok] Codex marketplace snapshot: {marketplace_path} (source: {source_path})")
            else:
                ok = False
                print(f"[missing] Codex marketplace snapshot: {marketplace_reason}")
        else:
            ok = False
            print(f"[missing] Codex marketplace snapshot: {marketplace_reason}")
    else:
        ok = False
        print(f"[missing] Codex marketplace snapshot: {marketplace_path}")

    config_text = config_target.read_text(encoding="utf-8") if config_target.exists() else ""
    config_headers = [f'[plugins."{plugin_id}".mcp_servers."titan-memory"]' for plugin_id in (CODEX_PLUGIN_ID, *CODEX_LEGACY_PLUGIN_IDS)]
    canonical_header = config_headers[0]
    legacy_headers = [header for header in config_headers[1:] if header in config_text]
    if canonical_header in config_text and not legacy_headers:
        print(f"[ok] Codex config enables Titan MCP: {config_target}")
    elif legacy_headers:
        ok = False
        print(f"[missing] Codex config contains legacy Titan MCP blocks; rerun setup to remove them: {config_target}")
    else:
        ok = False
        print(f"[missing] Codex config enable block: {config_target}")

    try:
        from integrations.codex_titan_plugin.pending_recovery import (
            inspect_codex_stop_hook,
            pending_recovery_enabled,
            recover_pending_sessions,
        )

        hook = inspect_codex_stop_hook(config_target)
        if hook["plugin_enabled"] and hook["stop_configured"] and hook["stop_enabled"]:
            print("[ok] Codex Stop hook capture is enabled")
        else:
            print("[action] For automatic capture, open Codex, run /hooks, and approve or enable Titan's Stop hook. Manual memory tools can run independently.")
        pending = recover_pending_sessions(
            apply=False,
            pending_file=trace_dir / "pending_user_messages.json",
        )
        print(
            "[ok] Pending recovery: "
            f"{int(pending.get('pending_events') or 0)} event(s), "
            f"{int(pending.get('recoverable_completed_turns') or 0)} completed turn(s), "
            f"automatic={'on' if pending_recovery_enabled() else 'off'}"
        )
    except Exception:
        ok = False
        print("[missing] Pending recovery inspection failed")

    if trace_dir.exists():
        trace_count = len(list(trace_dir.glob("*.jsonl")))
        print(f"[ok] Codex trace dir: {trace_dir} ({trace_count} trace file(s))")
    else:
        ok = False
        print(f"[missing] Codex trace dir: {trace_dir}")

    # Use Codex's effective cache transport. The marketplace source can be
    # newer than the plugin cache that the current Codex process executes.
    handshake_ok, tools, handshake_detail = codex_mcp_stdio_handshake(agent=CODEX_AGENT_NAME)
    if not handshake_ok:
        ok = False
        print(f"[missing] Titan MCP launcher: {handshake_detail}")
    else:
        print(f"[ok] Titan MCP launcher: {handshake_detail}")
        missing_tools = [tool for tool in CODEX_REQUIRED_MCP_TOOLS if tool not in tools]
        if missing_tools:
            ok = False
            print(f"[missing] Titan MCP tools: {', '.join(missing_tools)}")
        else:
            print(f"[ok] Titan core MCP tools present ({len(tools)} tools exported)")

    if not ok:
        print("[titan] Resolve the installation checks above, then rerun titan codex verify.")
    try:
        _require_public_model_credentials(resolve_agent_titan_home(CODEX_AGENT_NAME), CODEX_AGENT_NAME)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(f"[missing] {exc}")
        return 1
    if not ok:
        return 1
    print("[titan] Codex memory tools are configured. Start a fresh Codex session to load them.")
    return 0


def _doctor_permission_issues(agent: str) -> list[str]:
    """Inspect shared and selected agent data without repairing it."""
    home = resolve_agent_titan_home(agent)
    roots = [TITAN_HOME, home]
    if os.getenv("TITAN_SHARED_HOME"):
        roots.append(Path(os.environ["TITAN_SHARED_HOME"]).expanduser())
    if home.parent.name == "agents":
        roots.append(home.parent.parent)
    effective_env = _read_agent_effective_env(home, {})
    for name in ("TITAN_BASE_DIR", "TITAN_SPOOL_DIR", "TITAN_MEMORY_DB_PATH", "TITAN_CLAUDE_DATA", "CLAUDE_PLUGIN_DATA", "TITAN_PLUGIN_RUNTIME_HOME", "TITAN_RUNTIME_HOME", "TITAN_RUNTIME_DIR", "TITAN_RUNTIME_MANIFEST", "TITAN_EXTRACTION_CONFIG_PATH", "TITAN_EMBEDDING_CONFIG_PATH"):
        value = os.environ.get(name) or effective_env.get(name)
        if value:
            path = Path(value).expanduser()
            if name == "TITAN_MEMORY_DB_PATH" and not path.is_absolute():
                path = home / path
            roots.append(path)
            if name == "TITAN_MEMORY_DB_PATH":
                roots.extend(Path(str(path) + suffix) for suffix in ("-journal", "-wal", "-shm"))
    settings_path = Path(effective_env.get("TITAN_SETTINGS_PATH") or home / "config" / "settings.yaml").expanduser()
    if settings_path.exists():
        try:
            settings = _load_yaml(settings_path)
            configured_db = settings.get("memory_store_sqlite_path") if isinstance(settings, dict) else None
            if isinstance(configured_db, str) and configured_db.strip():
                path = Path(configured_db).expanduser()
                if not path.is_absolute():
                    path = home / path
                roots.extend([path, *(Path(str(path) + suffix) for suffix in ("-journal", "-wal", "-shm"))])
        except (OSError, yaml.YAMLError):
            pass  # Other doctor checks report invalid configuration.
    issues: list[str] = []
    inspected: list[Path] = []
    for root in sorted({Path(os.path.abspath(root)) for root in roots}, key=lambda p: len(p.parts)):
        if any(root == parent or root.is_relative_to(parent) for parent in inspected):
            continue
        issues.extend(private_tree(root))
        inspected.append(root)
    return issues


def _report_permission_issues(agent: str) -> bool:
    issues = _doctor_permission_issues(agent)
    unsupported = [issue for issue in issues if issue.endswith("POSIX permission checks are unavailable on this platform")]
    for issue in unsupported:
        voice.warn(issue + "; Windows ACLs have not been verified")
    violations = [issue for issue in issues if issue not in unsupported and not issue.endswith("symbolic link (not followed)")]
    links = [issue for issue in issues if issue.endswith("symbolic link (not followed)")]
    for issue in links:
        path = Path(issue.removesuffix(": symbolic link (not followed)"))
        expected_runtime_link = (
            path.parent.name in {"bin", "Scripts"}
            and re.fullmatch(r"python(?:[0-9.]+)?(?:\.exe)?", path.name) is not None
            and any(part in {"runtime", "plugin-runtimes", ".venv"} for part in path.parts)
        )
        if not expected_runtime_link:
            voice.warn(issue)
    if not violations:
        return False
    voice.check(False, "Titan data permissions need attention")
    for issue in violations:
        voice.info(issue)
    return True


def run_codex_doctor(*, config_path: Optional[Path] = None) -> int:
    if _report_permission_issues(CODEX_AGENT_NAME):
        return 1
    return run_codex_verify(config_path=config_path)


def _require_public_model_credentials(
    agent_home: Path, agent_name: str, env_updates: Optional[Dict[str, str]] = None
) -> None:
    effective_env = _read_agent_effective_env(agent_home, env_updates or {})
    for kind in ("extraction", "embedding"):
        env_name = f"TITAN_{kind.upper()}_CONFIG_PATH"
        local_path = agent_home / "config" / f"{kind}_models.yaml"
        if env_name not in effective_env and local_path.is_file():
            effective_env[env_name] = str(local_path)
    provider_info = get_required_provider_envs(ROOT_DIR, effective_env)
    missing_keys = [key for key in provider_info["required_envs"] if not effective_env.get(key, "").strip()]
    if missing_keys:
        commands = "\n".join(f"  titan key set {key} --agent {agent_name}" for key in missing_keys)
        raise ValueError(f"Titan model credentials required: {', '.join(missing_keys)}.\n{commands}")


def _setup_public_agent_model_config(
    agent_home: Path,
    *,
    agent_name: str,
    agent_label: str,
    non_interactive: bool = False,
) -> Dict[str, str]:
    """Configure model files for a public coding-agent connector."""
    import tools.cli.titan_voice as voice

    extraction_cfg = _load_yaml(ROOT_DIR / "config" / "extraction_models.yaml")
    embedding_cfg = _load_yaml(ROOT_DIR / "config" / "embedding_models.yaml")

    if non_interactive:
        effective_env = _read_agent_effective_env(agent_home, {})
        env_updates: Dict[str, str] = {}
        for kind, cfg in (("extraction", extraction_cfg), ("embedding", embedding_cfg)):
            env_name = f"TITAN_{kind.upper()}_CONFIG_PATH"
            default_path = agent_home / "config" / f"{kind}_models.yaml"
            path = Path(effective_env.get(env_name) or default_path).expanduser().resolve()
            if path == default_path.resolve() and not path.exists():
                backend = cfg["current"]
                if kind == "extraction" and agent_name == CLAUDE_AGENT_NAME and backend == "opencode_go":
                    backend = "ollama"
                model = cfg[backend]["model"]
                path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
                    with os.fdopen(fd, "w", encoding="utf-8") as stream:
                        yaml.safe_dump(_set_config_backend_model(cfg, backend, model), stream, sort_keys=False)
                except FileExistsError:
                    pass
            local_config = _load_yaml(path)
            if not isinstance(local_config, dict) or not isinstance(local_config.get(local_config.get("current")), dict):
                raise ValueError(f"Select a valid {kind} backend in {path}.")
            env_updates[env_name] = str(path)
        env_file = agent_home / ".env"
        existing = load_env_file(env_file)
        upsert_env_keys(env_file, {key: value for key, value in env_updates.items() if value != existing.get(key)})
        _require_public_model_credentials(agent_home, agent_name, env_updates)
        return env_updates

    voice.section(
        "I need a model to read your conversations and decide what to remember.\n"
        f"Pick the one you want Titan Memory to use with {agent_label}."
    )
    provider_pick = voice.prompt_choice(
        "Which model provider should Titan use?",
        [
            ("openai", "OpenAI — simple and reliable"),
            ("anthropic", "Anthropic — Claude models via OpenRouter"),
            ("deepseek", "DeepSeek — DeepSeek models via OpenRouter"),
        ],
        default=1,
    )

    if provider_pick == "openai":
        _prompt_api_key_for_provider("OpenAI", "OPENAI_API_KEY", agent_home)
        extraction_choice = "openai"
        extraction_model = voice.prompt_choice(
            "Which OpenAI model?",
            [
                ("gpt-4o-mini", "gpt-4o-mini (recommended)"),
                ("gpt-4o", "gpt-4o"),
                ("gpt-4.1-mini", "gpt-4.1-mini"),
            ],
            default=1,
        )
    elif provider_pick == "anthropic":
        _prompt_api_key_for_provider("OpenRouter", "OPENROUTER_API_KEY", agent_home)
        extraction_choice = "openrouter"
        extraction_model = voice.prompt_choice(
            "Which Anthropic model?",
            [
                ("anthropic/claude-sonnet-4", "Claude Sonnet 4 (recommended)"),
                ("anthropic/claude-3.5-sonnet", "Claude 3.5 Sonnet"),
                ("anthropic/claude-3.5-haiku", "Claude 3.5 Haiku"),
            ],
            default=1,
        )
    else:
        _prompt_api_key_for_provider("OpenRouter", "OPENROUTER_API_KEY", agent_home)
        extraction_choice = "openrouter"
        extraction_model = voice.prompt_choice(
            "Which DeepSeek model?",
            [
                ("deepseek/deepseek-chat", "DeepSeek Chat (recommended)"),
                ("deepseek/deepseek-reasoner", "DeepSeek Reasoner"),
                ("deepseek/deepseek-chat-v3.1", "DeepSeek Chat v3.1"),
            ],
            default=1,
        )

    embedding_choice = "ollama"
    embedding_model = "nomic-embed-text:v1.5"
    voice.section(
        "For memory search, Titan uses nomic-embed-text:v1.5 through Ollama.\n"
        "This model runs locally and is required for semantic search."
    )
    if voice.confirm("Download nomic-embed-text:v1.5 now?", default_yes=True):
        voice.step("Downloading nomic-embed-text:v1.5")
        try:
            subprocess.run(["ollama", "pull", embedding_model], check=True, text=True, timeout=300)
            voice.success("nomic-embed-text:v1.5 is ready")
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError):
            voice.warn(f"I couldn't download {embedding_model}. Run: ollama pull {embedding_model}")
    else:
        voice.warn(f"Skipping download. Run this later before using memory search: ollama pull {embedding_model}")

    extraction_cfg = _set_config_backend_model(extraction_cfg, extraction_choice, extraction_model)
    embedding_cfg = _set_config_backend_model(embedding_cfg, embedding_choice, embedding_model)
    extraction_path, embedding_path = _write_agent_model_configs(agent_home, extraction_cfg, embedding_cfg)

    env_updates: Dict[str, str] = {
        "TITAN_EXTRACTION_CONFIG_PATH": str(extraction_path),
        "TITAN_EMBEDDING_CONFIG_PATH": str(embedding_path),
    }
    upsert_env_keys(agent_home / ".env", env_updates)
    _require_public_model_credentials(agent_home, agent_name, env_updates)

    voice.success(f"Config saved to {agent_home}")
    voice.model_picked(extraction_model, extraction_choice)
    voice.model_picked(embedding_model, embedding_choice)
    return env_updates


def _setup_codex_model_config(agent_home: Path, *, non_interactive: bool = False) -> Dict[str, str]:
    return _setup_public_agent_model_config(
        agent_home,
        agent_name=CODEX_AGENT_NAME,
        agent_label="Codex",
        non_interactive=non_interactive,
    )


def _setup_claude_model_config(agent_home: Path, *, non_interactive: bool = False) -> Dict[str, str]:
    return _setup_public_agent_model_config(
        agent_home,
        agent_name=CLAUDE_AGENT_NAME,
        agent_label="Claude Code",
        non_interactive=non_interactive,
    )


def run_setup_codex(
    *,
    dry_run: bool = False,
    verify: bool = False,
    config_path: Optional[Path] = None,
    skip_plugin_install: bool = False,
    non_interactive: bool = False,
) -> int:
    config_target = config_path or _default_codex_config_path()
    trace_dir = resolve_effective_spool_dir(CODEX_AGENT_NAME)

    if verify:
        return run_codex_verify(config_path=config_target)

    if dry_run:
        print("[titan] Codex setup dry run")
        print(f"- Ensure agent home: {resolve_agent_titan_home(CODEX_AGENT_NAME)}")
        print(f"- Ensure trace dir: {trace_dir}")
        print("- Configure extraction model and nomic embedding model")
        print(f"- Verify plugin files: {CODEX_PLUGIN_DIR}")
        print(f"- Materialize official marketplace tree: {CODEX_MARKETPLACE_DIR}")
        if not skip_plugin_install:
            print(f"- Reinstall Codex plugin: {CODEX_PLUGIN_ID}")
            print(f"- Patch Codex config after final plugin add: {config_target}")
        else:
            print(f"- Patch Codex config: {config_target}")
        print("- Smoke-test local Titan MCP tool exports")
        print("- Show first-run guidance: python3 integrations/codex_titan_plugin/scripts/titan_first_run.py")
        print("- Manual final step: in Codex run /hooks and trust Titan Memory")
        return 0

    agent_home = bootstrap_agent_home(CODEX_AGENT_NAME)
    secure_directory(trace_dir)
    try:
        _setup_codex_model_config(agent_home, non_interactive=non_interactive)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(f"[titan] Codex setup needs attention: {exc}", file=sys.stderr)
        return 1
    marketplace_ok, marketplace_detail = ensure_codex_marketplace_snapshot()
    if not marketplace_ok:
        print(f"[titan] Codex marketplace setup failed: {marketplace_detail}")
        return 1
    print(f"[titan] Codex marketplace snapshot: {marketplace_detail}")
    plugin_ok, missing_plugin_files = _codex_plugin_files_ok()
    if not plugin_ok:
        print("[titan] Codex plugin files are incomplete:")
        for path in missing_plugin_files:
            print(f"  {path}")
        return 1

    if not skip_plugin_install:
        reinstall_code = run_codex_reinstall_plugin(config_path=config_target)
        if reinstall_code != 0:
            return reinstall_code
    else:
        patch_result = patch_codex_config(config_path=config_target)
        print(f"[titan] {patch_result['detail']} ({patch_result['path']})")
        if patch_result["backup_path"]:
            print(f"[titan] Backup: {patch_result['backup_path']}")

    print("[titan] Runtime and configuration are installed. Run `titan codex verify` to exercise the exact MCP launcher.")
    managed_manifest = Path(os.getenv("TITAN_RUNTIME_MANIFEST", str(Path.home() / ".titan" / "runtime" / "current.json"))).expanduser()
    if not managed_manifest.exists():
        print("[titan] Managed MCP runtime is not activated yet. Repair it with: npx -y titan-memory-cli@latest setup codex")
    print("[titan] Next manual step: open Codex, run /hooks, and trust Titan Memory.")
    print("[titan] Then run: titan codex verify")
    return 0


def load_claude_mcp_contract(
    *,
    plugin_root: Path = CLAUDE_PLUGIN_DIR,
    plugin_data: Optional[Path] = None,
    agent: str = CLAUDE_AGENT_NAME,
) -> dict:
    """Resolve Claude plugin placeholders into the exact stdio transport."""

    root = plugin_root.expanduser().resolve()
    data = (plugin_data or Path(os.getenv("CLAUDE_PLUGIN_DATA", Path.home() / ".titan" / "claude-plugin"))).expanduser().resolve()
    config_path = root / ".mcp.json"
    try:
        payload = json.loads(config_path.read_text(encoding="utf-8"))
        server = payload["mcpServers"]["titan-memory"]
    except (OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Claude MCP config is unreadable ({config_path}: {exc})") from exc
    if not isinstance(server, dict):
        raise ValueError(f"Claude MCP server is not an object: {config_path}")

    replacements = {
        "${CLAUDE_PLUGIN_ROOT}": str(root),
        "${CLAUDE_PLUGIN_DATA}": str(data),
        "${user_config.agent_name}": _normalize_agent_name(agent),
        "${user_config.opencode_go_api_key}": "",
    }

    def resolve(value: object) -> object:
        if isinstance(value, str):
            for marker, replacement in replacements.items():
                value = value.replace(marker, replacement)
            return value
        if isinstance(value, list):
            return [resolve(item) for item in value]
        if isinstance(value, dict):
            return {str(key): resolve(item) for key, item in value.items()}
        return value

    resolved = resolve(server)
    if not isinstance(resolved, dict):
        raise ValueError(f"Claude MCP server is invalid: {config_path}")
    command = resolved.get("command")
    args = resolved.get("args", [])
    env = resolved.get("env", {})
    if not isinstance(command, str) or not command.strip():
        raise ValueError("Claude MCP transport needs a command")
    if not isinstance(args, list) or not all(isinstance(item, str) for item in args):
        raise ValueError("Claude MCP transport args must be strings")
    if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
        raise ValueError("Claude MCP transport env must contain strings")
    return {
        "command": command,
        "args": args,
        "cwd": ".",
        "env": env,
        "plugin_root": root,
        "config_path": config_path,
    }


def claude_mcp_stdio_handshake(
    *,
    plugin_root: Path = CLAUDE_PLUGIN_DIR,
    plugin_data: Optional[Path] = None,
    timeout_sec: float = CODEX_MCP_TIMEOUT_SEC,
    popen_fn=subprocess.Popen,
) -> tuple[bool, List[str], str]:
    try:
        contract = load_claude_mcp_contract(
            plugin_root=plugin_root,
            plugin_data=plugin_data,
            agent=CLAUDE_AGENT_NAME,
        )
    except ValueError as exc:
        return False, [], str(exc)
    ok, tools, detail = codex_mcp_stdio_handshake(
        agent=CLAUDE_AGENT_NAME,
        timeout_sec=timeout_sec,
        popen_fn=popen_fn,
        transport=contract,
    )
    return ok, tools, detail.replace("Codex MCP", "Claude MCP")


def _claude_plugin_files_ok() -> tuple[bool, List[str]]:
    required_paths = [CLAUDE_PLUGIN_DIR / relative for relative in _CLAUDE_PLUGIN_RELEASE_FILES]
    missing = [str(path) for path in required_paths if not path.is_file() or path.is_symlink()]
    return not missing, missing


def run_claude_list_tools(*, json_output: bool = False) -> int:
    ok, tools, detail = claude_mcp_stdio_handshake()
    if not ok:
        if json_output:
            print(json.dumps({"server": "titan-memory", "count": 0, "tools": [], "error": detail}, indent=2, sort_keys=True))
        else:
            print(f"[missing] Titan MCP launcher: {detail}")
        return 1
    if json_output:
        print(json.dumps({"server": "titan-memory", "count": len(tools), "tools": tools}, indent=2, sort_keys=True))
    else:
        print(f"titan-memory: {len(tools)} tools")
        for tool in tools:
            print(tool)
    return 0


def _claude_plugin_registration_status() -> tuple[bool, str]:
    try:
        result = subprocess.run(
            ["claude", "plugin", "list", "--json"],
            cwd=ROOT_DIR,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"could not query Claude plugin registrations: {exc}"
    if result.returncode != 0:
        return False, result.stderr.strip() or f"Claude plugin list exited {result.returncode}"
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        return False, f"Claude plugin list returned invalid JSON: {exc}"
    if not isinstance(payload, list):
        return False, "Claude plugin list did not return an array"
    plugin = next((item for item in payload if isinstance(item, dict) and item.get("id") == CLAUDE_PLUGIN_ID), None)
    if not plugin or plugin.get("enabled") is not True:
        return False, f"{CLAUDE_PLUGIN_ID} is not installed and enabled"
    errors = plugin.get("errors")
    if isinstance(errors, list) and errors:
        return False, "; ".join(str(error) for error in errors)
    return True, f"{CLAUDE_PLUGIN_ID} is installed, enabled, and error-free"


def run_claude_reinstall_plugin(*, dry_run: bool = False) -> int:
    commands = [
        (["claude", "plugin", "uninstall", CLAUDE_PLUGIN_ID, "--keep-data"], True),
        (["claude", "plugin", "marketplace", "remove", CLAUDE_MARKETPLACE_NAME], True),
        (["claude", "plugin", "marketplace", "add", str(CLAUDE_MARKETPLACE_DIR)], False),
        (["claude", "plugin", "install", CLAUDE_PLUGIN_ID], False),
    ]
    if dry_run:
        print("[titan] Claude Code plugin reinstall plan:")
        for command, _optional in commands:
            print("  " + " ".join(command))
        return 0

    marketplace_ok, detail = ensure_claude_marketplace_snapshot()
    if not marketplace_ok:
        print(f"[titan] {detail}")
        return 1
    if shutil.which("claude") is None:
        print("[titan] Claude Code CLI not found on PATH.")
        print("[titan] Install Claude Code, then rerun: titan claude reinstall-plugin")
        return 1

    for command, optional in commands:
        result = subprocess.run(command, cwd=ROOT_DIR, capture_output=True, text=True, timeout=120)
        if result.returncode == 0:
            continue
        if optional:
            continue
        detail = result.stderr.strip() or result.stdout.strip() or f"exit code {result.returncode}"
        print(f"[titan] Claude plugin command failed: {' '.join(command)}")
        print(f"  {detail}")
        return result.returncode or 1
    print(f"[titan] Claude Code plugin installed: {CLAUDE_PLUGIN_ID}")
    print("[titan] Restart Claude Code or run /reload-plugins in an active session.")
    return 0


def run_claude_verify() -> int:
    trace_dir = resolve_effective_spool_dir(CLAUDE_AGENT_NAME)
    ok = True
    print("[titan] Claude Code verification")

    if shutil.which("claude"):
        print("[ok] Claude Code CLI found")
        registration_ok, registration_detail = _claude_plugin_registration_status()
        print(f"[{'ok' if registration_ok else 'missing'}] Claude plugin registration: {registration_detail}")
        ok = registration_ok and ok
    else:
        print("[missing] Claude Code CLI not found on PATH")
        ok = False

    plugin_ok, missing = _claude_plugin_files_ok()
    if plugin_ok:
        print(f"[ok] Claude plugin files: {CLAUDE_PLUGIN_DIR}")
    else:
        ok = False
        print("[missing] Claude plugin files:")
        for path in missing:
            print(f"  {path}")

    marketplace_path = CLAUDE_MARKETPLACE_DIR / ".claude-plugin" / "marketplace.json"
    if marketplace_path.exists():
        try:
            payload = json.loads(marketplace_path.read_text(encoding="utf-8"))
            marketplace_ok, reason = validate_claude_marketplace(payload)
            if marketplace_ok:
                resolve_claude_marketplace_plugin_source(marketplace_root=CLAUDE_MARKETPLACE_DIR)
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            marketplace_ok, reason = False, str(exc)
    else:
        marketplace_ok, reason = False, f"missing {marketplace_path}"
    print(f"[{'ok' if marketplace_ok else 'missing'}] Claude marketplace snapshot: {reason if not marketplace_ok else marketplace_path}")
    ok = marketplace_ok and ok

    if trace_dir.exists():
        print(f"[ok] Claude trace dir: {trace_dir} ({len(list(trace_dir.glob('*.jsonl')))} trace file(s))")
    else:
        print(f"[missing] Claude trace dir: {trace_dir}")
        ok = False

    handshake_ok, tools, handshake_detail = claude_mcp_stdio_handshake()
    missing_tools = [tool for tool in CODEX_REQUIRED_MCP_TOOLS if tool not in tools]
    if not handshake_ok:
        print(f"[missing] Titan MCP launcher: {handshake_detail}")
        ok = False
    elif missing_tools:
        print(f"[missing] Titan MCP tools: {', '.join(missing_tools)}")
        ok = False
    else:
        print(f"[ok] Titan MCP launcher: {handshake_detail}")
        print(f"[ok] Titan MCP tools: {len(tools)} exported")

    agent_home = resolve_agent_titan_home(CLAUDE_AGENT_NAME)
    effective_env = _read_agent_effective_env(agent_home, {})
    provider_info = get_required_provider_envs(ROOT_DIR, effective_env)
    missing_envs = [
        str(name)
        for name in provider_info.get("required_envs", [])
        if not effective_env.get(str(name))
    ]
    extraction_backend = str(provider_info.get("extraction_backend") or "unknown")
    embedding_backend = str(provider_info.get("embedding_backend") or "unknown")
    print(f"[info] Titan models: extraction={extraction_backend}, embedding={embedding_backend}")
    if missing_envs:
        print(f"[missing] Titan model credentials: {', '.join(missing_envs)}")
        ok = False
    else:
        print("[ok] Titan model credentials")
    if "ollama" in {extraction_backend, embedding_backend}:
        required_models: List[str] = []
        for config_key, backend in (
            ("extraction_config_path", extraction_backend),
            ("embedding_config_path", embedding_backend),
        ):
            if backend != "ollama":
                continue
            config = _load_yaml(Path(str(provider_info[config_key])))
            model = str((config.get("ollama") or {}).get("model") or "").strip()
            if model and model not in required_models:
                required_models.append(model)
        ollama_ok, guidance = _check_required_ollama_models(required_models)
        if ollama_ok:
            print(f"[ok] Ollama models: {', '.join(required_models)}")
        else:
            ok = False
            print("[missing] Ollama runtime/models")
            for line in guidance:
                print(f"  {line}")

    if ok:
        print("[titan] Claude Code setup looks ready.")
        return 0
    print("[titan] Fix: titan setup claude-code")
    return 1


def run_claude_doctor() -> int:
    if _report_permission_issues(CLAUDE_AGENT_NAME):
        return 1
    return run_claude_verify()


def run_setup_claude(
    *,
    dry_run: bool = False,
    verify: bool = False,
    skip_plugin_install: bool = False,
    non_interactive: bool = False,
) -> int:
    trace_dir = resolve_effective_spool_dir(CLAUDE_AGENT_NAME)
    if verify:
        return run_claude_verify()
    if dry_run:
        print("[titan] Claude Code setup dry run")
        print(f"- Ensure agent home: {resolve_agent_titan_home(CLAUDE_AGENT_NAME)}")
        print(f"- Ensure trace dir: {trace_dir}")
        print("- Configure extraction and embedding models for Claude Code")
        print(f"- Materialize Claude marketplace: {CLAUDE_MARKETPLACE_DIR}")
        if not skip_plugin_install:
            print(f"- Install Claude plugin: {CLAUDE_PLUGIN_ID}")
        print("- Verify plugin registration, model credentials, and Titan MCP tools")
        return 0

    agent_home = bootstrap_agent_home(CLAUDE_AGENT_NAME)
    secure_directory(trace_dir)
    try:
        _setup_claude_model_config(agent_home, non_interactive=non_interactive)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(f"[titan] Claude Code setup needs attention: {exc}", file=sys.stderr)
        return 1
    marketplace_ok, detail = ensure_claude_marketplace_snapshot()
    if not marketplace_ok:
        print(f"[titan] Claude marketplace setup failed: {detail}")
        return 1
    print(f"[titan] Claude marketplace snapshot: {detail}")
    plugin_ok, missing = _claude_plugin_files_ok()
    if not plugin_ok:
        print("[titan] Claude plugin files are incomplete:")
        for path in missing:
            print(f"  {path}")
        return 1
    if not skip_plugin_install:
        result = run_claude_reinstall_plugin()
        if result != 0:
            return result
    else:
        print(f"[titan] Plugin install skipped. Marketplace is ready at {CLAUDE_MARKETPLACE_DIR}")
    print("[titan] Run `titan claude verify` after restarting Claude Code or /reload-plugins.")
    return 0


def _claude_runtime_state_paths() -> List[Path]:
    roots: List[Path] = []
    for raw in (
        os.getenv("TITAN_CLAUDE_DATA"),
        os.getenv("CLAUDE_PLUGIN_DATA"),
        str(Path.home() / ".titan" / "claude-plugin"),
        str(Path.home() / ".claude" / "plugins" / "data" / "titan-memory-titan-pi-memory"),
    ):
        if not raw:
            continue
        root = Path(raw).expanduser().resolve()
        if root not in roots:
            roots.append(root)
    return [root / "runtime" / CLAUDE_AGENT_NAME / "daemon.json" for root in roots]


def _process_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _stop_verified_claude_runtime(*, timeout: float = 5.0) -> tuple[bool, str]:
    """Stop only an authenticated runtime whose live identity matches private state."""

    from urllib.error import HTTPError, URLError
    from urllib.request import Request
    from app.api.security import local_http_opener

    opener = local_http_opener()

    for path in _claude_runtime_state_paths():
        if not path.exists():
            continue
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            pid = int(state["pid"])
            port = int(state["port"])
            token = str(state["token"])
            nonce = str(state.get("owner_nonce") or "")
            started_at = float(state.get("started_at") or 0.0)
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            return False, f"refusing purge because Claude runtime state is invalid: {path}: {exc}"
        if not _process_alive(pid):
            continue
        headers = {"X-Titan-Claude-Token": token}
        try:
            identity_request = Request(f"http://127.0.0.1:{port}/identity", headers=headers)
            with opener.open(identity_request, timeout=1.0) as response:
                identity = json.loads(response.read().decode("utf-8"))
        except (OSError, HTTPError, URLError, ValueError, json.JSONDecodeError) as exc:
            return False, f"refusing purge because active Claude runtime identity could not be verified: {exc}"
        if (
            int(identity.get("pid") or 0) != pid
            or str(identity.get("owner_nonce") or "") != nonce
            or float(identity.get("started_at") or 0.0) != started_at
        ):
            return False, "refusing purge because Claude runtime state does not match the live owner"
        try:
            shutdown_request = Request(
                f"http://127.0.0.1:{port}/shutdown",
                data=b"{}",
                headers={**headers, "Content-Type": "application/json"},
                method="POST",
            )
            with opener.open(shutdown_request, timeout=1.0) as response:
                result = json.loads(response.read().decode("utf-8"))
            if result.get("ok") is not True:
                return False, "Claude runtime rejected graceful shutdown"
        except (OSError, HTTPError, URLError, ValueError, json.JSONDecodeError) as exc:
            return False, f"Claude runtime shutdown failed: {exc}"
        deadline = time.monotonic() + timeout
        while _process_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        if _process_alive(pid):
            return False, "Claude runtime is still active; purge refused"
    return True, "Claude runtime is stopped"


def _claude_runtime_purge_targets(*, traces_only: bool) -> List[Path]:
    targets: List[Path] = []
    for state in _claude_runtime_state_paths():
        runtime_dir = state.parent.resolve()
        if runtime_dir.name != CLAUDE_AGENT_NAME or runtime_dir.parent.name != "runtime":
            continue
        target = runtime_dir / "fallback" if traces_only else runtime_dir
        if target not in targets:
            targets.append(target)
    return targets


def run_claude_purge(*, apply: bool = False, yes: bool = False, traces_only: bool = False) -> int:
    agent_home = resolve_agent_titan_home(CLAUDE_AGENT_NAME).resolve()
    expected_parent = (TITAN_HOME / "agents").resolve()
    try:
        agent_home.relative_to(expected_parent)
    except ValueError:
        print(f"[titan] Refusing purge outside Titan agent storage: {agent_home}")
        return 1
    if agent_home.name != CLAUDE_AGENT_NAME:
        print(f"[titan] Refusing purge of non-Claude namespace: {agent_home}")
        return 1
    target = resolve_effective_spool_dir(CLAUDE_AGENT_NAME).resolve() if traces_only else agent_home
    try:
        target.relative_to(agent_home)
    except ValueError:
        print(f"[titan] Refusing purge outside Claude namespace: {target}")
        return 1
    label = "Claude raw traces" if traces_only else "the complete Claude Titan namespace"
    purge_targets = [target, *_claude_runtime_purge_targets(traces_only=traces_only)]
    print(f"[titan] Purge targets ({label}):")
    for purge_target in purge_targets:
        print(f"  {purge_target}")
    if not apply:
        print("[titan] Dry run only. Re-run with --apply --yes to delete them.")
        return 0
    if not yes:
        print("[titan] Refusing destructive purge without --yes.")
        return 1
    runtime_stopped, runtime_detail = _stop_verified_claude_runtime()
    if not runtime_stopped:
        print(f"[titan] {runtime_detail}")
        return 1
    for purge_target in purge_targets:
        if purge_target.exists():
            shutil.rmtree(purge_target)
        print(f"[titan] Removed: {purge_target}")
    return 0


def _save_env_updates_for_agent(agent_home: Path, updates: Dict[str, str]) -> List[Path]:
    written: List[Path] = []
    if not updates:
        return written
    for env_file in (TITAN_HOME / ".env", agent_home / ".env"):
        result = upsert_env_keys(env_file, updates)
        if result["updated_keys"]:
            written.append(env_file)
    return written


def _print_manual_opencode_config(agent: str) -> None:
    print("[titan] Paste this block into your OpenCode config manually:")
    print()
    print(generate_mcp_block(agent=agent, mode="stdio"))


def run_init(
    *,
    agent: str = DEFAULT_AGENT_NAME,
    scope: InstallScope = "global",
    non_interactive: bool = False,
    skip_test: bool = False,
) -> int:
    import tools.cli.titan_voice as voice

    voice.section("Starting onboarding...\n")
    voice.info("Tip: `titan setup` is the new command for this. It does the same thing.")
    voice.info("Run: titan setup opencode")
    return 1


def run_doctor(*, agent: str = DEFAULT_AGENT_NAME) -> int:
    import tools.cli.titan_voice as voice

    normalized_agent = _normalize_agent_name(agent)
    if _report_permission_issues(normalized_agent):
        return 1
    agent_home = bootstrap_agent_home(normalized_agent)
    trace_dir = resolve_effective_spool_dir(normalized_agent)
    effective_env = _read_agent_effective_env(agent_home, {})
    provider_info = get_required_provider_envs(ROOT_DIR, env=effective_env)
    missing_required = [name for name in provider_info["required_envs"] if not effective_env.get(name)]

    plugin_candidates = [
        Path.home() / ".config" / "opencode" / "plugins" / "titan_v2_spool_plugin.ts",
        ROOT_DIR / ".opencode" / "plugins" / "titan_v2_spool_plugin.ts",
    ]
    plugin_path = next((path for path in plugin_candidates if path.exists()), plugin_candidates[0])

    voice.section(f"Let me check on you...\n")

    if missing_required:
        voice.check(False, f"Memory brain — missing API key(s): {', '.join(missing_required)}")
        fix_key = missing_required[0]
        voice.error(
            f"I need your {fix_key} to check the memory brain.",
            fix=f"titan key set {fix_key} --agent {normalized_agent}",
        )
        return 1
    else:
        backend = provider_info.get("extraction_backend", "unknown")
        voice.check(True, f"Memory brain is working ({backend})")

    if plugin_path.exists():
        voice.check(True, f"OpenCode plugin — found at {plugin_path}")
    else:
        voice.check(False, "OpenCode plugin — not found")
        voice.error(
            "The plugin isn't installed yet.",
            fix=f"titan setup {normalized_agent}",
        )
        return 1

    if missing_required:
        voice.error(
            "Titan isn't memory-ready yet.",
            fix=f"titan key set {missing_required[0]} --agent {normalized_agent}",
        )
        return 1

    pid_file = agent_home / "server.pid"
    pid_file_stale = False
    default_runtime_port = "8002" if normalized_agent == "pi" else "8000"
    runtime_port = int(os.getenv("TITAN_PORT", os.getenv("TITAN_PI_PORT", default_runtime_port)))
    if pid_file.exists():
        try:
            stored_pid = int(pid_file.read_text().strip())
        except (ValueError, OSError):
            stored_pid = None
        try:
            import urllib.request
            from app.api.security import http_token, local_http_opener
            request = urllib.request.Request(f"http://127.0.0.1:{runtime_port}/api/runtime", headers={"X-Titan-Token": http_token(agent_home)})
            req = local_http_opener().open(request, timeout=3)
            runtime = json.loads(req.read())
            actual_pid = runtime.get("pid")
            if actual_pid and stored_pid and actual_pid != stored_pid:
                pid_file_stale = True
        except Exception:
            actual_pid = None
        if pid_file_stale:
            voice.warn(f"server.pid ({stored_pid}) is stale — actual pid is {actual_pid}")
        elif actual_pid:
            voice.check(True, f"Server running — pid {actual_pid} on port {runtime_port}")

    result = run_connected_loop_test(plugin_path=plugin_path, agent=normalized_agent)
    if result["ok"]:
        retrieval_count = result.get("retrieval_count", 0)
        voice.check(True, f"Live retrieval — got {retrieval_count} memory" + ("ies" if retrieval_count != 1 else ""))
        if retrieval_count > 0:
            voice.outro_success(
                "Everything's working. I'm actively remembering. \U0001f9e0",
                [],
                f"Keep chatting — I'll keep capturing memories.",
            )
        else:
            voice.outro_success(
                "Titan is working! OpenCode is now capturing your conversations.",
                [],
                f"Send another message and run: {_doctor_command_for_agent(normalized_agent)}",
            )
        return 0

    if "no plugin events found" in result["issues"]:
        voice.warn("I haven't caught any events from OpenCode yet.")
        voice.info(f"Start a conversation in OpenCode, then run: {_doctor_command_for_agent(normalized_agent)}")
        voice.outro_success(
            "Waiting for first capture.",
            [],
            f"Once you've chatted, run: {_doctor_command_for_agent(normalized_agent)}",
        )
        return 0

    issue_summary = ", ".join(result["issues"])
    voice.error(
        f"Something isn't working: {issue_summary}",
        fix=_doctor_command_for_agent(normalized_agent),
    )
    if result.get("detail"):
        voice.info(result["detail"])
    return 1


def run_patterns_command(args: argparse.Namespace) -> int:
    configure_runtime_for_agent(args.agent)
    from app.patterns.api import (
        PatternEvidencePacketRequest,
        PatternMarkProcessedRequest,
        accept_pattern,
        get_evidence_packet,
        get_pattern,
        get_pattern_status,
        list_patterns,
        mark_processed,
        reject_pattern,
    )

    if args.patterns_command == "status":
        payload = get_pattern_status()
    elif args.patterns_command == "list":
        payload = list_patterns(status=args.status, scope=args.scope, limit=args.limit)
    elif args.patterns_command == "show":
        payload = get_pattern(args.pattern_id)
    elif args.patterns_command == "evidence":
        payload = get_evidence_packet(
            PatternEvidencePacketRequest(
                batch_size=args.batch_size,
                context_limit=args.context_limit,
                session_id=args.session_id,
                mode=args.mode,
                packet_type=args.packet_type,
            )
        )
    elif args.patterns_command == "accept":
        payload = accept_pattern(args.pattern_id)
    elif args.patterns_command == "reject":
        payload = reject_pattern(args.pattern_id)
    elif args.patterns_command == "mark-processed":
        payload = mark_processed(
            PatternMarkProcessedRequest(
                memory_ids=args.memory_id,
                pattern_ids=args.pattern_id or [],
                status=args.status,
                mode=args.mode,
                error=args.error,
            )
        )
    else:
        raise ValueError(f"Unsupported patterns command: {args.patterns_command}")
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


def run_share(args: argparse.Namespace) -> int:
    if not args.patterns:
        raise ValueError("Only `titan share --patterns` is supported right now.")
    configure_runtime_for_agent(args.agent)
    from app.patterns.bundle import export_pattern_bundle

    statuses = list(args.status or ["accepted"])
    if args.include_candidates and "candidate" not in statuses:
        statuses.append("candidate")
    bundle = export_pattern_bundle(
        statuses=statuses,
        scopes=list(args.scope or []),
        include_memory_summaries=not args.no_memory_summaries,
        include_progress=not args.no_progress,
        limit=args.limit,
    )
    payload = json.dumps(bundle, indent=2, sort_keys=True)
    if args.output:
        output_path = Path(args.output).expanduser()
        from app.storage.sessions import atomic_write_text

        atomic_write_text(output_path, payload + "\n")
        print(f"[titan] Pattern bundle written: {output_path}")
        print(f"[titan] Patterns: {len(bundle.get('patterns', []))}; evidence: {len(bundle.get('evidence', []))}")
    else:
        print(payload)
    return 0


def run_import_bundle(args: argparse.Namespace) -> int:
    if not args.patterns:
        raise ValueError("Only `titan import --patterns <path>` is supported right now.")
    configure_runtime_for_agent(args.agent)
    from app.patterns.bundle import import_pattern_bundle

    input_path = Path(args.patterns).expanduser()
    bundle = json.loads(input_path.read_text(encoding="utf-8"))
    result = import_pattern_bundle(bundle, overwrite=args.overwrite, import_progress=not args.no_progress)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def run_scene_backfill_evidence(*, agent: str = DEFAULT_AGENT_NAME, apply: bool = False) -> int:
    """Inspect or apply the legacy scene evidence migration.

    Keep this command's runtime selection side-effect free during a dry run:
    unlike setup/onboarding commands, a migration preview must not create an
    agent home merely to inspect it.
    """

    agent_home = resolve_agent_titan_home(agent)
    os.environ["TITAN_HOME"] = str(agent_home)
    os.environ["TITAN_BASE_DIR"] = str(agent_home)
    os.environ["TITAN_AGENT_NAME"] = _normalize_agent_name(agent)

    from app.storage.scene_migration import backfill_scene_evidence

    try:
        report = backfill_scene_evidence(apply=apply)
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(json.dumps({"apply": apply, "dry_run": not apply, "error": str(exc)}, indent=2, sort_keys=True))
        return 1

    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


def run_verify(args: argparse.Namespace) -> int:
    from app.storage.verify import verify_store
    from app.runtime.context import RuntimeContext

    active_home = TITAN_HOME.resolve()
    active_name = os.getenv("TITAN_AGENT_NAME", "").strip()
    is_agent_home = active_home.parent.name == "agents"
    shared_home = active_home.parent.parent if is_agent_home else active_home

    if args.all:
        homes = [("shared", shared_home, False)]
        agents_dir = shared_home / "agents"
        if agents_dir.is_dir():
            homes.extend((p.name, p, False) for p in sorted(agents_dir.iterdir()) if p.is_dir())
        # An explicit DB path belongs to the current runtime, not every agent.
        if os.getenv("TITAN_MEMORY_DB_PATH") or (_explicit_titan_base_dir and
                                                  Path(_explicit_titan_base_dir).expanduser().resolve() != active_home):
            homes.append((active_name or "current", active_home, True))
    elif args.agent:
        name = _normalize_agent_name(args.agent)
        active_match = (is_agent_home and active_home.name == name) or (
            bool(_explicit_titan_home) and not is_agent_home and active_name == name
            and not (active_home / "agents").is_dir()
        )
        homes = [(name, active_home if active_match else shared_home / "agents" / name, active_match)]
    else:
        has_active_override = bool(
            os.getenv("TITAN_MEMORY_DB_PATH") or is_agent_home
            or (_explicit_titan_base_dir and Path(_explicit_titan_base_dir).expanduser().resolve() != shared_home)
            or (_explicit_titan_home and not (active_home / "agents").is_dir())
        )
        homes = ([(active_name or DEFAULT_AGENT_NAME, active_home, True)] if has_active_override
                 else [(DEFAULT_AGENT_NAME, shared_home / "agents" / DEFAULT_AGENT_NAME, False)])

    results = []
    seen_paths = set()
    for name, home, use_active_overrides in homes:
        base_dir = _explicit_titan_base_dir if use_active_overrides and _explicit_titan_base_dir else str(home)
        env = {**os.environ, "TITAN_HOME": str(home), "TITAN_BASE_DIR": base_dir, "TITAN_AGENT_NAME": name}
        if not use_active_overrides:
            env.pop("TITAN_MEMORY_DB_PATH", None)
        context = RuntimeContext.from_environment(environ=env)
        json_path = context.base_dir / "out" / "memories" / "memories.json"
        paths = [path for path in (context.memory_db_path, json_path) if path.is_file()]
        if not paths:
            paths = [json_path if context.memory_backend == "json" else context.memory_db_path]
        for path in paths:
            if args.all and not path.is_file():
                continue
            if path.resolve() in seen_paths:
                continue
            seen_paths.add(path.resolve())
            results.append({"agent": name, **verify_store(path)})
    if not results:
        if args.json_output:
            print(json.dumps({"stores": [], "error": "no memory stores found"}))
        else:
            print("[titan] No memory stores found.")
        return 1
    if args.json_output:
        print(json.dumps({"stores": results}, indent=2))
    else:
        for result in results:
            print(f"{result['agent']}: {result['checked']} checked, {result['legacy_unprovable']} legacy unprovable, {len(result['failures'])} failures")
            if result.get("error"):
                print(f"  {result['error']}")
            for failure in result["failures"]:
                print(f"  {failure['id']}: {failure['reason']}")
    return int(any(result.get("error") or result["failures"] for result in results))


def run_scan(agent: Optional[str], all_agents: bool) -> int:
    """Read existing stores without printing matched values or modifying them."""
    from collections import Counter
    from app.security.scan import scan_database, scan_text_file

    # Only the explicitly configured runtime overrides a named agent. The CLI
    # itself sets TITAN_BASE_DIR during import, so do not treat that as user input.
    from app.runtime.context import get_runtime_context
    use_active = bool(_explicit_titan_home or _explicit_titan_base_dir or os.getenv("TITAN_SPOOL_DIR") or os.getenv("TITAN_MEMORY_DB_PATH"))
    active = get_runtime_context() if use_active and (not agent or _explicit_titan_home) else None
    roots = [resolve_agent_titan_home(agent or DEFAULT_AGENT_NAME)]
    if all_agents:
        shared = active.shared_home if active else TITAN_HOME
        agents = shared / "agents"
        roots = [shared] + (sorted(p for p in agents.iterdir() if p.is_dir() and not p.is_symlink()) if agents.is_dir() else [])
    if active and not all_agents:
        roots = [active.base_dir]
    elif active and active.base_dir not in roots:
        roots.append(active.base_dir)
    totals: Dict[str, Counter] = {}
    scanned = 0
    failed = 0
    seen_paths: set[Path] = set()
    for root in roots:
        memory_dir = root / "out" / "memories"
        database = active.memory_db_path if active and root == active.base_dir else memory_dir / "memory_store.db"
        if database.is_file() and not database.is_symlink():
            try:
                locations = scan_database(database)
                scanned += 1
                for location, counts in locations.items():
                    totals.setdefault(location, Counter()).update(counts)
            except (OSError, sqlite3.Error):
                failed += 1
        paths = [(memory_dir / "memories.json", "memories"), (memory_dir / "scenes.json", "scenes")]
        directories = [root / "traces", root / "out" / "traces"]
        if active and (root == active.base_dir or all_agents):
            directories.append(active.trace_dir)
        for directory in directories:
            try:
                if directory.is_dir() and not directory.is_symlink():
                    paths.extend((path, "traces") for path in directory.iterdir() if path.suffix in {".json", ".jsonl"})
            except OSError:
                failed += 1
        for path, location in paths:
            if not path.is_file() or path.is_symlink() or path.resolve() in seen_paths:
                continue
            seen_paths.add(path.resolve())
            try:
                totals.setdefault(location, Counter()).update(scan_text_file(path))
                scanned += 1
            except (OSError, UnicodeError):
                failed += 1
    print(f"Files scanned: {scanned}; errors: {failed}")
    for location in sorted(totals):
        for kind, count in sorted(totals[location].items()):
            print(f"{location} {kind}: {count}")
    return 1 if failed else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="titan", description="Titan CLI")
    subparsers = parser.add_subparsers(dest="command", required=True)

    verify_parser = subparsers.add_parser("verify", help="Check memory provenance in stored scenes")
    verify_group = verify_parser.add_mutually_exclusive_group()
    verify_group.add_argument("--agent", help="Agent to inspect (default: opencode).")
    verify_group.add_argument("--all", action="store_true", help="Inspect all agent stores.")
    verify_parser.add_argument("--json", action="store_true", dest="json_output", help="Print machine-readable results.")

    scan_parser = subparsers.add_parser("scan", help="Count possible credentials in existing stores")
    scan_scope = scan_parser.add_mutually_exclusive_group()
    scan_scope.add_argument("--agent", help="Agent store to scan (default: opencode)")
    scan_scope.add_argument("--all", action="store_true", help="Scan all existing agent stores")

    setup_parser = subparsers.add_parser("setup", help="Set up Titan end-to-end for an agent")
    setup_parser.add_argument("agent", nargs="?", default=DEFAULT_AGENT_NAME, help="Agent to set up (default: opencode).")
    setup_scope_group = setup_parser.add_mutually_exclusive_group()
    setup_scope_group.add_argument("--global", dest="scope", action="store_const", const="global", default="global")
    setup_scope_group.add_argument("--project", dest="scope", action="store_const", const="project")
    setup_parser.add_argument("--non-interactive", action="store_true", help="Do not prompt; fail if required keys are missing.")
    setup_ui_group = setup_parser.add_mutually_exclusive_group()
    setup_ui_group.add_argument("--terminal", action="store_true", help="Use the terminal setup prompts.")
    setup_ui_group.add_argument("--no-browser", action="store_true", help="Print the onboarding URL instead of opening a browser.")
    setup_parser.add_argument("--yes", action="store_true", help="Approve safe OpenCode config edits without prompting.")
    setup_parser.add_argument("--opencode-config", type=Path, help="OpenCode config path to patch. Defaults to ~/.config/opencode/opencode.json.")
    setup_parser.add_argument("--codex-config", type=Path, help="Codex config path to patch when running `titan setup codex`.")
    setup_parser.add_argument("--dry-run", action="store_true", help="For Codex or Claude Code, print planned changes without writing files.")
    setup_parser.add_argument("--verify", action="store_true", help="For Codex or Claude Code, verify the current setup without applying changes.")
    setup_parser.add_argument("--skip-plugin-install", action="store_true", help="For Codex or Claude Code, configure Titan without running plugin install commands.")
    setup_parser.add_argument("--key", action="append", default=[], dest="cli_keys", metavar="NAME=VALUE", help="Set an API key. Repeatable. Example: --key GEMINI_API_KEY=xxx")

    init_parser = subparsers.add_parser("init", help="Initialize Titan onboarding")
    scope_group = init_parser.add_mutually_exclusive_group()
    scope_group.add_argument("--global", dest="scope", action="store_const", const="global", default="global")
    scope_group.add_argument("--project", dest="scope", action="store_const", const="project")
    init_parser.add_argument("--non-interactive", action="store_true", help="Require existing environment values and skip prompts.")
    init_parser.add_argument("--skip-test", action="store_true", help="Deprecated: init no longer runs smoke tests.")
    init_parser.add_argument("--agent", default=DEFAULT_AGENT_NAME, help="Agent name for the first runtime home (default: opencode).")

    doctor_parser = subparsers.add_parser("doctor", help="Verify Titan setup and recent OpenCode capture")
    doctor_parser.add_argument("agent_positional", nargs="?", help="Agent name to check (default: opencode).")
    doctor_parser.add_argument("--agent", default=DEFAULT_AGENT_NAME, help="Agent name whose Titan setup should be checked.")

    graph_parser = subparsers.add_parser("graph", help="Serve Titan memory graph for an agent")
    graph_parser.add_argument("--agent", default=DEFAULT_AGENT_NAME, help="Agent name whose graph should be shown.")
    graph_parser.add_argument("--session-id", help="Optional session id to view a session-specific graph.")
    graph_parser.add_argument("--open", action="store_true", dest="open_browser", help="Open the graph URL in your browser.")
    graph_parser.add_argument("--host", default="127.0.0.1", help="Host for the graph web server.")
    graph_parser.add_argument("--port", type=int, default=DEFAULT_GRAPH_PORT, help="Port for the graph web server.")

    pattern_graph_parser = subparsers.add_parser("pattern-graph", help="Serve Titan learned pattern graph for an agent")
    pattern_graph_parser.add_argument("--agent", default=DEFAULT_AGENT_NAME, help="Agent name whose pattern graph should be shown.")
    pattern_graph_parser.add_argument("--open", action="store_true", dest="open_browser", help="Open the pattern graph URL in your browser.")
    pattern_graph_parser.add_argument("--host", default="127.0.0.1", help="Host for the graph web server.")
    pattern_graph_parser.add_argument("--port", type=int, default=DEFAULT_GRAPH_PORT, help="Port for the graph web server.")
    pattern_graph_parser.add_argument("--limit", type=int, default=500, help="Maximum patterns to render.")

    share_parser = subparsers.add_parser("share", help="Export shareable Titan bundles")
    share_parser.add_argument("--patterns", action="store_true", help="Export pattern cards as a titan.pattern_bundle.v1 file.")
    share_parser.add_argument("--output", "-o", help="Output JSON path. Prints to stdout when omitted.")
    share_parser.add_argument("--agent", default=DEFAULT_AGENT_NAME, help="Agent name whose Titan pattern store should be used.")
    share_parser.add_argument("--status", action="append", choices=["candidate", "accepted", "rejected", "superseded"], help="Pattern status to include. Repeatable. Defaults to accepted.")
    share_parser.add_argument("--scope", action="append", choices=["user", "repo", "team", "agent", "global"], help="Pattern scope to include. Repeatable.")
    share_parser.add_argument("--include-candidates", action="store_true", help="Also include candidate patterns.")
    share_parser.add_argument("--no-memory-summaries", action="store_true", help="Omit redacted evidence memory summaries.")
    share_parser.add_argument("--no-progress", action="store_true", help="Omit pattern processing progress records.")
    share_parser.add_argument("--limit", type=int, default=500, help="Maximum patterns to export.")

    import_parser = subparsers.add_parser("import", help="Import Titan bundles")
    import_parser.add_argument("--patterns", help="Path to a titan.pattern_bundle.v1 JSON file.")
    import_parser.add_argument("--agent", default=DEFAULT_AGENT_NAME, help="Agent name whose Titan pattern store should be used.")
    import_parser.add_argument("--overwrite", action="store_true", help="Replace existing patterns with matching ids.")
    import_parser.add_argument("--no-progress", action="store_true", help="Do not import pattern processing progress records.")

    scenes_parser = subparsers.add_parser("scenes", help="Inspect and migrate Titan scenes")
    scenes_subparsers = scenes_parser.add_subparsers(dest="scenes_command", required=True)
    backfill_evidence_parser = scenes_subparsers.add_parser(
        "backfill-evidence",
        help="Recover surviving ledger evidence for legacy scenes (dry-run by default)",
    )
    backfill_evidence_parser.add_argument("--apply", action="store_true", help="Persist recovered evidence and missing IDs.")
    backfill_evidence_parser.add_argument("--agent", default=DEFAULT_AGENT_NAME, help="Agent scene store to inspect.")

    key_parser = subparsers.add_parser("key", help="Manage Titan API keys")
    key_subparsers = key_parser.add_subparsers(dest="key_command", required=True)
    key_set_parser = key_subparsers.add_parser("set", help="Set an API key in Titan home .env")
    key_set_parser.add_argument("key_name", help="Environment key name, e.g. GEMINI_API_KEY")
    key_set_parser.add_argument("--value", help="Key value. If omitted, prompts securely.")
    key_set_parser.add_argument("--agent", help="Write the key to a specific agent runtime instead of the shared Titan home.")

    mcp_parser = subparsers.add_parser("mcp", help="Run Titan MCP server over stdio")
    mcp_parser.add_argument("--agent", default=DEFAULT_AGENT_NAME, help="Agent name whose Titan memory home should be used.")

    codex_parser = subparsers.add_parser("codex", help="Codex-specific Titan setup and verification helpers")
    codex_subparsers = codex_parser.add_subparsers(dest="codex_command", required=True)
    codex_doctor_parser = codex_subparsers.add_parser("doctor", help="Check Codex plugin, config, hooks, traces, and MCP tools")
    codex_doctor_parser.add_argument("--config", type=Path, help="Codex config path. Defaults to ~/.codex/config.toml.")
    codex_verify_parser = codex_subparsers.add_parser("verify", help="Strict Codex setup verification")
    codex_verify_parser.add_argument("--config", type=Path, help="Codex config path. Defaults to ~/.codex/config.toml.")
    codex_list_tools_parser = codex_subparsers.add_parser("list-tools", help="List local Titan MCP tools exposed to Codex")
    codex_list_tools_parser.add_argument("--json", action="store_true", dest="json_output", help="Print machine-readable JSON.")
    codex_recover_pending_parser = codex_subparsers.add_parser(
        "recover-pending",
        help="Preview or apply recovery of pending Codex session events",
    )
    codex_recover_pending_parser.add_argument("--apply", action="store_true", help="Apply recovery. Without this flag, only preview.")
    codex_recover_pending_parser.add_argument(
        "--session-id",
        action="append",
        dest="session_ids",
        help="Limit recovery to a session id. Repeatable.",
    )
    codex_reinstall_parser = codex_subparsers.add_parser("reinstall-plugin", help="Reinstall the local Titan Codex plugin")
    codex_reinstall_parser.add_argument("--dry-run", action="store_true", help="Print codex plugin commands without running them.")

    claude_parser = subparsers.add_parser("claude", help="Claude Code-specific Titan setup and verification helpers")
    claude_subparsers = claude_parser.add_subparsers(dest="claude_command", required=True)
    claude_subparsers.add_parser("doctor", help="Check Claude plugin, runtime, capture, credentials, and MCP tools")
    claude_subparsers.add_parser("verify", help="Strict Claude Code setup verification")
    claude_list_tools_parser = claude_subparsers.add_parser("list-tools", help="List Titan MCP tools exposed to Claude Code")
    claude_list_tools_parser.add_argument("--json", action="store_true", dest="json_output", help="Print machine-readable JSON.")
    claude_reinstall_parser = claude_subparsers.add_parser("reinstall-plugin", help="Reinstall the local Titan Claude Code plugin")
    claude_reinstall_parser.add_argument("--dry-run", action="store_true", help="Print Claude plugin commands without running them.")
    claude_purge_parser = claude_subparsers.add_parser("purge", help="Remove Claude-owned Titan traces or namespace data")
    claude_purge_parser.add_argument("--apply", action="store_true", help="Apply the purge. Without this flag, only print the target.")
    claude_purge_parser.add_argument("--yes", action="store_true", help="Confirm the destructive purge.")
    claude_purge_parser.add_argument("--traces-only", action="store_true", help="Remove only Claude raw trace files.")

    patterns_parser = subparsers.add_parser("patterns", help="Inspect and manage Titan learned patterns")
    patterns_parser.add_argument("--agent", default=DEFAULT_AGENT_NAME, help="Agent name whose Titan pattern store should be used.")
    patterns_subparsers = patterns_parser.add_subparsers(dest="patterns_command", required=True)
    patterns_status_parser = patterns_subparsers.add_parser("status", help="Show pattern mining and review status")
    patterns_status_parser.add_argument("--agent", default=argparse.SUPPRESS, help="Agent name whose Titan pattern store should be used.")
    patterns_list_parser = patterns_subparsers.add_parser("list", help="List candidate or accepted patterns")
    patterns_list_parser.add_argument("--agent", default=argparse.SUPPRESS, help="Agent name whose Titan pattern store should be used.")
    patterns_list_parser.add_argument("--status", choices=["candidate", "accepted", "rejected", "superseded"], help="Filter by pattern status.")
    patterns_list_parser.add_argument("--scope", choices=["user", "repo", "team", "agent", "global"], help="Filter by pattern scope.")
    patterns_list_parser.add_argument("--limit", type=int, default=50, help="Maximum patterns to show.")
    patterns_show_parser = patterns_subparsers.add_parser("show", help="Show one pattern and its evidence")
    patterns_show_parser.add_argument("pattern_id", help="Pattern id to inspect.")
    patterns_show_parser.add_argument("--agent", default=argparse.SUPPRESS, help="Agent name whose Titan pattern store should be used.")
    patterns_evidence_parser = patterns_subparsers.add_parser("evidence", help="Build a read-only evidence packet for agent-led pattern mining")
    patterns_evidence_parser.add_argument("--agent", default=argparse.SUPPRESS, help="Agent name whose Titan pattern store should be used.")
    patterns_evidence_parser.add_argument("--new", action="store_true", help="Process new/unprocessed memories for the current miner version. Default behavior.")
    patterns_evidence_parser.add_argument("--batch-size", type=int, help="Maximum unprocessed memories to include.")
    patterns_evidence_parser.add_argument("--context-limit", type=int, help="Maximum related old memories to include.")
    patterns_evidence_parser.add_argument("--session-id", help="Optional session id to scope the packet.")
    patterns_evidence_parser.add_argument("--mode", choices=["adaptive", "chronological"], help="Evidence packet selection mode. Defaults to patterns.packet_mode in config.")
    patterns_evidence_parser.add_argument("--packet-type", choices=["high_signal", "semantic_cluster", "entity", "bridge", "contradiction", "scene_episode", "chronological_fallback"], help="Ask the adaptive planner for a specific packet type.")
    patterns_accept_parser = patterns_subparsers.add_parser("accept", help="Accept a candidate pattern for retrieval")
    patterns_accept_parser.add_argument("pattern_id", help="Pattern id to accept.")
    patterns_accept_parser.add_argument("--agent", default=argparse.SUPPRESS, help="Agent name whose Titan pattern store should be used.")
    patterns_reject_parser = patterns_subparsers.add_parser("reject", help="Reject a noisy or wrong pattern")
    patterns_reject_parser.add_argument("pattern_id", help="Pattern id to reject.")
    patterns_reject_parser.add_argument("--agent", default=argparse.SUPPRESS, help="Agent name whose Titan pattern store should be used.")
    patterns_mark_parser = patterns_subparsers.add_parser("mark-processed", help="Low-level support command: mark inspected memories processed")
    patterns_mark_parser.add_argument("--agent", default=argparse.SUPPRESS, help="Agent name whose Titan pattern store should be used.")
    patterns_mark_parser.add_argument("--memory-id", action="append", required=True, help="Memory id to mark processed. Repeatable.")
    patterns_mark_parser.add_argument("--pattern-id", action="append", help="Pattern id produced from this inspection. Repeatable.")
    patterns_mark_parser.add_argument("--status", default="processed", choices=["processed", "failed"], help="Processing status to record.")
    patterns_mark_parser.add_argument("--mode", default="incremental", help="Processing mode label.")
    patterns_mark_parser.add_argument("--error", help="Optional error message when status=failed.")

    config_parser = subparsers.add_parser("config", help="View and change Titan model configuration")
    config_subparsers = config_parser.add_subparsers(dest="config_command", required=True)
    config_subparsers.add_parser("show", help="Show current model configuration")
    config_subparsers.add_parser("set-model", help="Interactively change extraction and embedding models")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "verify":
        return run_verify(args)
    if args.command == "scan":
        return run_scan(args.agent, args.all)
    if args.command == "setup":
        normalized_setup_agent = _normalize_agent_name(args.agent)
        terminal_options = (args.terminal or args.non_interactive or args.dry_run or args.verify
                            or args.skip_plugin_install or args.yes or bool(args.cli_keys))
        if args.no_browser and terminal_options:
            parser.error("--no-browser cannot be combined with terminal-only setup options")
        if not terminal_options and normalized_setup_agent in {DEFAULT_AGENT_NAME, CODEX_AGENT_NAME, CLAUDE_AGENT_NAME, "pi"}:
            from tools.cli.onboarding import run_onboarding

            config_path = args.codex_config if normalized_setup_agent == CODEX_AGENT_NAME else args.opencode_config
            return run_onboarding(normalized_setup_agent, scope=args.scope, config_path=config_path, open_browser=not args.no_browser)
        if args.no_browser:
            parser.error("--no-browser is available for opencode, codex, claude-code, and pi")
        if normalized_setup_agent == CODEX_AGENT_NAME:
            codex_setup_kwargs = {
                "dry_run": args.dry_run,
                "verify": args.verify,
                "config_path": args.codex_config,
                "skip_plugin_install": args.skip_plugin_install,
            }
            if args.non_interactive:
                codex_setup_kwargs["non_interactive"] = True
            return run_setup_codex(**codex_setup_kwargs)
        if normalized_setup_agent == CLAUDE_AGENT_NAME:
            return run_setup_claude(
                dry_run=args.dry_run,
                verify=args.verify,
                skip_plugin_install=args.skip_plugin_install,
                non_interactive=args.non_interactive,
            )
        return run_setup(
            agent=args.agent,
            scope=args.scope,
            non_interactive=args.non_interactive,
            yes=args.yes,
            config_path=args.opencode_config,
            cli_keys=list(args.cli_keys) if hasattr(args, "cli_keys") else None,
        )
    if args.command == "init":
        return run_init(
            agent=args.agent,
            scope=args.scope,
            non_interactive=args.non_interactive,
            skip_test=args.skip_test,
        )
    if args.command == "mcp":
        configure_runtime_for_agent(args.agent)
        from entrypoints.mcp_server import run as run_mcp

        run_mcp()
        return 0
    if args.command == "codex":
        if args.codex_command == "doctor":
            return run_codex_doctor(config_path=args.config)
        if args.codex_command == "verify":
            return run_codex_verify(config_path=args.config)
        if args.codex_command == "list-tools":
            return run_codex_list_tools(json_output=args.json_output)
        if args.codex_command == "recover-pending":
            return run_codex_recover_pending(apply=args.apply, session_ids=args.session_ids)
        if args.codex_command == "reinstall-plugin":
            return run_codex_reinstall_plugin(dry_run=args.dry_run)
        parser.error(f"Unsupported codex command: {args.codex_command}")
        return 2
    if args.command == "claude":
        if args.claude_command == "doctor":
            return run_claude_doctor()
        if args.claude_command == "verify":
            return run_claude_verify()
        if args.claude_command == "list-tools":
            return run_claude_list_tools(json_output=args.json_output)
        if args.claude_command == "reinstall-plugin":
            return run_claude_reinstall_plugin(dry_run=args.dry_run)
        if args.claude_command == "purge":
            return run_claude_purge(apply=args.apply, yes=args.yes, traces_only=args.traces_only)
        parser.error(f"Unsupported Claude command: {args.claude_command}")
        return 2
    if args.command == "doctor":
        agent_arg = args.agent_positional if args.agent_positional is not None else args.agent
        return run_doctor(agent=agent_arg)
    if args.command == "graph":
        return run_graph(
            agent=args.agent,
            session_id=args.session_id,
            open_browser=args.open_browser,
            host=args.host,
            port=args.port,
        )
    if args.command == "pattern-graph":
        return run_pattern_graph(
            agent=args.agent,
            open_browser=args.open_browser,
            host=args.host,
            port=args.port,
            limit=args.limit,
        )
    if args.command == "patterns":
        return run_patterns_command(args)
    if args.command == "share":
        return run_share(args)
    if args.command == "import":
        return run_import_bundle(args)
    if args.command == "scenes":
        if args.scenes_command == "backfill-evidence":
            return run_scene_backfill_evidence(agent=args.agent, apply=args.apply)
        parser.error(f"Unsupported scenes command: {args.scenes_command}")
        return 2
    if args.command == "key":
        if args.key_command == "set":
            return run_set_key(key_name=args.key_name, value=args.value, agent=args.agent)
        parser.error(f"Unsupported key command: {args.key_command}")
        return 2
    if args.command == "config":
        if args.config_command == "show":
            return run_config_show()
        if args.config_command == "set-model":
            return run_config_set_model()
        parser.error(f"Unsupported config command: {args.config_command}")
        return 2
    parser.error(f"Unsupported command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
