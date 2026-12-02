import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys

import pytest

from ingest.chain.cli import register_chain
from ingest.scaffolds.runner import Endpoint

ENDPOINT = ['--base-url', 'http://127.0.0.1:8000/v1/', '--model', 'test-model']


def parse(*argv):
    parser = argparse.ArgumentParser()
    register_chain(parser.add_subparsers())
    return parser.parse_args(['chain', *argv])


def test_the_agent_settings_come_from_the_command_line(monkeypatch, capsys):
    monkeypatch.setenv('INGEST_API_KEY', 'sk-from-env')
    args = parse('extract', *ENDPOINT, '--concurrency', '2', '--effort', 'high', '--timeout', '1800', '--check-config')
    assert args.func(args) == 0
    assert json.loads(capsys.readouterr().out) == {'base_url': 'http://127.0.0.1:8000/v1', 'api_key': 'set', 'scaffold': 'codex',
                                                    'model': 'test-model', 'concurrency': 2, 'effort': 'high', 'timeout': 1800}


@pytest.mark.parametrize('extra', [['--timeout', '0'], ['--concurrency', '0'], ['--effort', 'guess'], ['--scaffold', 'other']])
def test_invalid_settings_are_rejected(extra):
    with pytest.raises(SystemExit):
        parse('extract', *ENDPOINT, *extra)


def test_a_missing_key_stops_the_stage_before_any_work(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv('INGEST_API_KEY', raising=False)
    monkeypatch.setattr('ingest.chain.stages.run_stages', lambda *a, **k: pytest.fail('must not start a stage'))
    root = tmp_path / 'data'
    args = parse('match', *ENDPOINT, '--root', str(root))
    assert args.func(args) == 2 and not root.exists()
    assert 'INGEST_API_KEY' in capsys.readouterr().err


def test_check_config_makes_no_agent_call_or_database_and_never_prints_the_key(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr('ingest.chain.stages.run_stages', lambda *a, **k: pytest.fail('must not start a stage'))
    monkeypatch.setattr('ingest.chain.synthesis.run_synth', lambda *a, **k: pytest.fail('must not start synth'))
    root = tmp_path / 'data'
    for command, extra in (('extract', []), ('match', []), ('build', []), ('synth', ['--batch', 'b1'])):
        args = parse(command, *ENDPOINT, '--api-key', 'sk-on-the-command-line', '--root', str(root), *extra, '--check-config')
        assert args.func(args) == 0 and not root.exists()
        out = capsys.readouterr().out
        assert json.loads(out)['model'] == 'test-model' and 'sk-on-the-command-line' not in out


def test_parallel_endpoints_are_isolated_in_child_processes(tmp_path, monkeypatch):
    from ingest.chain.extract import run_extraction_agent

    binary = tmp_path / 'bin'
    binary.mkdir()
    fake = binary / 'codex'
    fake.write_text(f'#!{sys.executable}\n' + '''import json,os,sys
from pathlib import Path
workspace=Path(sys.argv[sys.argv.index('--cd')+1])
(workspace/'observed.json').write_text(json.dumps({k:os.environ.get(k) for k in ('CODEX_HOME','CODEX_BASE_URL','OPENAI_API_KEY')}))
(workspace/'argv.json').write_text(json.dumps(sys.argv))
print(json.dumps({'type':'turn.completed','usage':{'input_tokens':12,'cached_input_tokens':4,'output_tokens':3}}))
''')
    fake.chmod(0o755)
    monkeypatch.setenv('PATH', str(binary) + os.pathsep + os.environ['PATH'])
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))   # an endpoint keeps its CODEX_HOME in ~/.codex-ingest
    monkeypatch.setenv('INGEST_AGENT_CONTAINER', '0')
    from ingest.chain import extract
    monkeypatch.setitem(extract.HOST_AGENT, 'INGEST_AGENT_SANDBOX', 'off')   # the fake codex runs bare; bwrap is not on every test host
    monkeypatch.setenv('CODEX_HOME', 'parent-home')
    monkeypatch.setenv('CODEX_BASE_URL', 'https://unused.invalid')
    monkeypatch.setenv('OPENAI_API_KEY', 'fake-parent-key')
    codex_home = tmp_path / 'home' / '.codex-ingest'
    codex_home.mkdir(parents=True)
    (codex_home / 'config.toml').write_text('model_catalog_json = "~/.codex/catalog.json"\n')

    def run(name):
        workspace = tmp_path / name
        workspace.mkdir()
        endpoint = Endpoint(f'http://{name}.invalid/v1', f'key-{name}')
        result = run_extraction_agent('codex', endpoint, instruction='test', workspace_dir=str(workspace),
                                      model='test-model', log_path=str(workspace / 'log.jsonl'), timeout=10,
                                      bash_timeout_ms=1000, reasoning_effort='low')
        assert result.return_code == 0 and result.usage['input_tokens'] == 12
        argv = json.loads((workspace / 'argv.json').read_text())
        assert 'model_catalog_json=' + json.dumps(str(Path.home() / '.codex/catalog.json')) in argv
        return json.loads((workspace / 'observed.json').read_text())

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(run, ['one', 'two']))
    assert [r['CODEX_BASE_URL'] for r in outcomes] == ['http://one.invalid/v1', 'http://two.invalid/v1']
    assert [r['OPENAI_API_KEY'] for r in outcomes] == ['key-one', 'key-two']
    assert all(r['CODEX_HOME'] == str(codex_home) for r in outcomes)
    assert os.environ['CODEX_HOME'] == 'parent-home' and os.environ['OPENAI_API_KEY'] == 'fake-parent-key'


def test_catalog_expansion_preserves_explicit_overrides(tmp_path, monkeypatch):
    from ingest.chain.extract import _resolve_codex_catalog

    (tmp_path / 'config.toml').write_text('model_catalog_json="~/default.json"\n')
    monkeypatch.setenv('CODEX_HOME', str(tmp_path))
    monkeypatch.setenv('CODEX_EXTRA_CONFIG', json.dumps(['model_catalog_json="~/custom.json"', 'other=true']))
    _resolve_codex_catalog()
    overrides = json.loads(os.environ['CODEX_EXTRA_CONFIG'])
    assert 'other=true' in overrides
    assert overrides[-1] == 'model_catalog_json=' + json.dumps(str(Path.home() / 'custom.json'))
    absolute = ['model_catalog_json="/absolute/catalog.json"']
    monkeypatch.setenv('CODEX_EXTRA_CONFIG', json.dumps(absolute))
    _resolve_codex_catalog()
    assert json.loads(os.environ['CODEX_EXTRA_CONFIG']) == absolute
