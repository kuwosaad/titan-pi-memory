"""Exercise browser onboarding over a real loopback socket with isolated data."""
import http.client
import base64
import json
import os
import threading
import time
from unittest.mock import patch

import pytest

from tools.cli import onboarding, titan


@pytest.fixture
def server(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith('TITAN_'):
            monkeypatch.delenv(key)
    monkeypatch.setattr(titan, 'TITAN_HOME', tmp_path / 'titan')
    monkeypatch.setattr(titan, '_explicit_titan_home', False)
    instance = onboarding.OnboardingServer('pi')
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    yield instance
    instance.shutdown()
    thread.join(timeout=5)
    instance.server_close()


def request(server, method, path, data=None, headers=None):
    conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=5)
    body = json.dumps(data).encode() if data is not None else None
    conn.request(method, path, body, headers or {})
    response = conn.getresponse()
    result = (response.status, response.read())
    conn.close()
    return result


def auth(server):
    return {'X-Titan-Token': server.token, 'Content-Type': 'application/json'}


def selection():
    return {'agent': 'pi', 'extraction': {'backend': 'openai', 'model': 'gpt-4o-mini'},
            'embedding': {'backend': 'ollama', 'model': 'nomic-embed-text:v1.5'},
            'keys': {'OPENAI_API_KEY': 'fixture-secret-value'}}


def test_loopback_host_origin_and_token_are_enforced(server):
    assert server.server_address[0] == '127.0.0.1'
    assert request(server, 'GET', '/api/state')[0] == 401
    assert request(server, 'GET', '/api/state', headers=auth(server))[0] == 200
    assert request(server, 'GET', '/api/state', headers={**auth(server), 'Host': 'evil.test'})[0] == 403
    assert request(server, 'GET', '/api/state', headers={**auth(server), 'Origin': 'https://evil.test'})[0] == 403
    assert request(server, 'POST', '/api/install', selection(), {'Content-Type': 'application/json'})[0] == 401
    assert request(server, 'POST', '/api/install', selection(), {**auth(server), 'Origin': 'https://evil.test'})[0] == 403


def test_browser_sign_in_covers_page_assets_and_api(server):
    for path in ('/', '/app.js', '/api/state'):
        assert request(server, 'GET', path)[0] == 401
    credential = base64.b64encode(f'titan:{server.token}'.encode()).decode()
    headers = {'Authorization': f'Basic {credential}'}
    for path in ('/', '/app.js', '/api/state'):
        assert request(server, 'GET', path, headers=headers)[0] == 200
    assert request(server, 'GET', '/', headers={**headers, 'Host': 'bad.example'})[0] == 403
    assert request(server, 'GET', '/api/state', headers={**headers, 'Origin': 'https://bad.example'})[0] == 403
    assert request(server, 'GET', '/api/state', headers={**headers, 'Sec-Fetch-Site': 'cross-site'})[0] == 403
    assert request(server, 'GET', '/api/state', headers={**headers, 'Sec-Fetch-Site': 'same-origin'})[0] == 200
    assert request(server, 'GET', '/api/state', headers={**headers, 'Sec-Fetch-Site': 'none'})[0] == 200


def test_duplicate_security_headers_are_rejected(server):
    basic = base64.b64encode(f'titan:{server.token}'.encode()).decode()
    host = f'127.0.0.1:{server.server_port}'
    for duplicate in ('Host', 'Origin', 'Authorization', 'X-Titan-Token', 'Sec-Fetch-Site'):
        conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=5)
        conn.putrequest('GET', '/api/state', skip_host=True)
        fields = {'Host': host, 'Authorization': f'Basic {basic}'}
        if duplicate == 'X-Titan-Token':
            fields.pop('Authorization')
            fields[duplicate] = server.token
        elif duplicate == 'Origin':
            fields[duplicate] = 'http://' + host
        elif duplicate == 'Sec-Fetch-Site':
            fields[duplicate] = 'same-origin'
        for name, value in fields.items():
            conn.putheader(name, value)
            if name == duplicate:
                conn.putheader(name, value)
        conn.endheaders()
        response = conn.getresponse()
        assert response.status == 403
        response.read()
        conn.close()


def test_install_persists_only_to_agent_namespace_and_redacts_secret(server, tmp_path):
    secret = selection()['keys']['OPENAI_API_KEY']
    with patch.object(onboarding, 'check_configuration', return_value={'ok': True, 'errors': []}):
        assert request(server, 'POST', '/api/validate', selection(), auth(server))[0] == 200
    status, body = request(server, 'POST', '/api/install', selection(), auth(server))
    assert status == 200 and secret.encode() not in body
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        status, body = request(server, 'GET', '/api/status', headers=auth(server))
        assert secret.encode() not in body
        if json.loads(body)['state'] != 'running':
            break
        time.sleep(.01)
    assert json.loads(body)['state'] == 'complete'
    env = tmp_path / 'titan' / 'agents' / 'pi' / '.env'
    assert secret in env.read_text()
    # Windows chmod only controls the read-only flag, not POSIX access bits.
    if os.name == 'posix':
        assert env.stat().st_mode & 0o077 == 0
    assert not (tmp_path / 'titan' / '.env').exists()
    status, body = request(server, 'GET', '/api/state', headers=auth(server))
    assert status == 200 and secret.encode() not in body
    assert 'OPENAI_API_KEY' in json.loads(body)['saved_keys']


def test_existing_database_blocks_embedding_change(server, tmp_path):
    home = tmp_path / 'titan' / 'agents' / 'pi'
    config = home / 'config' / 'embedding_models.yaml'
    config.parent.mkdir(parents=True)
    config.write_text('current: ollama\nollama:\n  model: nomic-embed-text:v1.5\n')
    (home / 'memory.db').write_bytes(b'fixture')
    data = selection()
    data['embedding']['model'] = 'mxbai-embed-large'
    status, body = request(server, 'POST', '/api/validate', data, auth(server))
    assert status == 400
    assert 'migration' in body.decode().lower()


def test_install_failure_is_reported_without_leaking_exception(server):
    with patch.object(onboarding, 'check_configuration', return_value={'ok': True, 'errors': []}):
        assert request(server, 'POST', '/api/validate', selection(), auth(server))[0] == 200
    with patch.object(onboarding, '_install', side_effect=RuntimeError('fixture-secret-value')):
        status, _ = request(server, 'POST', '/api/install', selection(), auth(server))
        assert status == 200
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            _, body = request(server, 'GET', '/api/status', headers=auth(server))
            if json.loads(body)['state'] != 'running':
                break
            time.sleep(.01)
        assert json.loads(body)['state'] == 'error'
        assert b'fixture-secret-value' not in body


def test_ui_assets_are_served(server):
    for path in ('/', '/style.css', '/app.js', '/source-serif-regular.ttf'):
        assert request(server, 'GET', path)[0] == 401
        assert request(server, 'GET', path, headers=auth(server))[0] == 200


def test_validation_is_bound_to_exact_payload_and_failure_writes_nothing(server, tmp_path):
    data = selection()
    with patch.object(onboarding, 'check_configuration', return_value={'ok': True, 'errors': []}):
        assert request(server, 'POST', '/api/validate', data, auth(server))[0] == 200
    changed = selection()
    changed['extraction']['model'] = 'gpt-4.1-mini'
    assert request(server, 'POST', '/api/install', changed, auth(server))[0] == 400
    assert not (tmp_path / 'titan').exists()
    with patch.object(onboarding, 'check_configuration', return_value={'ok': False, 'errors': ['Provider unavailable']}):
        assert request(server, 'POST', '/api/validate', data, auth(server))[0] == 400
    assert request(server, 'POST', '/api/install', data, auth(server))[0] == 400
    assert not (tmp_path / 'titan').exists()


@pytest.mark.parametrize("agent", ["codex", "claude-code", "grok", "hermes-work", "opencode", "pi"])
def test_plugin_provider_setup_only_saves_the_selected_namespace(tmp_path, monkeypatch, agent):
    monkeypatch.setattr(titan, 'TITAN_HOME', tmp_path / 'titan')
    monkeypatch.setattr(titan, '_explicit_titan_home', False)
    with onboarding.OnboardingServer(agent, providers_only=True) as instance:
        thread = threading.Thread(target=instance.serve_forever, daemon=True)
        thread.start()
        try:
            headers = auth(instance)
            status, body = request(instance, 'GET', '/api/state', headers=headers)
            assert status == 200
            state = json.loads(body)
            assert state['providers_only'] and state['locked_agent'] == agent
            assert [item['id'] for item in state['agents']] == [agent]
            data = {**selection(), 'agent': agent}
            with patch.object(onboarding, 'check_configuration', return_value={'ok': True, 'errors': []}):
                assert request(instance, 'POST', '/api/validate', data, headers)[0] == 200
                other = {**data, 'agent': 'other-agent'}
                assert request(instance, 'POST', '/api/install', other, headers)[0] == 400
            with patch.object(onboarding, '_install', side_effect=AssertionError('must preserve native host registration')):
                assert request(instance, 'POST', '/api/install', data, headers)[0] == 200
                deadline = time.monotonic() + 5
                while instance.status['state'] == 'running' and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert instance.status['state'] == 'complete'
            assert (tmp_path / 'titan' / 'agents' / agent / '.env').is_file()
        finally:
            instance.shutdown()
            thread.join()
