"""Start Titan from the exact source revision installed by Hermes."""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import sysconfig
import tempfile
import time
import venv
from contextlib import contextmanager
from pathlib import Path

# A runtime that is no longer published, or that no plugin copy still ships, is
# removed once nothing has launched it for this long. Some hosts (Pi) keep using
# the interpreter path they resolved at startup, which no lock can observe.
RECLAIM_AFTER = 3 * 24 * 3600
# Plugin directories that launched a runtime, one path per line.
OWNERS = "titan-owners"
# On POSIX every server started through main() holds a shared lock on this file.
IN_USE = "titan-in-use.lock"
_held = []
SOURCE_REPO = "https://github.com/kuwosaad/titan-pi-memory"
PLUGIN_SUBDIR = "integrations/hermes_titan_plugin"
LOCK_FILE = "requirements.lock.txt"
ENGINE_PATHS = (
    "LICENSE",
    "app",
    "config/__init__.py",
    "config/.env.example",
    "config/embedding_models.yaml",
    "config/extraction_models.yaml",
    "config/settings.yaml",
    "config/visual_config.yaml",
    "entrypoints/__init__.py",
    "entrypoints/main.py",
    "entrypoints/mcp_server.py",
    "integrations/__init__.py",
    "integrations/codex_titan_plugin/__init__.py",
    "integrations/codex_titan_plugin/pending_recovery.py",
    "tools/__init__.py",
    "tools/cli",
    "tools/opencode/__init__.py",
    "tools/opencode/install_plugin.py",
    LOCK_FILE,
)


def _source_revision(plugin_dir: Path) -> str:
    # The receipt beside the installed plugins is written by Hermes. The copy
    # inside the plugin directory is informational and can be part of the repo.
    try:
        metadata = json.loads((plugin_dir.parent / ".install-metadata.json").read_text(encoding="utf-8"))
        record = metadata["titan-memory"]
        revision = record["revision"]
        if (record["pinned"] is True
                and record["source"] in (f"{SOURCE_REPO}#{PLUGIN_SUBDIR}", f"{SOURCE_REPO}.git#{PLUGIN_SUBDIR}")
                and isinstance(revision, str) and re.fullmatch(r"[0-9a-f]{40}", revision)):
            return revision
    except (OSError, ValueError, KeyError, TypeError):
        pass
    raise RuntimeError("Hermes has no pinned Titan source receipt. Reinstall titan-memory from the catalog "
                       "or install the official repository with --ref <full commit SHA>.")


def _checkout_source(code: Path, revision: str) -> None:
    code.mkdir()
    with tempfile.TemporaryDirectory(prefix="titan-hermes-git-") as directory:
        git = ["git", "-C", directory]
        subprocess.run([*git, "init", "--bare", "--quiet"], stdout=sys.stderr, check=True)
        subprocess.run([*git, "fetch", "--quiet", "--no-tags", "--depth=1", SOURCE_REPO, revision],
                       stdin=subprocess.DEVNULL, stdout=sys.stderr, check=True)
        fetched = subprocess.check_output([*git, "rev-parse", "FETCH_HEAD^{commit}"], text=True).strip()
        if fetched != revision:
            raise RuntimeError("The fetched Titan revision differs from the Hermes install receipt.")
        subprocess.run([*git, f"--work-tree={code}", "checkout", "--quiet", revision, "--", *ENGINE_PATHS],
                       stdout=sys.stderr, check=True)


def _lock(handle, *, shared=False, blocking=True):
    """Lock an open file. Return False if blocking is off and the lock is taken."""
    if os.name == "nt":
        import msvcrt
        if handle.seek(0, 2) == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        while True:
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                return True
            except OSError as exc:
                if exc.errno != 13:
                    raise
                if not blocking:
                    return False
                time.sleep(0.2)
    import fcntl
    try:
        fcntl.flock(handle, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | (0 if blocking else fcntl.LOCK_NB))
    except BlockingIOError:
        return False
    return True


@contextmanager
def installation_lock(path, *, blocking=True):
    # OS locks are released if an installer is killed. A later launch retries.
    with path.open("a+b") as handle:
        yield handle if _lock(handle, blocking=blocking) else None


@contextmanager
def _terminate_as_exit():
    # Hosts stop MCP servers that miss their startup deadline, which is when the
    # first install runs. Turning SIGTERM into SystemExit lets subprocess.run stop
    # pip and the cleanup below delete the partial environment.
    def stop(signum, frame):
        raise SystemExit(128 + signum)
    previous = {}
    for name in ("SIGTERM", "SIGHUP"):
        number = getattr(signal, name, None)
        if number is not None:
            try:
                previous[number] = signal.signal(number, stop)
            except (OSError, ValueError):
                pass
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def _interpreter(runtime):
    return runtime / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def _runs(python):
    # A venv links to its base Python by a path that can include the patch
    # version (Homebrew Cellar), so an upgrade can leave it unable to start.
    try:
        return subprocess.run([str(python), "-I", "-c", "pass"], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _published(cache, key):
    try:
        return (cache / (key + ".ready")).read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None


def _still_shipped(key, owners):
    revision = key.rsplit("-", 1)[-1]
    for line in owners.read_text(encoding="utf-8").splitlines():
        try:
            plugin_dir = Path(line)
            if (plugin_dir / "titan_runtime.py").is_file() and _source_revision(plugin_dir) == revision:
                return True
        except RuntimeError:
            continue
    return False


def _remove_unused(runtime):
    trash = runtime.with_name(runtime.name + ".trash")
    if os.name == "nt":
        # Windows will not rename a directory while a program inside it runs.
        try:
            os.rename(runtime, trash)
        except OSError:
            return False
    else:
        with (runtime / IN_USE).open("a+b") as handle:
            if not _lock(handle, blocking=False):
                return False
            # Renaming first also stops a pip orphaned by a killed install: its paths vanish.
            os.rename(runtime, trash)
    shutil.rmtree(trash, ignore_errors=True)
    return True


def reclaim(cache, keep=None):
    """Delete runtimes that no launch can use any more.

    Candidates are interrupted installs, runtimes replaced by a rebuild, runtimes
    whose interpreter no longer starts, and revisions that no plugin on disk
    still uses. A runtime is kept while another process is installing that
    key, while a server holds its in-use lock, or within RECLAIM_AFTER of its last
    launch.
    """
    now = time.time()
    for entry in cache.iterdir():
        try:
            name = entry.name
            if name.endswith(".trash"):
                shutil.rmtree(entry, ignore_errors=True)
                continue
            key = name.rsplit("-", 1)[0]
            if name == keep or "-" not in name or entry.is_symlink() or not entry.is_dir() \
                    or not (cache / (key + ".lock")).is_file():
                continue
            owners = entry / OWNERS
            published = _published(cache, key) == name
            try:
                last = owners.stat().st_mtime
            except FileNotFoundError:
                # Never launched; runtimes from earlier releases had no owners file.
                last = entry.stat().st_mtime if published else None
            if last is not None and now - last < RECLAIM_AFTER:
                continue
            with installation_lock(cache / (key + ".lock"), blocking=False) as lock:
                if lock is None:
                    continue  # being installed right now
                published = _published(cache, key) == name
                if published and _runs(_interpreter(entry)) and (not owners.is_file() or _still_shipped(key, owners)):
                    os.utime(owners if owners.is_file() else entry)  # checked; look again later
                    continue
                if _remove_unused(entry) and published:
                    (cache / (key + ".ready")).unlink(missing_ok=True)
        except OSError:
            continue


def _install(cache, key, revision, marker):
    # Virtual environments contain absolute paths, so keep their original
    # location and publish the pointer only after installation succeeds.
    location = Path(tempfile.mkdtemp(prefix=key + "-", dir=cache))
    try:
        with _terminate_as_exit():
            print("Titan is preparing its private Python environment.", file=sys.stderr, flush=True)
            code = location / "engine"
            _checkout_source(code, revision)
            venv.EnvBuilder(with_pip=True, symlinks=os.name != "nt").create(location)
            python = _interpreter(location)
            subprocess.run([str(python), "-I", "-m", "pip", "--disable-pip-version-check", "install", "--no-input",
                            "--require-hashes", "--only-binary=:all:", "--no-deps", "-r", str(code / LOCK_FILE)], stdout=sys.stderr, check=True)
            subprocess.run([str(python), "-I", "-m", "pip", "check"], stdout=sys.stderr, check=True)
            site = subprocess.check_output([str(python), "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], text=True).strip()
            (Path(site) / "titan_engine.pth").write_text(str(code) + "\n", encoding="utf-8")
            subprocess.run([str(python), "-I", "-c", "import app, tools.cli.titan, mcp.server.fastmcp"], stdout=sys.stderr, check=True)
            pointer = location / "ready.tmp"
            pointer.write_text(location.name, encoding="utf-8")
            os.replace(pointer, marker)
    except BaseException:
        shutil.rmtree(location, ignore_errors=True)
        raise
    return location


def _note_launch(runtime, plugin_dir):
    owners = runtime / OWNERS
    try:
        known = owners.read_text(encoding="utf-8").splitlines() if owners.is_file() else []
        if str(plugin_dir) not in known:
            fd = os.open(owners, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
            if os.name == "posix":
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
                    os.close(fd)
                    raise OSError(f"Refusing unsafe file: {owners}")
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as handle:
                handle.write(str(plugin_dir) + "\n")
        os.utime(owners)
    except OSError:
        pass


def _secure_cache(cache, *, force=False):
    """Secure runtime files without following venv interpreter symlinks."""
    missing = []
    current = cache
    while not current.exists():
        if current.is_symlink():
            raise OSError(f"Refusing symbolic link: {current}")
        missing.append(current)
        current = current.parent
    for directory in reversed(missing):
        directory.mkdir(mode=0o700, exist_ok=True)
    if os.name != "posix" or not hasattr(os, "O_NOFOLLOW"):
        return
    cache_fd = os.open(cache, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(cache_fd)
        if info.st_uid != os.geteuid():
            raise OSError(f"Runtime directory has another owner: {cache}")
        os.fchmod(cache_fd, 0o700)
        marker_value = f"v1:{info.st_dev}:{info.st_ino}\n".encode("ascii")
        if not force:
            try:
                marker_fd = os.open(".permissions-v1", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=cache_fd)
                try:
                    marker = os.fstat(marker_fd)
                    if (stat.S_ISREG(marker.st_mode) and marker.st_nlink == 1
                            and marker.st_uid == os.geteuid()
                            and stat.S_IMODE(marker.st_mode) == 0o600
                            and os.read(marker_fd, 128) == marker_value):
                        return
                finally:
                    os.close(marker_fd)
            except FileNotFoundError:
                pass
    finally:
        os.close(cache_fd)
    for _root, _dirs, files, dir_fd in os.fwalk(cache, follow_symlinks=False):
        if os.fstat(dir_fd).st_uid != os.geteuid():
            raise OSError(f"Runtime directory has another owner: {_root}")
        os.fchmod(dir_fd, 0o700)
        for name in files:
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
            except OSError as exc:
                # Virtual environments intentionally contain interpreter links.
                if os.path.islink(os.path.join(_root, name)):
                    continue
                raise exc
            try:
                info = os.fstat(fd)
                if info.st_uid != os.geteuid():
                    raise OSError(f"Runtime file has another owner: {os.path.join(_root, name)}")
                if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    os.fchmod(fd, 0o600 | (info.st_mode & 0o100))
            finally:
                os.close(fd)
    fd, temporary = tempfile.mkstemp(prefix=".permissions-", dir=cache)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as marker:
            fd = -1
            marker.write(marker_value)
        os.replace(temporary, cache / ".permissions-v1")
    finally:
        if fd != -1:
            os.close(fd)
        if os.path.exists(temporary):
            os.unlink(temporary)


def managed_python():
    plugin_dir = Path(__file__).resolve().parent
    revision = _source_revision(plugin_dir)
    cache_root = os.environ.get("TITAN_PLUGIN_RUNTIME_HOME") or Path.home() / ".titan" / "plugin-runtimes"
    cache = Path(cache_root).expanduser().resolve() / "hermes"
    _secure_cache(cache)
    key = f"{sys.implementation.cache_tag}-{sysconfig.get_platform()}-{revision}"
    marker = cache / (key + ".ready")

    def installed():
        name = _published(cache, key)
        if not name or not name.startswith(key + "-") or Path(name).name != name:
            return None
        runtime = cache / name
        python = _interpreter(runtime)
        # A runtime whose interpreter cannot start is rebuilt rather than trusted.
        return runtime if python.is_file() and _runs(python) else None

    reclaim(cache, keep=_published(cache, key))
    runtime = installed()
    installed_now = False
    if runtime is None:
        with installation_lock(cache / (key + ".lock")):
            runtime = installed()
            if runtime is None:
                installed_now = True
                runtime = _install(cache, key, revision, marker)
    _note_launch(runtime, plugin_dir)
    if installed_now:
        _secure_cache(cache, force=True)
    return _interpreter(runtime)


def _mark_in_use(python):
    # The descriptor survives exec, so the server holds this shared lock for its
    # whole life and reclaim() leaves its runtime alone.
    if os.name == "nt":
        return
    try:
        handle = (Path(python).parent.parent / IN_USE).open("a+b")
        _lock(handle, shared=True)
        os.set_inheritable(handle.fileno(), True)
    except OSError:
        return  # RECLAIM_AFTER still protects a recently launched runtime
    _held.append(handle)


def _hand_off(argv: list[str]) -> int:
    """Replace this process with argv, or run it as a child on Windows."""
    # Windows has no real exec: os.exec* there neither quotes arguments containing
    # spaces nor keeps the caller's stdio attached, which breaks MCP servers.
    if os.name == "nt":
        return subprocess.call(argv)
    os.execv(argv[0], argv)
    return 0  # unreachable: execv does not return

def main(argv):
    if sys.version_info < (3, 10):
        print("Titan requires Python 3.10 or later with venv and pip.", file=sys.stderr)
        return 1
    try:
        python = str(managed_python())
        if argv == ["--runtime-python"]:
            print(python)
            return 0
        if argv[:1] == ["configure"]:
            args = ["tools.cli.onboarding", "--providers-only", *argv[1:]]
        elif argv[:1] == ["--module"] and len(argv) > 1:
            args = argv[1:]
        else:
            args = ["tools.cli.titan", *argv]
        _mark_in_use(python)
        return _hand_off([python, "-I", "-m", *args])
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Titan could not start its private runtime: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    if os.name == "posix":
        os.umask(0o077)
    raise SystemExit(main(sys.argv[1:]))
