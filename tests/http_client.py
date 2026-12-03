"""Authenticated loopback client for route tests."""
from fastapi.testclient import TestClient as FastAPITestClient


class TestClient(FastAPITestClient):
    def __init__(self, app, *args, **kwargs):
        from app.api.security import LocalHTTPGuard, http_token

        guard = next(middleware for middleware in app.user_middleware if middleware.cls is LocalHTTPGuard)
        home = guard.kwargs["home"]

        kwargs.setdefault("base_url", "http://127.0.0.1:8000")
        headers = dict(kwargs.pop("headers", {}) or {})
        headers.setdefault("X-Titan-Token", http_token(home))
        super().__init__(app, *args, headers=headers, **kwargs)
