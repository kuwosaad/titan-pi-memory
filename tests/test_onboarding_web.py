import http.client
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from tools.cli import onboarding, titan


class OnboardingTests(unittest.TestCase):
    def setUp(self):
        # Runtime imports can hydrate config overrides from other test homes.
        self.patch_env = patch.dict(os.environ, {
            key: value for key, value in os.environ.items() if not key.startswith('TITAN_')
        }, clear=True)
        self.patch_env.start()
        self.addCleanup(self.patch_env.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.patch_home = patch.object(titan, 'TITAN_HOME', Path(self.temp.name))
        self.patch_explicit = patch.object(titan, '_explicit_titan_home', None)
        self.patch_home.start()
        self.patch_explicit.start()
        self.server = onboarding.OnboardingServer()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.patch_explicit.stop()
        self.patch_home.stop()
        self.temp.cleanup()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        conn.request(method, path, body, headers or {})
        response = conn.getresponse()
        result = response.status, response.read()
        conn.close()
        return result

    def test_state_requires_token_and_rejects_host_and_origin(self):
        self.assertEqual(self.request('GET', '/api/state')[0], 401)
        token = {'X-Titan-Token': self.server.token}
        status, body = self.request('GET', '/api/state', headers=token)
        self.assertEqual(status, 200)
        self.assertIn('pi', [a['id'] for a in json.loads(body)['agents']])
        self.assertEqual(self.request('GET', '/api/state', headers={**token, 'Origin': 'https://evil.example'})[0], 403)
        self.assertEqual(self.request('GET', '/api/state', headers={**token, 'Host': 'evil.example'})[0], 403)

    def test_link_code_signs_browser_in_once_with_strict_cookie(self):
        import base64
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        conn.request('GET', f'/?code={self.server.link_code}', headers={'Sec-Fetch-Site': 'none'})
        response = conn.getresponse()
        response.read()
        cookie = response.getheader('Set-Cookie')
        conn.close()
        self.assertEqual((response.status, response.getheader('Location')), (303, '/'))
        self.assertIn('HttpOnly', cookie)
        self.assertIn('SameSite=Strict', cookie)
        session = {'Cookie': cookie.split(';')[0]}
        self.assertEqual(self.request('GET', '/api/state', headers=session)[0], 200)
        self.assertEqual(self.request('GET', '/api/state', headers={**session, 'Origin': 'https://evil.example'})[0], 403)
        # The code works once; a reused or wrong code falls back to sign-in.
        self.assertEqual(self.request('GET', f'/?code={self.server.link_code}')[0], 401)
        self.assertEqual(self.request('GET', '/?code=wrong')[0], 401)
        self.assertEqual(self.request('GET', f'/?code={self.server.link_code}', headers={'Host': 'evil.example'})[0], 403)
        wrong = base64.b64encode(b'titan:wrong').decode()
        self.assertEqual(self.request('GET', '/', headers={'Authorization': f'Basic {wrong}'})[0], 401)
        self.assertEqual(self.request('GET', '/api/state', headers={'Cookie': f'{self.server.cookie_name}=wrong'})[0], 401)

    def test_cross_site_code_cannot_sign_in(self):
        self.assertEqual(self.request('GET', f'/?code={self.server.link_code}', headers={'Sec-Fetch-Site': 'cross-site'})[0], 403)
        self.assertFalse(self.server.link_used)

    def test_install_saves_selected_models_and_keys_in_agent_namespace(self):
        data = {'agent': 'pi', 'extraction': {'backend': 'openai', 'model': 'gpt-4o-mini'},
                'embedding': {'backend': 'ollama', 'model': 'nomic-embed-text:v1.5'}, 'keys': {'OPENAI_API_KEY': 'secret-example'}}
        self.assertEqual(onboarding._validate(data), [])
        self.assertEqual(onboarding._install(data, 'global', None), 0)
        home = Path(self.temp.name) / 'agents' / 'pi'
        self.assertIn('OPENAI_API_KEY=secret-example', (home / '.env').read_text())
        self.assertFalse((Path(self.temp.name) / '.env').exists())
        self.assertEqual(titan._load_yaml(home / 'config' / 'extraction_models.yaml')['current'], 'openai')
        self.assertNotIn('secret-example', json.dumps(onboarding._state('pi')))

    def test_plugin_configure_key_takes_precedence_and_is_visible(self):
        home = Path(self.temp.name) / 'agents' / 'claude-code'
        home.mkdir(parents=True)
        (home / '.env').write_text('OPENCODE_GO_API_KEY=old-saved-key\n')
        (home / onboarding.MANAGED_KEYS_FILE).write_text(json.dumps({'OPENCODE_GO_API_KEY': '/plugin configure'}))
        data = {'agent': 'claude-code', 'extraction': {'backend': 'opencode_go', 'model': 'deepseek-v4-flash'},
                'embedding': {'backend': 'ollama', 'model': 'nomic-embed-text:v1.5'}, 'keys': {}}

        state = onboarding._state('claude-code')
        self.assertEqual(state['managed_keys'], {'OPENCODE_GO_API_KEY': '/plugin configure'})
        self.assertNotIn('OPENCODE_GO_API_KEY', state['saved_keys'])
        # No key is required here: the plugin field supplies it.
        self.assertEqual(onboarding._validate(data), [])
        # A replacement would be silently overridden, so it is refused with directions.
        errors = onboarding._validate({**data, 'keys': {'OPENCODE_GO_API_KEY': 'new-key'}})
        self.assertEqual(len(errors), 1)
        self.assertIn('/plugin configure', errors[0])
        self.assertIn('takes precedence', errors[0])
        # The connection check does not probe a key it cannot see.
        from tools.cli.onboarding_checks import check_configuration
        with patch('tools.cli.onboarding_checks.requests') as requests:
            requests.get.return_value.status_code = 200
            requests.get.return_value.json.return_value = {'models': [{'name': 'nomic-embed-text:v1.5'}]}
            result = check_configuration(data, configs={'extraction': {}, 'embedding': {}}, env={},
                                         managed_keys=onboarding._managed_keys(home))
            requests.post.assert_not_called()
        self.assertTrue(result['ok'], result)
        self.assertIn('/plugin configure', result['warnings'][0])

        (home / onboarding.MANAGED_KEYS_FILE).unlink()
        state = onboarding._state('claude-code')
        self.assertEqual(state['managed_keys'], {})
        self.assertIn('OPENCODE_GO_API_KEY', state['saved_keys'])
        self.assertEqual(onboarding._validate({**data, 'keys': {'OPENCODE_GO_API_KEY': 'new-key'}}), [])

    def test_validation_and_body_limit(self):
        headers = {'X-Titan-Token': self.server.token, 'Content-Type': 'application/json'}
        status, body = self.request('POST', '/api/validate', '{}', headers)
        self.assertEqual(status, 400)
        self.assertFalse(json.loads(body)['ok'])
        self.assertEqual(self.request('POST', '/api/validate', 'x' * (onboarding.MAX_BODY + 1), headers)[0], 400)

    def test_pull_requires_token_and_invokes_ollama_without_shell(self):
        headers = {'X-Titan-Token': self.server.token, 'Content-Type': 'application/json'}
        with patch.object(onboarding.subprocess, 'run') as runner:
            runner.return_value.returncode = 0
            status, _ = self.request('POST', '/api/pull', json.dumps({'model': 'nomic-embed-text:v1.5'}), headers)
            self.assertEqual(status, 200)
            for _ in range(100):
                if self.server.status['state'] != 'running':
                    break
                threading.Event().wait(0.01)
            runner.assert_called_once()
            self.assertEqual(runner.call_args.args[0], ['ollama', 'pull', 'nomic-embed-text:v1.5'])
            self.assertFalse(self.server.installed)

    def test_explicit_home_locks_agent(self):
        self.server.locked_agent = 'pi'
        headers = {'X-Titan-Token': self.server.token}
        self.assertEqual(self.request('GET', '/api/state?agent=codex', headers=headers)[0], 403)

    def test_malformed_json_fields_return_400(self):
        headers = {'X-Titan-Token': self.server.token, 'Content-Type': 'application/json'}
        base = {'agent': 'pi', 'extraction': {'backend': 'ollama', 'model': 'llama'},
                'embedding': {'backend': 'ollama', 'model': 'nomic'}, 'keys': {}}
        cases = [[], {'agent': []}, {**base, 'keys': {'OPENAI_API_KEY': 123}},
                 {**base, 'extraction': {'backend': {}, 'model': 'x'}}]
        for data in cases:
            with self.subTest(data=data):
                self.assertEqual(self.request('POST', '/api/validate', json.dumps(data), headers)[0], 400)

    def test_malformed_existing_embedding_config_returns_400(self):
        config = Path(self.temp.name) / 'agents' / 'pi' / 'config' / 'embedding_models.yaml'
        config.parent.mkdir(parents=True)
        config.write_text('current: [bad, value]\n')
        headers = {'X-Titan-Token': self.server.token, 'Content-Type': 'application/json'}
        data = {'agent': 'pi', 'extraction': {'backend': 'ollama', 'model': 'llama'},
                'embedding': {'backend': 'ollama', 'model': 'nomic'}, 'keys': {}}
        with patch.object(onboarding, 'check_configuration') as check:
            self.assertEqual(self.request('POST', '/api/validate', json.dumps(data), headers)[0], 400)
            check.assert_not_called()

    def test_existing_store_blocks_embedding_change(self):
        home = Path(self.temp.name) / 'agents' / 'pi'
        (home / 'config').mkdir(parents=True)
        (home / 'config' / 'embedding_models.yaml').write_text('current: ollama\nollama:\n  model: old-model\n')
        (home / 'memory.db').write_bytes(b'existing')
        data = {'agent': 'pi', 'extraction': {'backend': 'ollama', 'model': 'llama'},
                'embedding': {'backend': 'ollama', 'model': 'new-model'}, 'keys': {}}
        self.assertTrue(any('migration' in e for e in onboarding._validate(data)))


if __name__ == '__main__':
    unittest.main()
