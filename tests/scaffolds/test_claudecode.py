import json
import subprocess
import sys

import pytest

import ingest.scaffolds.claudecode as claudecode
from ingest.scaffolds.claudecode import run_claudecode, transcript_usage


def _assistant(input_tokens=0, cache_read=0, cache_creation=0, output=0, message_id=None):
    message = {'usage': {'input_tokens': input_tokens, 'cache_read_input_tokens': cache_read,
                         'cache_creation_input_tokens': cache_creation, 'output_tokens': output}}
    if message_id:
        message['id'] = message_id
    return {'type': 'assistant', 'message': message}


def test_claudecode_usage_comes_from_the_result_event():
    events = [
        {'type': 'system', 'subtype': 'init'},
        _assistant(input_tokens=2, cache_read=23164, cache_creation=7649, output=4, message_id='m1'),
        _assistant(input_tokens=100, cache_read=30000, output=50, message_id='m2'),
        {'type': 'result', 'subtype': 'success', 'total_cost_usd': 0.177,
         'usage': {'input_tokens': 102, 'cache_read_input_tokens': 53164, 'cache_creation_input_tokens': 7649,
                   'output_tokens': 54, 'output_tokens_details': {'thinking_tokens': 7}}},
    ]
    usage = transcript_usage(events)
    # "input" includes both cache legs (Anthropic bills them); cached = cache reads only
    assert usage['input_tokens'] == 2 + 23164 + 7649 + 100 + 30000
    assert usage['cached_input_tokens'] == 23164 + 30000
    assert usage['output_tokens'] == 54
    assert usage['reasoning_output_tokens'] == 7
    assert list(usage) == ['input_tokens', 'cached_input_tokens', 'output_tokens', 'reasoning_output_tokens']


def test_claudecode_usage_falls_back_to_result_usage():
    events = [{'type': 'result', 'subtype': 'success', 'total_cost_usd': 0.01,
               'usage': {'input_tokens': 5, 'cache_read_input_tokens': 200,
                         'cache_creation_input_tokens': 30, 'output_tokens': 9}}]
    usage = transcript_usage(events)
    assert usage['input_tokens'] == 235
    assert usage['cached_input_tokens'] == 200
    assert usage['output_tokens'] == 9

    assert transcript_usage([])['input_tokens'] == 0


def test_claudecode_usage_counts_each_call_once_and_sums_resumed_processes():
    """One call is several assistant events with one message id, each reporting 0 output on an OpenAI-compatible server.
    A resumed session has a result event per process; calls after the last one (a killed process) count once each."""
    events = [
        _assistant(input_tokens=1000, message_id='m1'), _assistant(input_tokens=1000, message_id='m1'),
        _assistant(input_tokens=1200, message_id='m2'),
        {'type': 'result', 'subtype': 'success', 'total_cost_usd': 0.5, 'usage': {'input_tokens': 2200, 'output_tokens': 70}},
        _assistant(input_tokens=1500, message_id='m3'), _assistant(input_tokens=1500, message_id='m3'),
        {'type': 'result', 'subtype': 'success', 'total_cost_usd': 0.25, 'usage': {'input_tokens': 1500, 'output_tokens': 30}},
        _assistant(input_tokens=1700, message_id='m4'), _assistant(input_tokens=1700, message_id='m4'),
    ]
    usage = transcript_usage(events)
    assert usage['input_tokens'] == 2200 + 1500 + 1700
    assert usage['output_tokens'] == 70 + 30
    killed = transcript_usage(events[:3])   # no result event at all
    assert killed['input_tokens'] == 2200 and killed['output_tokens'] == 0


def test_run_claudecode_cmd_and_env(monkeypatch, tmp_path):
    prompt = tmp_path / 'prompt.md'
    prompt.write_text('# builder prompt')
    ws = tmp_path / 'workspace_aabbccddee11'
    ws.mkdir()
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.delenv('CLAUDE_EXTRA_ARGS', raising=False)
    monkeypatch.setattr(claudecode, 'claude_binary', lambda: '/opt/claude/claude')
    captured = {}

    def fake_stream(cmd, workspace_dir, env, log_path, timeout, hint):
        captured.update(cmd=cmd, env=env)
        return [{'type': 'result', 'subtype': 'success', 'total_cost_usd': 0.0, 'usage': {}}], 0, 2.0

    monkeypatch.setattr(claudecode, 'stream_agent_process', fake_stream)
    result = run_claudecode(instruction='do it', workspace_dir=str(ws), model='glm-5.3-flash',
                            log_path=str(tmp_path / 'log.jsonl'), timeout=60, bash_timeout_ms=120000,
                            system_prompt_path=prompt)

    claude_md = (ws / 'CLAUDE.md').read_text()  # claude's memory file, not AGENTS.md
    assert claude_md.startswith('# builder prompt') and 'TaskOutput' in claude_md
    assert not (ws / 'AGENTS.md').exists()
    assert (ws / 'TASK.md').read_text() == 'do it'
    cmd = captured['cmd']
    assert cmd[0] == '/opt/claude/claude'
    for flag in ('--print', '--verbose', '--dangerously-skip-permissions'):
        assert flag in cmd
    assert cmd[cmd.index('--output-format') + 1] == 'stream-json'
    assert cmd[cmd.index('--disallowedTools') + 1] == 'WebSearch'
    assert cmd[cmd.index('--settings') + 1] == str(ws / '.agent_home' / 'claude' / 'settings.json')
    hook = json.loads((ws / '.agent_home' / 'claude' / 'settings.json').read_text())['hooks']['PreToolUse'][0]
    assert not (ws / '.claude').exists()  # a repo's own .claude/ must never be touched
    assert hook['matcher'] == 'Bash' and hook['hooks'][0]['command'].endswith('guard_bash.py')
    assert cmd[cmd.index('--model') + 1] == 'glm-5.3-flash'
    env = captured['env']
    assert env['IS_SANDBOX'] == '1'
    assert env['CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC'] == '1'
    assert env['BASH_DEFAULT_TIMEOUT_MS'] == '120000'
    assert env['BASH_MAX_TIMEOUT_MS'] == '120000'  # else the agent's own longer requests get capped
    assert env['CLAUDE_BASH_MAINTAIN_PROJECT_WORKING_DIR'] == '1'  # a cd would otherwise void the endpoint's prefix cache
    assert 'does not carry over' in claude_md
    assert env['ANTHROPIC_DEFAULT_HAIKU_MODEL'] == 'glm-5.3-flash'
    assert env['ANTHROPIC_SMALL_FAST_MODEL'] == 'glm-5.3-flash'
    assert env['INGEST_CLAUDE_BIN'] == '/opt/claude/claude'
    assert 'CODEX_HOME' not in env  # codex auth never rides into a claudecode container
    assert result.return_code == 0


def test_run_claudecode_extra_args(monkeypatch, tmp_path):
    ws = tmp_path / 'workspace_aabbccddee22'
    ws.mkdir()
    monkeypatch.setenv('CLAUDE_EXTRA_ARGS', json.dumps(['--max-turns', '80']))
    monkeypatch.setattr(claudecode, 'claude_binary', lambda: 'claude')
    captured = {}

    def fake_stream(cmd, workspace_dir, env, log_path, timeout, hint):
        captured['cmd'] = cmd
        return [], 1, 1.0

    monkeypatch.setattr(claudecode, 'stream_agent_process', fake_stream)
    run_claudecode(instruction='x', workspace_dir=str(ws), model='', log_path=str(tmp_path / 'l.jsonl'),
                   timeout=60, bash_timeout_ms=1000)
    cmd = captured['cmd']
    assert cmd[cmd.index('--max-turns') + 1] == '80'
    assert '--model' not in cmd
    assert cmd[-1] != '--max-turns'  # prompt (after --) stays last


def test_claudecode_agent_gets_the_endpoint_and_no_other_credentials(monkeypatch, tmp_path):
    monkeypatch.setenv('ANTHROPIC_BASE_URL', 'http://model.invalid')
    monkeypatch.setenv('ANTHROPIC_AUTH_TOKEN', 'sk-cc')
    monkeypatch.setenv('OPENAI_API_KEY', 'sk-openai')
    monkeypatch.delenv('CLAUDE_EXTRA_ARGS', raising=False)
    monkeypatch.setattr(claudecode, 'claude_binary', lambda: 'claude')
    captured = {}

    def fake_stream(cmd, workspace_dir, env, *args):
        captured.update(env=env)
        return [], 0, 0.1

    monkeypatch.setattr(claudecode, 'stream_agent_process', fake_stream)
    run_claudecode('Reply OK', str(tmp_path), 'test-model', str(tmp_path / 'log'), 60, 1000)
    env = captured['env']
    assert env['ANTHROPIC_BASE_URL'] == 'http://model.invalid' and env['ANTHROPIC_AUTH_TOKEN'] == 'sk-cc'
    assert 'OPENAI_API_KEY' not in env


@pytest.mark.parametrize('effort', [None, 'low', 'high', 'max'])
def test_claudecode_effort_forwarding(monkeypatch, tmp_path, effort):
    monkeypatch.setenv('CLAUDE_CODE_EFFORT_LEVEL', 'medium')
    monkeypatch.setenv('CLAUDE_EXTRA_ARGS', '["--max-turns", "1"]')
    monkeypatch.setattr(claudecode, 'claude_binary', lambda: 'claude')
    captured = {}

    def fake_stream(cmd, workspace_dir, env, *args):
        captured.update(cmd=cmd, env=env)
        return [], 0, 0.1

    monkeypatch.setattr(claudecode, 'stream_agent_process', fake_stream)
    run_claudecode('Reply OK', str(tmp_path), 'glm-5.3-flash', str(tmp_path / 'log'),
                   60, 1000, reasoning_effort=effort)
    cmd, env = captured['cmd'], captured['env']
    if effort is None:
        assert '--effort' not in cmd
        assert env['CLAUDE_CODE_EFFORT_LEVEL'] == 'medium'
    else:
        assert cmd[cmd.index('--effort') + 1] == effort
        assert cmd.index('--effort') < cmd.index('--')
        assert env['CLAUDE_CODE_EFFORT_LEVEL'] == effort


@pytest.mark.parametrize('effort', ['medium', 'xhigh', 'invalid', ''])
def test_glm_rejects_unsupported_effort_before_launch(monkeypatch, tmp_path, effort):
    def unexpected(*args, **kwargs):
        pytest.fail('Invalid effort must not launch a process')
    monkeypatch.setattr(claudecode, 'stream_agent_process', unexpected)
    with pytest.raises(ValueError, match='low, high, max'):
        run_claudecode('x', str(tmp_path), 'glm-5.3-flash', str(tmp_path / 'log'),
                       60, 1000, reasoning_effort=effort)
    assert not (tmp_path / 'TASK.md').exists()


@pytest.mark.parametrize('effort', ['low', 'medium', 'high', 'xhigh', 'max', None])
def test_other_claude_models_allow_claude_effort_levels(effort):
    claudecode._validate_reasoning_effort('claude-opus-4-6', effort)


def _guard(tmp_path, tool_input):
    claudecode._write_claude_hooks(str(tmp_path))
    proc = subprocess.run([sys.executable, str(tmp_path / '.agent_home' / 'claude' / 'guard_bash.py')],
                          input=json.dumps({'tool_name': 'Bash', 'tool_input': tool_input}),
                          capture_output=True, text=True)
    return proc.returncode, proc.stderr


def test_bash_guard_blocks_background_and_sleep_polling(tmp_path):
    blocked = [
        {'command': 'docker build -t ingest-chain-build:x - < Dockerfile', 'run_in_background': True},
        {'command': 'sleep 1800; tail -3 /tmp/build2.log'},
        {'command': 'cd /testbed && sleep 120; wc -l /tmp/log'},
        {'command': 'timeout 3000 docker build . ; sleep 900'},  # long sleep anywhere
    ]
    for tool_input in blocked:
        rc, err = _guard(tmp_path, tool_input)
        assert rc == 2 and ('TaskOutput' in err or 'foreground' in err), tool_input


def test_bash_guard_allows_normal_commands(tmp_path):
    allowed = [
        {'command': 'docker build --platform=linux/x86_64 -t ingest-chain-build:x - < Dockerfile'},
        {'command': 'for i in 1 2 3; do curl -fsS https://x && break; sleep 5; done'},  # short retry backoff
        {'command': 'docker run --rm ingest-chain-build:x bash /testbed/run_tests.sh'},
    ]
    for tool_input in allowed:
        rc, err = _guard(tmp_path, tool_input)
        assert rc == 0 and err == '', tool_input


def test_deepseek_keeps_its_thinking_and_a_session_resumes(monkeypatch, tmp_path):
    monkeypatch.setenv('CLAUDE_CODE_EFFORT_LEVEL', 'high')   # an inherited level would switch DeepSeek's thinking off too
    monkeypatch.delenv('CLAUDE_EXTRA_ARGS', raising=False)
    monkeypatch.setattr(claudecode, 'claude_binary', lambda: 'claude')
    captured = {}

    def fake_stream(cmd, workspace_dir, env, *args):
        captured.update(cmd=cmd, env=env)
        return [], 0, 0.1

    monkeypatch.setattr(claudecode, 'stream_agent_process', fake_stream)
    run_claudecode('Reply OK', str(tmp_path), 'DeepSeek-V4.1-Flash-1017', str(tmp_path / 'log'), 60, 1000,
                   reasoning_effort='high', resume_session='00000000-0000-4000-8000-000000000001')
    cmd, env = captured['cmd'], captured['env']
    assert '--effort' not in cmd and 'CLAUDE_CODE_EFFORT_LEVEL' not in env   # --effort drops DeepSeek's thinking
    assert cmd[cmd.index('--resume') + 1] == '00000000-0000-4000-8000-000000000001' and cmd.index('--resume') < cmd.index('--')
    assert env['DISABLE_AUTOUPDATER'] == '1'


def test_a_claude_session_id_comes_from_its_init_event(tmp_path):
    from ingest.chain.extract import session_from_log
    log = tmp_path / 'run.jsonl'
    log.write_text(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 's-123', 'model': 'm'}) + '\n'
                   + json.dumps({'type': 'assistant', 'session_id': 's-123', 'message': {}}) + '\n')
    assert session_from_log(log) == 's-123'
