"""Inspect and repair private Titan data without following links in the tree."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path


def private_tree(root: Path, *, repair: bool = False) -> list[str]:
    """Return permission problems, optionally repairing regular files/directories.

    Symlinks and multiply linked files are never followed or modified.  The
    directory file descriptors keep traversal inside the opened tree even if a
    name is replaced concurrently.  Owner execute bits on files are retained
    because installed runtime binaries need them.
    """
    root = Path(os.path.abspath(Path(root).expanduser()))
    if root.name:
        # Follow links the user configured above the tree (such as a linked
        # home directory) once, up front; the root itself is never followed.
        root = Path(os.path.realpath(root.parent)) / root.name
    issues: list[str] = []
    if os.name != "posix" or not hasattr(os, "O_NOFOLLOW"):
        return [] if repair else [f"{root}: POSIX permission checks are unavailable on this platform"]

    def visit(parent_fd: int, name: str, display: Path) -> None:
        try:
            info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                issues.append(f"{display}: symbolic link (not followed)")
                return
            if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                issues.append(f"{display}: unsupported file type")
                return
            if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
                issues.append(f"{display}: hard-linked file (not modified)")
                return
            flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
            if stat.S_ISDIR(info.st_mode):
                flags |= os.O_DIRECTORY
            fd = os.open(name, flags, dir_fd=parent_fd)
            try:
                current = os.fstat(fd)
                if current.st_uid != os.geteuid():
                    issues.append(f"{display}: owned by uid {current.st_uid}, expected {os.geteuid()}")
                    return
                if stat.S_ISREG(current.st_mode) and current.st_nlink != 1:
                    issues.append(f"{display}: hard-linked file (not modified)")
                    return
                if (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino):
                    issues.append(f"{display}: changed during inspection")
                    return
                desired = 0o700 if stat.S_ISDIR(current.st_mode) else (0o600 | (current.st_mode & 0o100))
                if stat.S_IMODE(current.st_mode) != desired:
                    if repair:
                        os.fchmod(fd, desired)
                    else:
                        issues.append(f"{display}: mode {stat.S_IMODE(current.st_mode):04o}, expected {desired:04o}")
                if stat.S_ISDIR(current.st_mode):
                    for child in sorted(os.listdir(fd)):
                        visit(fd, child, display / child)
            finally:
                os.close(fd)
        except FileNotFoundError:
            # Concurrently removed entries need no repair.
            return
        except OSError as exc:
            issues.append(f"{display}: {exc.strerror or exc}")

    # Walk each parent by descriptor so an intermediate link cannot redirect
    # a repair outside the selected tree.
    parent_fd = os.open(root.anchor, os.O_RDONLY | os.O_DIRECTORY)
    parent = Path(root.anchor)
    try:
        for part in root.parts[1:-1]:
            parent = parent / part
            try:
                flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                # macOS exposes these system directories through fixed root-owned aliases.
                if sys.platform == "darwin" and str(parent) in {"/tmp", "/var"}:
                    expected = "/private" + str(parent)
                    if os.readlink(part, dir_fd=parent_fd) in {expected, expected.lstrip("/")}:
                        flags &= ~os.O_NOFOLLOW
                next_fd = os.open(part, flags, dir_fd=parent_fd)
            except FileNotFoundError:
                return []
            except OSError as exc:
                return [f"{parent}: {exc.strerror or exc}"]
            os.close(parent_fd)
            parent_fd = next_fd
        visit(parent_fd, root.name, root)
    finally:
        os.close(parent_fd)
    return issues


LINK_ISSUE = "symbolic link (not followed)"


def repair_private_tree(root: Path) -> list[str]:
    """Repair a private tree and return blocking problems.

    Symbolic links are skipped rather than followed, so they are not a reason
    to refuse to start (a linked ``.env`` or a runtime's ``bin/python``).
    """
    return [issue for issue in private_tree(root, repair=True) if not issue.endswith(LINK_ISSUE)]


def private_mkdir(path: Path) -> None:
    """Create missing path components with owner-only permissions."""
    path = Path(path)
    missing = []
    cursor = path
    while not cursor.exists():
        if cursor.is_symlink():
            raise OSError(f"Refusing symbolic link: {cursor}")
        missing.append(cursor)
        if cursor == cursor.parent:
            break
        cursor = cursor.parent
    if cursor.is_symlink():
        raise OSError(f"Refusing symbolic link: {cursor}")
    for directory in reversed(missing):
        directory.mkdir(mode=0o700, exist_ok=True)
        if directory.is_symlink():
            raise OSError(f"Refusing symbolic link: {directory}")


def secure_directory(path: Path) -> None:
    """Create and secure one directory without following its final symlink."""
    private_mkdir(path)
    if os.name != "posix":
        return
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_DIRECTORY", 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode):
            raise OSError(f"Not a directory: {path}")
        if info.st_uid != os.geteuid():
            raise OSError(f"Directory has another owner: {path}")
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)


def open_private_append(path: Path):
    """Open a private append/read file without following its final symlink."""
    flags = os.O_RDWR | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o600)
    try:
        if os.name == "posix":
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
                raise OSError(f"Refusing unsafe file: {path}")
            os.fchmod(fd, 0o600)
        return os.fdopen(fd, "a+b")
    except BaseException:
        os.close(fd)
        raise


def secure_cached_tree(root: Path, *, force: bool = False) -> list[str]:
    """Repair a private runtime once per directory identity, unless rebuilt."""
    if os.name != "posix" or not hasattr(os, "O_NOFOLLOW"):
        return []
    import tempfile

    secure_directory(root)
    info = root.stat(follow_symlinks=False)
    value = f"v1:{info.st_dev}:{info.st_ino}\n".encode("ascii")
    marker = root / ".permissions-v1"
    if not force:
        try:
            fd = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                current = os.fstat(fd)
                if (stat.S_ISREG(current.st_mode) and current.st_nlink == 1
                        and current.st_uid == os.geteuid()
                        and stat.S_IMODE(current.st_mode) == 0o600
                        and os.read(fd, 128) == value):
                    return []
            finally:
                os.close(fd)
        except FileNotFoundError:
            pass
    issues = repair_private_tree(root)
    if issues:
        return issues
    fd, temporary = tempfile.mkstemp(prefix=".permissions-", dir=root)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(value)
        os.replace(temporary, marker)
    finally:
        if fd != -1:
            os.close(fd)
        if os.path.exists(temporary):
            os.unlink(temporary)
    return []
