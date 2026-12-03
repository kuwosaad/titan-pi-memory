import os
import sqlite3
import stat
from pathlib import Path
from unittest.mock import patch

import pytest

from app.storage.permissions import private_tree
from app.storage.sqlite import connect_sqlite
from integrations.codex_titan_plugin.scripts.titan_codex_hook import append_trace_events
from tools.cli import titan

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_tree_repairs_without_following_symlinks_or_hardlinks(tmp_path):
    root = tmp_path / "titan"
    root.mkdir(mode=0o755)
    private = root / "nested"
    private.mkdir(mode=0o755)
    data = private / "memory"
    data.write_text("sensitive")
    data.chmod(0o644)
    outside = tmp_path / "outside"
    outside.write_text("outside")
    outside.chmod(0o644)
    (root / "link").symlink_to(outside)
    os.link(outside, root / "hardlink")

    issues = private_tree(root, repair=True)
    assert mode(root) == mode(private) == 0o700
    assert mode(data) == 0o600
    assert mode(outside) == 0o644
    assert any("symbolic link" in issue for issue in issues)
    assert any("hard-linked" in issue for issue in issues)


def test_sqlite_database_and_wal_are_private_with_permissive_umask(tmp_path):
    db = tmp_path / "store.db"
    old_umask = os.umask(0)
    try:
        conn = connect_sqlite(db)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE sample (value TEXT)")
            conn.execute("INSERT INTO sample VALUES ('private')")
            conn.commit()
            assert mode(db) == 0o600
            assert mode(Path(str(db) + "-wal")) == 0o600
            assert mode(Path(str(db) + "-shm")) == 0o600
        finally:
            conn.close()
    finally:
        os.umask(old_umask)


def test_sqlite_refuses_link_targets(tmp_path):
    outside = tmp_path / "outside"
    outside.write_text("untouched")
    outside.chmod(0o644)
    db = tmp_path / "store.db"
    db.symlink_to(outside)
    with pytest.raises(OSError):
        connect_sqlite(db)
    assert outside.read_text() == "untouched"
    assert mode(outside) == 0o644
    db.unlink()
    os.link(outside, db)
    with pytest.raises(OSError):
        connect_sqlite(db)
    assert mode(outside) == 0o644


def test_sqlite_read_only_database_warns_and_still_opens(tmp_path, caplog):
    db = tmp_path / "store.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE sample (value TEXT)")
    db.chmod(0o444)
    try:
        with caplog.at_level("WARNING", logger="app.storage.sqlite"):
            conn = connect_sqlite(db)
        try:
            assert conn.execute("SELECT count(*) FROM sample").fetchone()[0] == 0
        finally:
            conn.close()
        assert "not writable" in caplog.text
        assert mode(db) == 0o400
    finally:
        db.chmod(0o600)


def test_codex_spool_is_private_and_refuses_link(tmp_path):
    traces = tmp_path / "traces"
    old_umask = os.umask(0)
    try:
        target = append_trace_events(traces, "session", [{"text": "private"}])
    finally:
        os.umask(old_umask)
    assert mode(traces) == 0o700
    assert mode(target) == 0o600
    outside = tmp_path / "outside"
    outside.write_text("untouched")
    (traces / "another.jsonl").symlink_to(outside)
    with pytest.raises(OSError):
        append_trace_events(traces, "another", [{"text": "private"}])
    assert outside.read_text() == "untouched"


def test_doctor_reports_unsafe_permissions_without_repairing(tmp_path, capsys):
    agent_home = tmp_path / "agents" / "opencode"
    agent_home.mkdir(parents=True, mode=0o700)
    data = agent_home / ".env"
    data.write_text("PRIVATE=1")
    data.chmod(0o644)
    with patch.object(titan, "TITAN_HOME", tmp_path), patch.object(titan, "_explicit_titan_home", None):
        assert titan.run_doctor(agent="opencode") == 1
    assert "permissions need attention" in capsys.readouterr().out
    assert mode(data) == 0o644


def test_doctor_checks_shared_and_custom_locations(tmp_path, capsys):
    home = tmp_path / "titan"
    home.mkdir(mode=0o700)
    shared = home / ".env"
    shared.write_text("PRIVATE=1")
    shared.chmod(0o644)
    spool = tmp_path / "custom-spool"
    spool.mkdir(mode=0o755)
    with patch.object(titan, "TITAN_HOME", home), patch.object(titan, "_explicit_titan_home", None), patch.dict(os.environ, {"TITAN_SPOOL_DIR": str(spool)}):
        assert titan.run_doctor(agent="opencode") == 1
    output = capsys.readouterr().out
    assert str(shared) in output
    assert str(spool) in output
    assert mode(shared) == 0o644
    assert mode(spool) == 0o755


def test_claude_capture_rejects_linked_trace(tmp_path):
    from integrations.claude_titan_plugin.scripts import titan_claude_hook as hook

    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    outside = tmp_path / "outside"
    outside.write_text("untouched")
    outside.chmod(0o644)
    (spool / "session.jsonl").symlink_to(outside)
    with pytest.raises(OSError):
        hook.append_trace_events([{"session_id": "session"}], spool)
    assert outside.read_text() == "untouched"
    assert mode(outside) == 0o644


def test_claude_suppression_does_not_truncate_hardlink(tmp_path):
    from integrations.claude_titan_plugin.scripts import titan_claude_hook as hook

    spool = tmp_path / "spool"
    control = spool / ".claude-capture-control"
    control.mkdir(parents=True, mode=0o700)
    outside = tmp_path / "outside"
    outside.write_text("untouched")
    os.link(outside, control / "session.skip")
    with pytest.raises(OSError):
        hook._set_suppressed(spool, "session")
    assert outside.read_text() == "untouched"


def test_plugin_runtime_repair_preserves_interpreter_link_and_executable(tmp_path):
    from tools.plugin_runtime.launcher import _secure_cache

    cache = tmp_path / "cache"
    runtime = cache / "runtime" / "bin"
    runtime.mkdir(parents=True, mode=0o755)
    executable = runtime / "tool"
    executable.write_text("run")
    executable.chmod(0o755)
    outside = tmp_path / "system-python"
    outside.write_text("python")
    outside.chmod(0o755)
    (runtime / "python").symlink_to(outside)
    _secure_cache(cache)
    assert mode(cache) == mode(runtime) == 0o700
    assert mode(executable) == 0o700
    assert mode(outside) == 0o755
    assert (runtime / "python").is_symlink()


def test_doctor_checks_owner_and_does_not_chmod_another_owner(tmp_path):
    root = tmp_path / "data"
    root.mkdir(mode=0o755)
    actual = os.geteuid()
    with patch("app.storage.permissions.os.geteuid", return_value=actual + 1):
        issues = private_tree(root, repair=True)
    assert any("owned by uid" in issue for issue in issues)
    assert mode(root) == 0o755


def test_doctor_skips_expected_venv_interpreter_links(tmp_path, capsys):
    home = tmp_path / "titan"
    runtime_bin = home / "runtime" / "versions" / "v1" / ".venv" / "bin"
    runtime_bin.mkdir(parents=True, mode=0o700)
    for directory in [home, home / "runtime", home / "runtime" / "versions", runtime_bin.parent.parent, runtime_bin.parent, runtime_bin]:
        directory.chmod(0o700)
    system_python = tmp_path / "python"
    system_python.write_text("external")
    system_python.chmod(0o755)
    (runtime_bin / "python").symlink_to(system_python)
    with patch.dict(os.environ, {"HOME": str(tmp_path)}, clear=True), \
         patch.object(titan, "TITAN_HOME", home), patch.object(titan, "_explicit_titan_home", None):
        assert not titan._report_permission_issues("opencode")
    assert "symbolic link" not in capsys.readouterr().out
    assert mode(system_python) == 0o755


def test_doctor_checks_database_configured_in_settings(tmp_path, capsys):
    home = tmp_path / "titan"
    config = home / "config"
    config.mkdir(parents=True, mode=0o700)
    home.chmod(0o700)
    db = tmp_path / "external.db"
    db.write_text("private")
    db.chmod(0o644)
    settings = config / "settings.yaml"
    settings.write_text(f"memory_store_sqlite_path: {db}\n")
    settings.chmod(0o600)
    with patch.object(titan, "TITAN_HOME", home), patch.object(titan, "_explicit_titan_home", True):
        assert titan._report_permission_issues("opencode")
    assert str(db) in capsys.readouterr().out


def test_doctor_warns_when_posix_permissions_are_unavailable(tmp_path, capsys):
    issue = "C:/Titan: POSIX permission checks are unavailable on this platform"
    with patch.object(titan, "TITAN_HOME", tmp_path), patch.object(titan, "private_tree", return_value=[issue]):
        assert not titan._report_permission_issues("opencode")
    assert "Windows ACLs have not been verified" in capsys.readouterr().out


def test_grok_hook_creates_private_spool_and_refuses_link(tmp_path):
    import json
    import subprocess
    import sys

    hook = Path(__file__).resolve().parents[1] / "integrations/grok_titan_plugin/scripts/titan_grok_hook.py"
    home = tmp_path / "grok"
    env = {**os.environ, "HOME": str(tmp_path), "GROK_TITAN_HOME": str(home)}
    event = json.dumps({"hookEventName": "SessionStart", "sessionId": "session"})
    result = subprocess.run([sys.executable, str(hook)], input=event, text=True, capture_output=True, env=env, check=True)
    assert result.returncode == 0
    trace = home / "traces" / "session.jsonl"
    assert mode(trace.parent) == 0o700
    assert mode(trace) == 0o600
    outside = tmp_path / "outside"
    outside.write_text("untouched")
    trace.unlink()
    trace.symlink_to(outside)
    subprocess.run([sys.executable, str(hook)], input=event, text=True, capture_output=True, env=env, check=True)
    assert outside.read_text() == "untouched"


def test_general_doctor_continues_when_acl_check_is_unavailable(tmp_path, capsys):
    home = tmp_path / "titan"
    config_home = tmp_path / "user"
    plugin = config_home / ".config/opencode/plugins/titan_v2_spool_plugin.ts"
    plugin.parent.mkdir(parents=True)
    plugin.write_text("fixture")
    issue = "Titan: POSIX permission checks are unavailable on this platform"
    with patch.object(titan, "TITAN_HOME", home), patch.object(titan, "_explicit_titan_home", True), \
         patch.object(titan.Path, "home", return_value=config_home), \
         patch.object(titan, "_doctor_permission_issues", return_value=[issue]), \
         patch.object(titan, "get_required_provider_envs", return_value={"required_envs": [], "extraction_backend": "local"}), \
         patch.object(titan, "run_connected_loop_test", return_value={"ok": False, "issues": ["no plugin events found"], "detail": "", "retrieval_count": 0}):
        assert titan.run_doctor(agent="opencode") == 0
    assert "Windows ACLs have not been verified" in capsys.readouterr().out


def test_repair_resolves_symlinked_parent_but_never_follows_a_linked_root(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o755)
    data = outside / "data"
    data.mkdir(mode=0o755)
    secret = data / "secret"
    secret.write_text("private")
    secret.chmod(0o644)
    link = tmp_path / "parent-link"
    link.symlink_to(outside, target_is_directory=True)
    # A home under a linked parent (such as a linked home directory) is repaired.
    assert private_tree(link / "data", repair=True) == []
    assert mode(data) == 0o700
    assert mode(secret) == 0o600
    target = tmp_path / "target"
    target.mkdir(mode=0o755)
    (tmp_path / "root-link").symlink_to(target, target_is_directory=True)
    assert any("symbolic link" in issue for issue in private_tree(tmp_path / "root-link", repair=True))
    assert mode(target) == 0o755


def test_setup_tolerates_linked_env_and_home_under_linked_parent(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    dotfiles = tmp_path / "dotfiles.env"
    dotfiles.write_text("PRIVATE=1")
    dotfiles.chmod(0o644)
    linked_parent = tmp_path / "linked"
    linked_parent.symlink_to(real, target_is_directory=True)
    home = linked_parent / ".titan"
    home.mkdir(mode=0o755)
    (home / ".env").symlink_to(dotfiles)
    runtime = home / "runtime" / ".venv" / "bin"
    runtime.mkdir(parents=True)
    (runtime / "python").symlink_to(dotfiles)
    with patch.object(titan, "TITAN_HOME", home), patch.object(titan, "_explicit_titan_home", None):
        assert titan.bootstrap_agent_home("opencode") == home / "agents" / "opencode"
    with patch.object(titan, "TITAN_HOME", home), patch.object(titan, "_explicit_titan_home", str(home)):
        assert titan.bootstrap_agent_home() == home
    assert mode(real / ".titan") == 0o700
    assert mode(dotfiles) == 0o644  # Links are never followed or modified.


def test_data_repair_runs_once_per_root_and_handles_another_root(tmp_path):
    import importlib
    from app.storage import sessions

    first = tmp_path / "first"
    second = tmp_path / "second"
    with patch.dict(os.environ, {"TITAN_BASE_DIR": str(first)}, clear=False):
        importlib.reload(sessions)
        with patch.object(sessions, "repair_private_tree", wraps=sessions.repair_private_tree) as inspect:
            sessions.ensure_dirs()
            sessions.ensure_dirs()
            assert inspect.call_count == 2
            with patch.dict(os.environ, {"TITAN_BASE_DIR": str(second)}, clear=False):
                sessions.ensure_dirs()
            assert inspect.call_count == 4


def test_runtime_repair_marker_avoids_repeated_scans(tmp_path):
    from tools.plugin_runtime import launcher

    cache = tmp_path / "cache"
    (cache / "runtime").mkdir(parents=True)
    with patch.object(launcher.os, "fwalk", wraps=os.fwalk) as walk:
        launcher._secure_cache(cache)
        launcher._secure_cache(cache)
    assert walk.call_count == 1
    launcher._secure_cache(cache, force=True)


def test_packaged_runtime_marker_avoids_scanning_unchanged_cache(tmp_path):
    from app.storage.permissions import secure_cached_tree
    from app.storage import permissions

    cache = tmp_path / "cache"
    cache.mkdir()
    with patch.object(permissions, "private_tree", wraps=permissions.private_tree) as scan:
        assert secure_cached_tree(cache) == []
        assert secure_cached_tree(cache) == []
        assert scan.call_count == 1
        assert secure_cached_tree(cache, force=True) == []
        assert scan.call_count == 2


def test_private_append_opens_in_binary_mode_on_windows(tmp_path, monkeypatch):
    from app.storage import permissions

    real_open = os.open
    seen = []
    monkeypatch.setattr(permissions.os, "O_BINARY", 1 << 30, raising=False)

    def fake_open(path, flags, *args, **kwargs):
        seen.append(flags)
        return real_open(path, flags & ~(1 << 30), *args, **kwargs)

    monkeypatch.setattr(permissions.os, "open", fake_open)
    with permissions.open_private_append(tmp_path / "events.jsonl") as handle:
        handle.write(b"line\n")
    assert seen and seen[0] & (1 << 30)
