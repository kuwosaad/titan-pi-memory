"""Resolve the Grok plugin's storage independently of its parent shell."""
from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Mapping


DEFAULT_AGENT = "grok"


def agent_home(agent: str = DEFAULT_AGENT, env: Mapping[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    if not agent or agent.startswith(".") or not all(c.isalnum() or c in "_-" for c in agent):
        raise ValueError("Expected an agent name containing letters, digits, hyphens, or underscores")
    override = env.get("GROK_TITAN_HOME")
    return Path(override).expanduser() if override else Path.home() / ".titan" / "agents" / agent


def runtime_env(agent: str = DEFAULT_AGENT, env: Mapping[str, str] | None = None) -> dict[str, str]:
    result = dict(os.environ if env is None else env)
    home = agent_home(agent, result)
    if result.get("TITAN_AGENT_NAME") not in (None, agent):
        for key in ("TITAN_SETTINGS_PATH", "TITAN_MEMORY_DB_PATH",
                    "TITAN_EXTRACTION_CONFIG_PATH", "TITAN_EMBEDDING_CONFIG_PATH"):
            result.pop(key, None)
    result.update(
        TITAN_AGENT_NAME=agent,
        TITAN_HOME=str(home),
        TITAN_BASE_DIR=str(home),
        TITAN_SPOOL_DIR=str(home / "traces"),
    )
    return result


def private_directory(path: Path) -> None:
    missing = []
    current = path
    while not current.exists():
        if current.is_symlink():
            raise OSError(f"Refusing symbolic link: {current}")
        missing.append(current)
        current = current.parent
    if current.is_symlink():
        raise OSError(f"Refusing symbolic link: {current}")
    for directory in reversed(missing):
        directory.mkdir(mode=0o700, exist_ok=True)
    if os.name != "posix":
        return
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_DIRECTORY", 0))
    try:
        if os.fstat(fd).st_uid != os.geteuid():
            raise OSError(f"Directory has another owner: {path}")
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)


def private_append(path: Path):
    fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if os.name == "posix":
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
                raise OSError(f"Refusing unsafe file: {path}")
            os.fchmod(fd, 0o600)
        return os.fdopen(fd, "a", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise
