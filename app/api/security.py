"""Authentication and origin checks for Titan's local HTTP server."""
from __future__ import annotations

import base64
import binascii
import hmac
import os
import secrets
import tempfile
import stat
import urllib.request
from pathlib import Path

from starlette.responses import JSONResponse


def token_path(home: Path) -> Path:
    return home / "runtime" / "http-token"


def read_http_token(home: Path) -> str:
    """Read only an owner-private regular token file, without following symlinks."""
    path = token_path(home)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    if not hasattr(os, "O_NOFOLLOW") and path.is_symlink():
        raise RuntimeError("Invalid Titan HTTP token file")
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise RuntimeError("Invalid Titan HTTP token file") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeError("Invalid Titan HTTP token file")
        if os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
            raise RuntimeError("Titan HTTP token file must be owner-private")
        value = os.read(fd, 65)
    finally:
        os.close(fd)
    if len(value) != 64 or any(c not in b"0123456789abcdef" for c in value):
        raise RuntimeError("Invalid Titan HTTP token file")
    return value.decode("ascii")


def http_token(home: Path) -> str:
    """Return the per-workspace token, creating it atomically for concurrent servers."""
    path = token_path(home)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    for _ in range(3):
        try:
            return read_http_token(home)
        except FileNotFoundError:
            fd, name = tempfile.mkstemp(prefix=".http-token-", dir=path.parent)
            try:
                with os.fdopen(fd, "w", encoding="ascii") as handle:
                    handle.write(secrets.token_hex(32))
                try:
                    os.link(name, path)
                except FileExistsError:
                    pass
            finally:
                os.unlink(name)
    raise RuntimeError("Titan HTTP token file disappeared during startup")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def local_http_opener():
    """Never send local credentials through a proxy or follow a redirect."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def local_headers_ok(scope: dict) -> bool:
    headers = scope.get("headers", [])
    hosts = [value for key, value in headers if key.lower() == b"host"]
    origins = [value for key, value in headers if key.lower() == b"origin"]
    fetch_sites = [value.lower() for key, value in headers if key.lower() == b"sec-fetch-site"]
    server = scope.get("server")
    if len(hosts) != 1 or len(origins) > 1 or len(fetch_sites) > 1 or not server:
        return False
    if fetch_sites and fetch_sites[0] not in {b"none", b"same-origin"}:
        return False
    port = server[1]
    allowed = {f"127.0.0.1:{port}".encode(), f"localhost:{port}".encode()}
    if hosts[0].lower() not in allowed:
        return False
    return not origins or origins[0].lower() == b"http://" + hosts[0].lower()


def token_matches(headers: list, token: str) -> bool:
    values = [value for key, value in headers if key.lower() == b"x-titan-token"]
    auth = [value for key, value in headers if key.lower() == b"authorization"]
    if len(values) > 1 or len(auth) > 1 or (values and auth):
        return False
    candidate = values[0] if len(values) == 1 else b""
    if not values and len(auth) == 1 and auth[0].startswith(b"Basic "):
        try:
            username, candidate = base64.b64decode(auth[0][6:], validate=True).split(b":", 1)
            if username != b"titan":
                candidate = b""
        except (ValueError, binascii.Error):
            candidate = b""
    return hmac.compare_digest(candidate, token.encode("ascii"))


class LocalHTTPGuard:
    def __init__(self, app, home: Path):
        self.app, self.home = app, home

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if not local_headers_ok(scope):
            await JSONResponse({"error": "forbidden"}, status_code=403)(scope, receive, send)
            return
        try:
            token = http_token(self.home)
        except (OSError, RuntimeError):
            await JSONResponse({"error": "token unavailable"}, status_code=503)(scope, receive, send)
            return
        if not token_matches(scope.get("headers", []), token):
            await JSONResponse({"error": "unauthorized"}, status_code=401,
                               headers={"WWW-Authenticate": 'Basic realm="Titan"', "Cache-Control": "no-store"})(scope, receive, send)
            return
        await self.app(scope, receive, send)
