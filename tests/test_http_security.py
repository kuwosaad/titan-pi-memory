import asyncio
import base64
import os
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.security import LocalHTTPGuard, http_token
from integrations.claude_titan_plugin.runtime.common import daemon_command, spawn_daemon
from integrations.claude_titan_plugin.runtime.daemon import RuntimeGateway
from tools.cli.titan import run_graph, run_pattern_graph


def test_every_http_path_requires_token_and_loopback_headers(tmp_path):
    app = FastAPI()
    app.add_middleware(LocalHTTPGuard, home=tmp_path)
    @app.api_route('/{path:path}', methods=['GET', 'POST'])
    def any_path(path: str):
        return {'ok': True}
    client = TestClient(app, base_url='http://127.0.0.1:8002')
    token = http_token(tmp_path)
    for path in ('/health', '/graph', '/graph.js', '/api/memories', '/unknown'):
        assert client.get(path).status_code == 401
        assert client.get(path, headers={'X-Titan-Token': token}).status_code == 200
    assert client.post('/api/trace', headers={'X-Titan-Token': token}).status_code == 200
    assert client.get('/graph', headers={'X-Titan-Token': 'wrong'}).status_code == 401
    assert client.get('/graph', headers={'X-Titan-Token': token, 'Host': 'outside.example:8002'}).status_code == 403
    assert client.get('/graph', headers={'X-Titan-Token': token, 'Host': 'localhost:8001'}).status_code == 403
    assert client.get('/graph', headers={'X-Titan-Token': token, 'Origin': 'https://outside.example'}).status_code == 403
    assert client.get('/graph', headers={'X-Titan-Token': token, 'Origin': 'http://127.0.0.1:8002'}).status_code == 200
    for site in ('cross-site', 'same-site'):
        assert client.get('/graph', headers={'X-Titan-Token': token, 'Sec-Fetch-Site': site}).status_code == 403
    for site in ('none', 'same-origin'):
        assert client.get('/graph', headers={'X-Titan-Token': token, 'Sec-Fetch-Site': site}).status_code == 200
    assert client.get('/graph', headers=[('X-Titan-Token', token), ('X-Titan-Token', token)]).status_code == 401
    basic = base64.b64encode(f'titan:{token}'.encode()).decode()
    assert client.get('/graph', headers={'Authorization': f'Basic {basic}'}).status_code == 200
    assert client.get('/graph.js', headers={'Authorization': f'Basic {basic}'}).status_code == 200


def test_token_creation_is_private_and_atomic(tmp_path):
    with ThreadPoolExecutor(max_workers=12) as pool:
        tokens = list(pool.map(lambda _: http_token(tmp_path), range(24)))
    assert len(set(tokens)) == 1
    if os.name == 'posix':
        assert (tmp_path / 'runtime' / 'http-token').stat().st_mode & 0o077 == 0


@pytest.mark.parametrize('run', [run_graph, run_pattern_graph])
def test_graph_rejects_network_bind_before_initialization(run):
    with patch('tools.cli.titan.configure_runtime_for_agent') as configure:
        with pytest.raises(ValueError, match='only bind'):
            run(host='0.0.0.0')
        configure.assert_not_called()


def test_daemon_token_stays_out_of_command_line(tmp_path, monkeypatch):
    monkeypatch.setenv('TITAN_CLAUDE_DATA', str(tmp_path))
    token = 'test-token-value'
    assert token not in daemon_command(8000, 'test', 'nonce', 1)
    with patch('integrations.claude_titan_plugin.runtime.common.subprocess.Popen') as popen:
        spawn_daemon(8000, token, 'test', 'nonce', 1)
    args, kwargs = popen.call_args
    assert token not in args[0]
    assert kwargs['env']['TITAN_CLAUDE_DAEMON_TOKEN'] == token


def test_daemon_gateway_checks_host_origin_and_token():
    async def downstream(scope, receive, send):
        raise AssertionError('health is handled by gateway')
    gateway = RuntimeGateway(downstream, token='token', module=object())
    async def request(headers):
        sent = []
        async def receive(): return {'type': 'http.request', 'body': b''}
        async def send(message): sent.append(message)
        scope = {'type': 'http', 'method': 'GET', 'path': '/health', 'server': ('127.0.0.1', 8002), 'headers': headers}
        await gateway(scope, receive, send)
        return sent[0]['status']
    host = (b'host', b'127.0.0.1:8002')
    token = (b'x-titan-claude-token', b'token')
    assert asyncio.run(request([host])) == 401
    assert asyncio.run(request([host, token])) == 200
    assert asyncio.run(request([(b'host', b'bad.example:8002'), token])) == 403
    assert asyncio.run(request([host, token, (b'origin', b'https://bad.example')])) == 403
    assert asyncio.run(request([host, token, token])) == 401
    assert asyncio.run(request([host, token, (b'sec-fetch-site', b'cross-site')])) == 403
    gateway.close()


def test_pi_server_over_loopback(tmp_path):
    import http.client
    import socket
    import subprocess
    import sys
    import time
    from pathlib import Path

    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    env = {**os.environ, 'HOME': str(tmp_path), 'TITAN_HOME': str(tmp_path / 'pi'),
           'TITAN_BASE_DIR': str(tmp_path / 'pi'), 'TITAN_PI_PORT': str(port),
           'TITAN_AUTO_INGEST_ENABLED': '0'}
    root = Path(__file__).resolve().parents[1]
    process = subprocess.Popen([sys.executable, str(root / 'tools/pi_extension/server.py')], cwd=root, env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    def request(path, headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
        try:
            conn.request('GET', path, headers=headers or {})
            response = conn.getresponse()
            response.read()
            return response.status
        finally:
            conn.close()
    try:
        deadline = time.monotonic() + 15
        while True:
            try:
                assert request('/health') == 401
                break
            except (OSError, ConnectionError):
                if process.poll() is not None or time.monotonic() > deadline:
                    raise AssertionError('Pi server failed to start: ' + process.stderr.read().decode())
                time.sleep(.05)
        token = http_token(tmp_path / 'pi')
        headers = {'X-Titan-Token': token}
        assert request('/health', headers) == 200
        assert request('/graph', headers) == 200
        assert request('/health', {**headers, 'Host': f'bad.example:{port}'}) == 403
        assert request('/health', {**headers, 'Origin': 'https://bad.example'}) == 403
    finally:
        process.terminate()
        process.wait(timeout=10)
        process.stderr.close()


def test_token_rejects_unsafe_files(tmp_path):
    from app.api.security import read_http_token
    path = tmp_path / 'runtime' / 'http-token'
    path.parent.mkdir()
    outside = tmp_path / 'outside'
    outside.write_text('a' * 64)
    outside.chmod(0o600)
    path.symlink_to(outside)
    with pytest.raises(RuntimeError):
        read_http_token(tmp_path)
    path.unlink()
    path.write_text('a' * 64)
    path.chmod(0o644)
    if os.name == 'posix':
        with pytest.raises(RuntimeError):
            read_http_token(tmp_path)
    path.chmod(0o600)
    path.write_text('a' * 65)
    with pytest.raises(RuntimeError):
        read_http_token(tmp_path)
    path.unlink()
    if hasattr(os, 'mkfifo'):
        os.mkfifo(path, 0o600)
        with pytest.raises(RuntimeError):
            read_http_token(tmp_path)


def test_local_clients_ignore_proxy_and_refuse_redirect(tmp_path, monkeypatch):
    import http.server
    import threading
    import urllib.error
    import urllib.request
    from app.api.security import local_http_opener
    from tools.pi_extension.titan_dashboard import _get

    seen = []
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get('X-Titan-Token')))
            if self.path == '/redirect':
                self.send_response(302)
                self.send_header('Location', '/leaked')
            else:
                self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{}')
        def log_message(self, *args): pass
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    home = tmp_path / 'home'
    token = http_token(home)
    base = f'http://127.0.0.1:{server.server_port}'
    monkeypatch.setenv('HTTP_PROXY', 'http://127.0.0.1:9')
    monkeypatch.setenv('http_proxy', 'http://127.0.0.1:9')
    monkeypatch.setenv('NO_PROXY', '')
    monkeypatch.setenv('no_proxy', '')
    monkeypatch.setenv('TITAN_HOME', str(home))
    monkeypatch.setenv('TITAN_PI_API_URL', base)
    try:
        assert _get('/health') == {}
        assert _get('/redirect')['error'] == 'HTTP 302'
        request = urllib.request.Request(base + '/redirect', headers={'X-Titan-Token': token})
        with pytest.raises(urllib.error.HTTPError) as exc:
            local_http_opener().open(request, timeout=2)
        assert exc.value.code == 302
        assert seen == [('/health', token), ('/redirect', token), ('/redirect', token)]
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_claude_identity_ignores_proxy_and_redirect(monkeypatch):
    import http.server
    import json
    import threading
    from integrations.claude_titan_plugin.runtime.common import RuntimeState
    from integrations.claude_titan_plugin.runtime.proxy import _identity

    seen = []
    redirect = False
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get('X-Titan-Claude-Token')))
            self.send_response(302 if redirect else 200)
            if redirect:
                self.send_header('Location', '/leaked')
            self.end_headers()
            self.wfile.write(json.dumps({'ok': True, 'pid': os.getpid(), 'owner_nonce': 'nonce', 'started_at': 1}).encode())
        def log_message(self, *args): pass
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv('HTTP_PROXY', 'http://127.0.0.1:9')
    monkeypatch.setenv('http_proxy', 'http://127.0.0.1:9')
    monkeypatch.setenv('NO_PROXY', '')
    monkeypatch.setenv('no_proxy', '')
    state = RuntimeState(os.getpid(), server.server_port, 'fixture-token', 'v', 'test', 'nonce', 1)
    try:
        assert _identity(state)['ok'] is True
        redirect = True
        assert _identity(state) is None
        assert seen == [('/identity', 'fixture-token'), ('/identity', 'fixture-token')]
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
