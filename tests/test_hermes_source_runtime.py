import json
import subprocess

import pytest

from integrations.hermes_titan_plugin import titan_runtime


@pytest.mark.parametrize(
    ("source", "pinned", "revision", "accepted"),
    [
        ("official", True, "a" * 40, True),
        ("official.git", True, "a" * 40, True),
        ("official", False, "a" * 40, False),
        ("official", True, "main", False),
        ("https://example.org/titan", True, "a" * 40, False),
    ],
)
def test_uses_only_a_pinned_official_hermes_install(tmp_path, source, pinned, revision, accepted):
    plugin_dir = tmp_path / "titan-memory"
    plugin_dir.mkdir()
    record = {"source": source.replace("official", titan_runtime.SOURCE_REPO) + "#" + titan_runtime.PLUGIN_SUBDIR,
              "pinned": pinned, "revision": revision}
    (tmp_path / ".install-metadata.json").write_text(json.dumps({"titan-memory": record}), encoding="utf-8")

    if accepted:
        assert titan_runtime._source_revision(plugin_dir) == revision
    else:
        with pytest.raises(RuntimeError, match="no pinned Titan source receipt"):
            titan_runtime._source_revision(plugin_dir)


def test_checks_out_only_tracked_engine_files_at_the_installed_revision(tmp_path, monkeypatch):
    source = tmp_path / "remote"
    source.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(source), *args], text=True).strip()

    git("init", "--quiet")
    (source / "app").mkdir()
    (source / "app/engine.py").write_text("value = 'reviewed'\n", encoding="utf-8")
    (source / "outside-engine.txt").write_text("skip this\n", encoding="utf-8")
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "reviewed")
    revision = git("rev-parse", "HEAD")
    (source / "app/engine.py").write_text("value = 'newer'\n", encoding="utf-8")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qam", "newer")

    monkeypatch.setattr(titan_runtime, "SOURCE_REPO", source.as_uri())
    monkeypatch.setattr(titan_runtime, "ENGINE_PATHS", ("app",))
    code = tmp_path / "engine"
    titan_runtime._checkout_source(code, revision)

    assert sorted(path.relative_to(code).as_posix() for path in code.rglob("*") if path.is_file()) == ["app/engine.py"]
    assert (code / "app/engine.py").read_text(encoding="utf-8") == "value = 'reviewed'\n"
