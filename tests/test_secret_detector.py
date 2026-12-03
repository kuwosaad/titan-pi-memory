"""Synthetic examples, not the audit's original unavailable credential strings."""
from app.security.detector import redact_text, sanitize

# The audit's exact strings were unavailable; these are independent examples.
import json
import os
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolated_titan_home(tmp_path, monkeypatch):
    """Keep every save in this module out of the developer's real Titan home."""
    from app.runtime.context import reset_runtime_context_cache
    home = tmp_path / 'titan-home'
    for name in list(os.environ):
        if name.startswith('TITAN_') and name != 'TITAN_SECRET_MODE':
            monkeypatch.delenv(name, raising=False)
    for name in ('TITAN_HOME', 'TITAN_BASE_DIR', 'TITAN_SHARED_HOME'):
        monkeypatch.setenv(name, str(home))
    reset_runtime_context_cache()
    yield
    reset_runtime_context_cache()
# Build credential-shaped fixtures from synthetic components at test time.
FIXTURES = Path(__file__).parent / "fixtures"
FAKE_CREDENTIALS = ["".join(parts) for parts in json.loads((FIXTURES / "synthetic-secret-corpus.json").read_text())]
AUDIT_CREDENTIALS = {
    name: "".join(parts)
    for name, parts in json.loads((FIXTURES / "original-audit-synthetic.json").read_text()).items()
}


def test_fake_audit_categories_are_removed():
    assert len(FAKE_CREDENTIALS) == 30
    for fake in FAKE_CREDENTIALS:
        cleaned, counts = redact_text(fake)
        assert counts, repr(fake)
        assert fake not in cleaned


def test_original_30_audit_examples_are_detected():
    assert len(AUDIT_CREDENTIALS) == 30
    for name, fake in AUDIT_CREDENTIALS.items():
        cleaned, counts = redact_text(fake)
        assert counts and fake not in cleaned, name


def test_ordinary_text_and_known_hash_context_are_preserved():
    for text in ('Please send the report tomorrow.',
                 'commit a1b2c3d4e5f60718293a4b5c6d7e8f90',
                 '550e8400-e29b-41d4-a716-446655440000',
                 'The secret of good code is clarity.',
                 'The password is important.', 'The token is required.',
                 'const name = "a useful ordinary sentence";'):
        assert redact_text(text)[0] == text


def test_benign_corpus_is_preserved():
    benign = json.loads((Path(__file__).parent / "fixtures/secret-detector-benign.json").read_text())
    assert len(benign) >= 55
    assert [text for text in benign if redact_text(text)[1]] == []


def test_structured_values_are_redacted():
    value, counts = sanitize({'message': 'hello', 'api_key': 'short-value'})
    assert value == {'message': 'hello', 'api_key': '[redacted]'}
    assert counts['credential_field'] == 1


def test_strict_ingest_replaces_the_complete_payload(monkeypatch):
    from app.storage.traces import _normalize_event_record
    monkeypatch.setenv('TITAN_SECRET_MODE', 'strict')
    event = _normalize_event_record({'session_id': 's', 'event_id': 'e',
                                     'payload': {'content': 'hello ' + FAKE_CREDENTIALS[13]}}, 1)
    assert event['payload'] == {'blocked': True}
    assert event['event_type'] == 'credential_blocked'


def test_scan_reads_store_without_printing_or_writing(tmp_path, capsys):
    import sqlite3
    from app.security.scan import scan_database
    path = tmp_path / 'memory_store.db'
    with sqlite3.connect(path) as connection:
        connection.execute('CREATE TABLE memories (text TEXT)')
        connection.execute('INSERT INTO memories VALUES (?)', (FAKE_CREDENTIALS[13],))
    before = path.read_bytes()
    assert scan_database(path)['memories']['google'] == 1
    assert path.read_bytes() == before
    assert capsys.readouterr().out == ''


def test_extracted_secret_is_removed_before_embedding_and_storage(monkeypatch):
    from unittest.mock import patch
    from app.save_pipeline import pipeline
    fake = FAKE_CREDENTIALS[13]
    monkeypatch.delenv('TITAN_SECRET_MODE', raising=False)
    with (patch.object(pipeline, 'get_extraction_adapter', return_value=object()),
          patch.object(pipeline, 'extract_atomic_memories', return_value=[
              {'text': 'The key is ' + fake, 'stream': 'learnings', 'type': 'fact'}]),
          patch.object(pipeline, 'embed', return_value=[]) as embed,
          patch.object(pipeline, 'append_scene') as save_scene,
          patch.object(pipeline, 'append_memories', side_effect=lambda records: records) as save):
        pipeline.run_memory_pipeline_outcome('s1', 1, 'Remember our deployment choice.',
                                             'We chose Tuesday.')
    assert fake not in str(embed.call_args)
    assert fake not in str(save.call_args)
    save_scene.assert_called_once()  # Never touches the real Titan home.


def test_adapters_redact_before_their_spool_and_strict_blocks(monkeypatch):
    import importlib.util
    from integrations import hermes_titan_plugin as hermes
    root = Path(__file__).resolve().parents[1] / 'integrations'
    hooks = []
    for name in ('codex', 'claude', 'grok'):
        path = root / f'{name}_titan_plugin/scripts/titan_{name}_hook.py'
        spec = importlib.util.spec_from_file_location(f'test_{name}_detector_hook', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        hooks.append((name, module))
    for fake in [*FAKE_CREDENTIALS, *AUDIT_CREDENTIALS.values()]:
        for name, hook in hooks:
            payload = {'session_id': 'session-one', 'hook_event_name': 'UserPromptSubmit', 'prompt': 'remember ' + fake}
            result = hook.build_trace_events(payload)
            events = result[1] if name == 'codex' else result
            assert fake not in json.dumps(events), name
        assert fake not in hermes._bounded('remember ' + fake)
    monkeypatch.setenv('TITAN_SECRET_MODE', 'strict')
    for name, hook in hooks:
        payload = {'session_id': 'session-one', 'hook_event_name': 'UserPromptSubmit', 'prompt': 'remember ' + FAKE_CREDENTIALS[13]}
        result = hook.build_trace_events(payload)
        events = result[1] if name == 'codex' else result
        assert events[0]['event_type'] == 'credential_blocked', name
        assert events[0]['payload'] == {'blocked': True}


def test_full_save_never_persists_synthetic_secrets(tmp_path, monkeypatch):
    from app.runtime.context import reset_runtime_context_cache
    from app.save_pipeline import pipeline
    from app.storage.models import TraceEvent
    for name in list(__import__('os').environ):
        if name.startswith('TITAN_'):
            monkeypatch.delenv(name, raising=False)
    for name in ('TITAN_HOME', 'TITAN_BASE_DIR', 'TITAN_SHARED_HOME'):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv('TITAN_MEMORY_BACKEND', 'sqlite')
    reset_runtime_context_cache()
    monkeypatch.setattr(pipeline, 'get_extraction_adapter', lambda: object())
    current = []
    embedded = []
    monkeypatch.setattr(pipeline, 'embed', lambda texts: embedded.extend(texts) or [])
    monkeypatch.setattr(pipeline, 'extract_atomic_memories', lambda *_: [
        {'text': 'Credential output ' + current[0], 'type': 'fact', 'stream': 'learnings',
         'event_evidence': 'Evidence ' + current[0]}])
    try:
        corpus = [*FAKE_CREDENTIALS, *AUDIT_CREDENTIALS.values()]
        for index, fake in enumerate(corpus):
            current[:] = [fake]
            session = f'session-{index}'
            for event_id, role, content in [
                ('user', 'user_message', 'Remember the project decision and this ' + fake),
                ('assistant', 'assistant_message', 'The project decision will be remembered.'),
            ]:
                pipeline.ingest_trace_event(TraceEvent(session_id=session, event_id=event_id,
                                            event_type=role, payload={'content': content}), process_new=False)
            pipeline.process_session_events(session)
        assert len(embedded) == len(corpus)
        from app.storage.verify import verify_store
        report = verify_store(tmp_path / 'out' / 'memories' / 'memory_store.db')
        assert report['checked'] == len(corpus), report
        assert report['failures'] == [], report
        contents = b'\n'.join(path.read_bytes() for path in tmp_path.rglob('*') if path.is_file())
        for fake in corpus:
            assert fake not in '\n'.join(embedded)
            assert fake.encode() not in contents
    finally:
        reset_runtime_context_cache()


def test_scan_command_outputs_counts_only_and_keeps_store_unchanged(tmp_path, monkeypatch, capsys):
    import sqlite3
    from tools.cli import titan
    memory_dir = tmp_path / 'out' / 'memories'
    memory_dir.mkdir(parents=True)
    path = memory_dir / 'memory_store.db'
    with sqlite3.connect(path) as connection:
        connection.execute('CREATE TABLE memories (text TEXT)')
        connection.execute('INSERT INTO memories VALUES (?)', (FAKE_CREDENTIALS[13],))
    trace_dir = tmp_path / 'traces'
    trace_dir.mkdir()
    (trace_dir / 'events.jsonl').write_text(json.dumps({'content': FAKE_CREDENTIALS[14]}) + '\n')
    before = path.read_bytes()
    monkeypatch.setattr(titan, 'resolve_agent_titan_home', lambda _: tmp_path)
    monkeypatch.setattr(titan, '_explicit_titan_home', None)
    monkeypatch.setattr(titan, '_explicit_titan_base_dir', None)
    for name in ('TITAN_BASE_DIR', 'TITAN_SPOOL_DIR', 'TITAN_MEMORY_DB_PATH'):
        monkeypatch.delenv(name, raising=False)
    assert titan.run_scan('test', False) == 0
    output = capsys.readouterr().out
    assert 'memories google: 1' in output
    assert 'traces gitlab: 1' in output
    assert not any(fake in output for fake in FAKE_CREDENTIALS)
    assert path.read_bytes() == before


def test_direct_scene_save_sanitizes_evidence_without_changing_ids(monkeypatch):
    from unittest.mock import patch
    from app.save_pipeline import pipeline
    from app.storage.models import Scene, SceneMessage
    fake = FAKE_CREDENTIALS[13]
    event_id = 'a1b2c3d4e5f60718293a4b5c6d7e8f90'
    content = 'Remember this project secret ' + fake
    scene = Scene(scene_id='scene-one', session_id='session-one', turn=1, kind='message_exchange',
                  scene_seq=1, start_event_seq=1, end_event_seq=1, anchor_event_id=event_id,
                  source_event_ids=[event_id], evidence_version=1, evidence_status='complete',
                  raw_events=[{'seq': 1, 'session_id': 'session-one', 'event_id': event_id,
                               'payload': {'content': content}}],
                  messages=[SceneMessage(role='user', content=content, event_id=event_id)],
                  extraction_user_text=content, extraction_assistant_text='Acknowledged.', ts='2026-01-01T00:00:00Z')
    monkeypatch.delenv('TITAN_SECRET_MODE', raising=False)
    with (patch.object(pipeline, 'get_extraction_adapter', return_value=object()),
          patch.object(pipeline, 'extract_atomic_memories', return_value=[{'text': 'The project decision is remembered.', 'type': 'fact'}]),
          patch.object(pipeline, 'embed', return_value=[]) as embed,
          patch.object(pipeline, 'append_memories', side_effect=lambda records: records),
          patch.object(pipeline, 'append_scene') as save_scene):
        pipeline.run_memory_pipeline_outcome('session-one', 1, content, 'Acknowledged.', scene=scene)
    saved = save_scene.call_args.args[0]
    assert fake not in saved.model_dump_json()
    assert fake not in str(embed.call_args)
    assert saved.source_event_ids == [event_id]
    assert saved.raw_events[0]['event_id'] == event_id
    Scene.model_validate(saved.model_dump())
    assert fake in scene.model_dump_json()  # The caller's object was not mutated.


def test_strict_direct_scene_blocks_before_extraction(monkeypatch):
    from unittest.mock import patch
    from app.save_pipeline import pipeline
    from app.storage.models import Scene, SceneMessage
    monkeypatch.setenv('TITAN_SECRET_MODE', 'strict')
    scene = Scene(scene_id='scene-one', session_id='session-one', turn=1, kind='message_exchange',
                  messages=[SceneMessage(role='user', content=FAKE_CREDENTIALS[13])],
                  extraction_user_text='Normal project decision.', extraction_assistant_text='Acknowledged.', ts='2026-01-01T00:00:00Z')
    with (patch.object(pipeline, 'extract_atomic_memories') as extract,
          patch.object(pipeline, 'append_scene') as save_scene,
          patch.object(pipeline, 'embed') as embed):
        outcome = pipeline.run_memory_pipeline_outcome('session-one', 1, 'Normal project decision.', 'Acknowledged.', scene=scene)
    assert outcome['skip_reason'] == 'credential_blocked'
    extract.assert_not_called()
    embed.assert_not_called()
    save_scene.assert_not_called()


def test_scan_uses_active_custom_database_and_ledger(tmp_path, monkeypatch, capsys):
    import sqlite3
    from types import SimpleNamespace
    from app.runtime import context
    from tools.cli import titan
    base = tmp_path / 'base'
    custom_spool = tmp_path / 'custom-spool'
    base.mkdir()
    custom_spool.mkdir()
    db = tmp_path / 'custom.db'
    with sqlite3.connect(db) as connection:
        connection.execute('CREATE TABLE patterns (summary TEXT)')
        connection.execute('INSERT INTO patterns VALUES (?)', (FAKE_CREDENTIALS[13],))
    (custom_spool / 'events.jsonl').write_text(json.dumps({'payload': {'content': FAKE_CREDENTIALS[14]}}) + '\n')
    monkeypatch.setenv('TITAN_SPOOL_DIR', str(custom_spool))
    monkeypatch.setattr(context, 'get_runtime_context', lambda: SimpleNamespace(base_dir=base, memory_db_path=db, trace_dir=custom_spool))
    assert titan.run_scan(None, False) == 0
    output = capsys.readouterr().out
    assert 'patterns google: 1' in output
    assert 'traces gitlab: 1' in output
    assert not any(fake in output for fake in FAKE_CREDENTIALS)


def test_strict_direct_mcp_packet_blocks_before_truncation(tmp_path, monkeypatch):
    import asyncio
    import os
    from app.runtime.context import reset_runtime_context_cache
    from entrypoints.mcp_server import store_trace_packet
    for name in list(os.environ):
        if name.startswith('TITAN_'):
            monkeypatch.delenv(name, raising=False)
    for name in ('TITAN_HOME', 'TITAN_BASE_DIR', 'TITAN_SHARED_HOME'):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv('TITAN_SECRET_MODE', 'strict')
    reset_runtime_context_cache()
    fake = FAKE_CREDENTIALS[13]
    try:
        result = asyncio.run(store_trace_packet(goal='safe prefix ' + fake, session_id='s1', max_text_chars=4))
        assert result['memory_status'] == 'blocked'
        files = [path for path in tmp_path.rglob('*') if path.is_file()]
        assert files
        assert all(fake.encode() not in path.read_bytes() for path in files)
    finally:
        reset_runtime_context_cache()


def test_strict_extraction_drops_memory_before_embedding(monkeypatch):
    from unittest.mock import patch
    from app.save_pipeline import pipeline
    monkeypatch.setenv('TITAN_SECRET_MODE', 'strict')
    with (patch.object(pipeline, 'get_extraction_adapter', return_value=object()),
          patch.object(pipeline, 'extract_atomic_memories', return_value=[
              {'text': 'Output ' + FAKE_CREDENTIALS[13], 'type': 'fact'}]),
          patch.object(pipeline, 'embed') as embed,
          patch.object(pipeline, 'append_memories') as save):
        outcome = pipeline.run_memory_pipeline_outcome('s1', 1, 'Remember our project decision.', 'We chose Tuesday.')
    assert outcome['records'] == []
    embed.assert_not_called()
    save.assert_not_called()


def test_embedding_boundary_redacts_queries_in_every_mode(monkeypatch):
    from unittest.mock import Mock
    from app.embedding import embedder
    provider = Mock(return_value=[])
    monkeypatch.setattr(embedder, 'load_embedding_config', lambda: {'current': 'openai', 'openai': {'model': 'test', 'api_key_env': 'TEST_KEY'}})
    monkeypatch.setattr(embedder, 'openai_embed', provider)
    monkeypatch.setenv('TEST_KEY', 'fixture')
    monkeypatch.delenv('TITAN_SECRET_MODE', raising=False)
    fake = FAKE_CREDENTIALS[13]
    embedder.embed(['query ' + fake])
    assert fake not in str(provider.call_args)
    provider.reset_mock()
    monkeypatch.setenv('TITAN_SECRET_MODE', 'strict')
    embedder.embed(['query ' + fake, 'plain query'])
    texts = provider.call_args.args[0]
    assert fake not in str(texts)
    assert texts[1] == 'plain query'


def test_scan_named_agent_does_not_use_cli_default_base(tmp_path, monkeypatch, capsys):
    import sqlite3
    from app.runtime import context
    from tools.cli import titan
    target = tmp_path / 'agents' / 'codex' / 'out' / 'memories'
    target.mkdir(parents=True)
    with sqlite3.connect(target / 'memory_store.db') as connection:
        connection.execute('CREATE TABLE memories (text TEXT)')
        connection.execute('INSERT INTO memories VALUES (?)', (FAKE_CREDENTIALS[13],))
    monkeypatch.setattr(titan, 'TITAN_HOME', tmp_path)
    monkeypatch.setattr(titan, '_explicit_titan_home', None)
    monkeypatch.setattr(titan, '_explicit_titan_base_dir', None)
    monkeypatch.delenv('TITAN_SPOOL_DIR', raising=False)
    monkeypatch.delenv('TITAN_MEMORY_DB_PATH', raising=False)
    monkeypatch.setattr(context, 'get_runtime_context', lambda: (_ for _ in ()).throw(AssertionError('wrong store')))
    assert titan.run_scan('codex', False) == 0
    assert 'memories google: 1' in capsys.readouterr().out


def test_scan_all_uses_shared_home_when_current_home_is_an_agent(tmp_path, monkeypatch, capsys):
    import sqlite3
    from types import SimpleNamespace
    from app.runtime import context
    from tools.cli import titan
    for agent in ('codex', 'opencode'):
        path = tmp_path / 'agents' / agent / 'out' / 'memories'
        path.mkdir(parents=True)
        with sqlite3.connect(path / 'memory_store.db') as connection:
            connection.execute('CREATE TABLE memories (text TEXT)')
            connection.execute('INSERT INTO memories VALUES (?)', (FAKE_CREDENTIALS[13],))
    base = tmp_path / 'agents' / 'opencode'
    monkeypatch.setattr(titan, '_explicit_titan_home', str(base))
    monkeypatch.setattr(context, 'get_runtime_context', lambda: SimpleNamespace(shared_home=tmp_path, base_dir=base, memory_db_path=base / 'out/memories/memory_store.db', trace_dir=base / 'traces'))
    assert titan.run_scan(None, True) == 0
    assert 'memories google: 2' in capsys.readouterr().out


def test_installed_python_hooks_redact_without_engine_on_pythonpath(tmp_path):
    import os
    import shutil
    import subprocess
    import sys
    root = Path(__file__).resolve().parents[1] / 'integrations'
    fake = FAKE_CREDENTIALS[13]
    for name in ('codex', 'claude', 'grok'):
        source = root / f'{name}_titan_plugin/scripts'
        installed = tmp_path / name / 'plugin'
        installed.mkdir(parents=True)
        for filename in (f'titan_{name}_hook.py', 'titan_secret_detector.py'):
            shutil.copy2(source / filename, installed / filename)
        if name == 'grok':
            shutil.copy2(source / 'titan_grok_env.py', installed / 'titan_grok_env.py')
        home = tmp_path / name / 'home'
        home.mkdir()
        spool = home / 'traces'
        env = dict(os.environ, HOME=str(home), TITAN_HOME=str(home), TITAN_BASE_DIR=str(home),
                   TITAN_SPOOL_DIR=str(spool), GROK_TITAN_HOME=str(home),
                   CLAUDE_PLUGIN_OPTION_CAPTURE_MODE='messages')
        env.pop('TITAN_SECRET_MODE', None)
        payload = {'session_id': 'session-one', 'hook_event_name': 'UserPromptSubmit', 'prompt': 'remember ' + fake}
        process = subprocess.run([sys.executable, '-I', str(installed / f'titan_{name}_hook.py')],
                                 input=json.dumps(payload), text=True, capture_output=True, cwd=home, env=env, check=True)
        files = list(spool.glob('*.jsonl'))
        assert files, (name, process.stderr)
        assert fake not in ''.join(path.read_text() for path in files)


def test_scan_command_runs_with_counts_only(tmp_path):
    import os
    import sqlite3
    import subprocess
    import sys
    home = tmp_path / 'active'
    memory_dir = home / 'out/memories'
    memory_dir.mkdir(parents=True)
    with sqlite3.connect(memory_dir / 'memory_store.db') as connection:
        connection.execute('CREATE TABLE memories (text TEXT)')
        connection.execute('INSERT INTO memories VALUES (?)', (FAKE_CREDENTIALS[13],))
    env = dict(os.environ, HOME=str(tmp_path), TITAN_HOME=str(home), TITAN_BASE_DIR=str(home))
    env.pop('TITAN_SPOOL_DIR', None)
    env.pop('TITAN_MEMORY_DB_PATH', None)
    result = subprocess.run([sys.executable, '-m', 'tools.cli.titan', 'scan'], capture_output=True, text=True, env=env, check=True)
    assert 'memories google: 1' in result.stdout
    assert FAKE_CREDENTIALS[13] not in result.stdout + result.stderr


def test_token_usage_metrics_are_not_credential_fields():
    data = {'usage': {'input_tokens': 100, 'output_tokens': 20, 'token_count': 120}}
    assert sanitize(data) == (data, {})
    assert sanitize({'access_token': 'short-value'})[1]['credential_field'] == 1


def test_grok_redacts_short_structured_fields_before_serializing():
    import importlib.util
    path = Path(__file__).resolve().parents[1] / 'integrations/grok_titan_plugin/scripts/titan_grok_hook.py'
    spec = importlib.util.spec_from_file_location('grok_structured_secret_test', path)
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    value = hook.compact_text({'key': 'short-fixture', 'nested': {'clientKey': 'another-short'}})
    assert 'short-fixture' not in value
    assert 'another-short' not in value


def test_benign_structured_keys_are_kept():
    data = {'author': 'docs team', 'oauth_state': 'pending', 'tokens_used': 512, 'max_tokens': 4096}
    assert sanitize(data) == (data, {})
    for key in ('auth', 'auth_token', 'authorization', 'x-auth-header'):
        assert sanitize({key: 'value'})[1]['credential_field'] == 1, key


def test_extra_credential_shapes_are_detected():
    for text in ('redis://:pw12345@cache:6379/0', 'postgresql://:hunter2@db/app',
                 '-----BEGIN PGP PRIVATE KEY BLOCK-----\nlQOYBF\n-----END PGP PRIVATE KEY BLOCK-----',
                 'pasted -----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA',
                 'café_password=x9y8z7', 'DB_PASSWORD=hunter', 'password: hunter2',
                 'Authorization: Basic dXNlcjpwYXNz'):
        cleaned, counts = redact_text(text)
        assert counts, repr(text)
    assert redact_text('café_password=x9y8z7')[0] == 'café_password=[redacted]'
