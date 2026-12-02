import os
import sys
import time

import pytest

from ingest.scaffolds.codex import _extra_config_args
from ingest.scaffolds.codex import transcript_usage as codex_usage
from ingest.scaffolds.runner import (
    Endpoint,
    apply_env_overrides,
    run_agent,
    stream_agent_process,
    write_agent_files,
)


def test_run_agent_rejects_unknown_scaffold():
    with pytest.raises(ValueError, match='unknown scaffold'):
        run_agent('claude', instruction='x', workspace_dir='/tmp', model='m', log_path='/tmp/l.jsonl',
                  timeout=60, bash_timeout_ms=1000)


def test_codex_usage_adds_up_the_completed_turns():
    events = [
        {'type': 'thread.started', 'thread_id': 't1'},
        {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'hi'}},
        {'type': 'turn.completed', 'usage': {'input_tokens': 1200, 'cached_input_tokens': 800, 'output_tokens': 40}},
        {'type': 'turn.completed', 'usage': {'input_tokens': 300, 'output_tokens': 60}},
    ]
    usage = codex_usage(events)
    # cached_input_tokens is a subset of input_tokens — must not be double-counted.
    assert usage == {'input_tokens': 1500, 'cached_input_tokens': 800, 'output_tokens': 100, 'reasoning_output_tokens': 0}


def test_codex_usage_falls_back_to_cumulative_token_count():
    events = [
        {'id': '0', 'msg': {'type': 'token_count', 'info': {'total_token_usage': {'input_tokens': 100, 'output_tokens': 10}}}},
        {'id': '1', 'msg': {'type': 'token_count', 'info': {'total_token_usage': {'input_tokens': 900, 'cached_input_tokens': 600, 'output_tokens': 55}}}},
        {'id': '2', 'msg': {'type': 'task_complete'}},
    ]
    usage = codex_usage(events)
    # token_count events are cumulative — take the last, not the sum.
    assert usage['input_tokens'] == 900
    assert usage['cached_input_tokens'] == 600
    assert usage['output_tokens'] == 55


def test_write_agent_files_uses_the_callers_prompt(tmp_path):
    prompt = tmp_path / 'prompt.md'
    prompt.write_text('# Builder prompt')
    workspace = tmp_path / 'ws'
    workspace.mkdir()

    write_agent_files(str(workspace), prompt)

    assert (workspace / 'AGENTS.md').read_text() == '# Builder prompt'
    assert not (workspace / 'CLAUDE.md').exists()


def test_write_agent_files_without_a_prompt_writes_nothing(tmp_path):
    # a caller that passes no prompt gets a warning
    write_agent_files(str(tmp_path))

    assert not (tmp_path / 'AGENTS.md').exists()


def test_endpoint_env_overrides_for_codex():
    env = Endpoint('http://x:8080', 'sk-test').env_overrides()
    assert env['CODEX_BASE_URL'] == 'http://x:8080'
    assert env['CODEX_API_KEY_ENV'] == 'OPENAI_API_KEY'
    assert env['OPENAI_API_KEY'] == 'sk-test'
    assert env['CODEX_HOME'].endswith('/.codex-ingest')  # never the user's ~/.codex
    assert 'CODEX_EXTRA_CONFIG' not in env and 'CODEX_WIRE_API' not in env   # left as the caller exported them


def test_endpoint_env_overrides_for_claudecode():
    env = Endpoint('http://model.invalid', 'sk-cc', scaffold='claudecode').env_overrides()
    assert env['ANTHROPIC_BASE_URL'] == 'http://model.invalid'
    assert env['ANTHROPIC_AUTH_TOKEN'] == 'sk-cc' and env['ANTHROPIC_API_KEY'] == 'sk-cc'
    assert env['ANTHROPIC_MODEL'] is None  # --model flag rules; no ambient override
    assert 'CODEX_BASE_URL' not in env  # a claudecode endpoint never touches the codex knobs


def test_apply_env_overrides_creates_the_codex_home(tmp_path, monkeypatch):
    """The agent container mounts CODEX_HOME only when it exists; on a first run there is none."""
    home = tmp_path / '.codex-new'
    apply_env_overrides({'CODEX_HOME': str(home)})
    assert home.is_dir() and os.environ['CODEX_HOME'] == str(home)
    monkeypatch.delenv('CODEX_HOME', raising=False)


def test_apply_env_overrides(monkeypatch):
    monkeypatch.setenv('CODEX_BASE_URL', 'http://old')
    monkeypatch.setenv('OPENAI_API_KEY', 'sk-old')
    apply_env_overrides({'CODEX_BASE_URL': None, 'OPENAI_API_KEY': 'sk-new'})
    assert 'CODEX_BASE_URL' not in os.environ
    assert os.environ['OPENAI_API_KEY'] == 'sk-new'


def test_codex_extra_config_args(monkeypatch):
    monkeypatch.delenv('CODEX_EXTRA_CONFIG', raising=False)
    assert _extra_config_args() == []
    monkeypatch.setenv('CODEX_EXTRA_CONFIG', '["a=1", "b.c=true"]')
    assert _extra_config_args() == ['-c', 'a=1', '-c', 'b.c=true']


def test_agent_env_carries_proxy_settings(monkeypatch):
    """Behind an outbound proxy the model API is reached only through it, so the scaffold needs these."""
    from ingest.scaffolds.runner import build_agent_env

    monkeypatch.setenv('HTTPS_PROXY', 'http://proxy.invalid:3128')
    monkeypatch.setenv('https_proxy', 'http://proxy.invalid:3128')
    monkeypatch.setenv('NO_PROXY', 'localhost,models.invalid')
    monkeypatch.setenv('no_proxy', 'localhost,models.invalid')
    env = build_agent_env()
    assert env['HTTPS_PROXY'] == 'http://proxy.invalid:3128'
    assert env['https_proxy'] == 'http://proxy.invalid:3128'
    # NO_PROXY travels with the proxy variables
    assert 'models.invalid' in env['NO_PROXY']
    assert 'models.invalid' in env['no_proxy']


def test_agent_env_still_drops_unrelated_variables(monkeypatch):
    from ingest.scaffolds.runner import build_agent_env

    monkeypatch.setenv('CONDA_PREFIX', '/opt/conda')
    monkeypatch.setenv('LS_COLORS', 'x' * 2000)
    env = build_agent_env()
    assert 'CONDA_PREFIX' not in env and 'LS_COLORS' not in env


def test_agent_env_takes_model_credentials_only_from_the_scaffold(monkeypatch):
    """Each scaffold names the variables its own CLI reads; no other credential of the harness gets through."""
    from ingest.scaffolds.runner import build_agent_env

    monkeypatch.setenv('OPENAI_API_KEY', 'sk-openai')
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'sk-anthropic')
    monkeypatch.setenv('OTHER_SERVICE_TOKEN', 'other-secret')
    assert not {'OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'OTHER_SERVICE_TOKEN'} & set(build_agent_env())
    env = build_agent_env(extra_prefixes=('OPENAI_',), extra_keys=('OTHER_SERVICE_TOKEN',))
    assert env['OPENAI_API_KEY'] == 'sk-openai' and env['OTHER_SERVICE_TOKEN'] == 'other-secret'
    assert 'ANTHROPIC_API_KEY' not in env


# ---------------- the agent's own HOME ----------------


def test_agent_env_repoints_home_into_workspace(monkeypatch, tmp_path):
    from ingest.scaffolds.runner import AGENT_HOME_DIRNAME, build_agent_env

    real_home = tmp_path / 'realhome'
    ws = tmp_path / 'workspace_abc123def456'
    ws.mkdir()
    monkeypatch.setenv('HOME', str(real_home))
    monkeypatch.delenv('CODEX_HOME', raising=False)
    monkeypatch.delenv('TMPDIR', raising=False)

    env = build_agent_env(extra_prefixes=('CODEX_',), workspace_dir=str(ws))

    agent_home = ws / AGENT_HOME_DIRNAME
    assert env['HOME'] == str(agent_home)
    assert env['TMPDIR'] == str(agent_home / 'tmp')
    assert (agent_home / '.cache').is_dir() and (agent_home / 'tmp').is_dir()
    # CODEX_HOME defaults to the real home's
    assert env['CODEX_HOME'] == str(real_home / '.codex')


def test_agent_env_keeps_explicit_codex_home(monkeypatch, tmp_path):
    from ingest.scaffolds.runner import build_agent_env

    ws = tmp_path / 'workspace_0011aabbccdd'
    ws.mkdir()
    monkeypatch.setenv('HOME', str(tmp_path / 'realhome'))
    monkeypatch.setenv('CODEX_HOME', '/custom/codex-state')

    env = build_agent_env(extra_prefixes=('CODEX_',), workspace_dir=str(ws))
    assert env['CODEX_HOME'] == '/custom/codex-state'


def test_agent_env_without_workspace_is_unchanged(monkeypatch, tmp_path):
    from ingest.scaffolds.runner import build_agent_env

    monkeypatch.setenv('HOME', str(tmp_path / 'realhome'))
    env = build_agent_env()
    assert env['HOME'] == str(tmp_path / 'realhome')
    assert 'CODEX_HOME' not in env


# ---------------- agent container ----------------


def test_containerize_shared_codebase_symlink_is_read_only(monkeypatch, tmp_path):
    from ingest.scaffolds.runner import containerize_agent_cmd

    shared = tmp_path / 'codebase'
    shared.mkdir()
    ws = tmp_path / 'batch_0001'
    ws.mkdir()
    (ws / 'codebase').symlink_to('../codebase', target_is_directory=True)
    monkeypatch.setenv('DOCKER_REAL_BIN', '/usr/bin/docker')
    argv, _ = containerize_agent_cmd(['codex', 'exec'], str(ws), {'INGEST_RUN_CPUS': '0'})
    mounts = [argv[i+1] for i, arg in enumerate(argv[:-1]) if arg == '-v']
    assert f'{shared.resolve()}:{shared.resolve()}:ro' in mounts
    assert f'{ws}:{ws}' in mounts


def test_containerize_agent_cmd_contract(monkeypatch, tmp_path):
    import os as _os

    from ingest.scaffolds.runner import containerize_agent_cmd

    ws = tmp_path / 'workspaces' / 'workspace_112233445566'
    ws.mkdir(parents=True)
    codex_home = tmp_path / 'realhome' / '.codex'
    codex_home.mkdir(parents=True)
    monkeypatch.setenv('DOCKER_REAL_BIN', '/usr/bin/docker')
    monkeypatch.delenv('INGEST_AGENT_CONTAINER_IMAGE', raising=False)
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))  # keep the online lookalike out of the real ~
    monkeypatch.setattr(_os, 'cpu_count', lambda: 64)

    env = {
        'HOME': str(ws / '.agent_home'),
        'CODEX_HOME': str(codex_home),
        'DOCKER_HOST': 'unix:///run/user/4242/docker.sock',
        'INGEST_RUN_CPUS': '4',
        'PATH': '/home/user/bin:/usr/bin',
        'SHELL': '/bin/zsh',
        'OPENAI_API_KEY': 'sk-test',
    }
    argv, name = containerize_agent_cmd(['codex', 'exec', '--cd', str(ws)], str(ws), env)

    assert name == 'ingest-agent-workspace_112233445566'
    assert argv[0] == '/usr/bin/docker'
    assert argv[-5:] == ['ingest-runtime:v1', 'codex', 'exec', '--cd', str(ws)]
    joined = ' '.join(argv)
    # identical-path mounts: workspace, socket, codex home
    assert f'-v {ws}:{ws}' in joined
    assert '-v /run/user/4242/docker.sock:/run/user/4242/docker.sock' in joined
    assert f'-v {codex_home}:{codex_home}' in joined
    # host-run parity: host network, cpu cap, workdir, labels
    assert '--network host' in joined
    assert '--cpus 4' in joined
    assert f'-w {ws}' in joined
    # env passes through minus PATH/SHELL; SHELL pinned to bash
    assert '-e OPENAI_API_KEY=sk-test' in joined
    assert '-e SHELL=/bin/bash' in joined
    assert '-e PATH=' not in joined
    assert '/bin/zsh' not in joined
    assert '-e DOCKER_HOST=unix:///run/user/4242/docker.sock' in joined
    # shim-parity limits: cpuset block, cpu/online lookalike, Tokio pin, memory wall
    cpuset = argv[argv.index('--cpuset-cpus') + 1]
    start, end = (int(part) for part in cpuset.split('-'))
    assert end - start + 1 == 4 and start % 4 == 0
    online = tmp_path / 'home' / '.cache' / 'ingest-shim' / 'online-4'
    assert f'-v {online}:/sys/devices/system/cpu/online:ro' in joined
    assert online.read_text() == '0-3\n'
    assert '-e TOKIO_WORKER_THREADS=4' in joined
    assert '--memory 32g' in joined and '--memory-swap 32g' in joined


def test_containerize_limit_knobs(monkeypatch, tmp_path):
    import os as _os

    from ingest.scaffolds.runner import containerize_agent_cmd

    ws = tmp_path / 'workspace_aabbccddee00'
    ws.mkdir()
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.setattr(_os, 'cpu_count', lambda: 64)

    # INGEST_AGENT_MEMORY_GB=0 drops the wall; explicit TOKIO_WORKER_THREADS wins over the pin
    monkeypatch.setenv('INGEST_AGENT_MEMORY_GB', '0')
    argv, _ = containerize_agent_cmd(
        ['codex'], str(ws),
        {'DOCKER_HOST': 'unix:///tmp/d.sock', 'INGEST_RUN_CPUS': '6', 'TOKIO_WORKER_THREADS': '2'})
    joined = ' '.join(argv)
    assert '--memory' not in joined
    assert '-e TOKIO_WORKER_THREADS=2' in joined

    # no INGEST_RUN_CPUS: no cpu knobs at all, but the (default) memory wall still applies
    monkeypatch.delenv('INGEST_AGENT_MEMORY_GB', raising=False)
    argv, _ = containerize_agent_cmd(['codex'], str(ws), {'DOCKER_HOST': 'unix:///tmp/d.sock'})
    joined = ' '.join(argv)
    for flag in ('--cpus', '--cpuset-cpus', 'cpu/online', 'TOKIO_WORKER_THREADS'):
        assert flag not in joined
    assert '--memory 32g' in joined and '--memory-swap 32g' in joined


def test_containerize_mounts_claude_binary(monkeypatch, tmp_path):
    from ingest.scaffolds.runner import containerize_agent_cmd

    ws = tmp_path / 'workspace_aabbccddee33'
    ws.mkdir()
    claude_bin = tmp_path / 'claude'
    claude_bin.write_text('#!/bin/sh\n')
    argv, _ = containerize_agent_cmd(
        ['claude', '--print'], str(ws),
        {'DOCKER_HOST': 'unix:///tmp/d.sock', 'INGEST_CLAUDE_BIN': str(claude_bin)})
    assert f'-v {claude_bin}:{claude_bin}:ro' in ' '.join(argv)

    argv, _ = containerize_agent_cmd(
        ['claude'], str(ws),
        {'DOCKER_HOST': 'unix:///tmp/d.sock', 'INGEST_CLAUDE_BIN': str(tmp_path / 'missing')})
    missing = tmp_path / 'missing'  # passed through as -e, but never mounted
    assert f'-v {missing}:{missing}:ro' not in ' '.join(argv)  # container exits 127 with the hint


def test_containerize_mounts_host_shim_over_the_image_copy(monkeypatch, tmp_path):
    from ingest.scaffolds.runner import AGENT_SHIM_TARGET, containerize_agent_cmd

    ws = tmp_path / 'workspace_aabbccddee44'
    ws.mkdir()
    shim = tmp_path / 'bin' / 'docker'
    shim.parent.mkdir()
    shim.write_text('#!/usr/bin/env python3\n')
    monkeypatch.setenv('INGEST_DOCKER_SHIM', str(shim))
    argv, _ = containerize_agent_cmd(['codex'], str(ws), {'DOCKER_HOST': 'unix:///tmp/d.sock'})
    assert f'-v {shim}:{AGENT_SHIM_TARGET}:ro' in ' '.join(argv)

    # missing shim: no mount, the image's baked copy stays in charge
    monkeypatch.setenv('INGEST_DOCKER_SHIM', str(tmp_path / 'gone'))
    argv, _ = containerize_agent_cmd(['codex'], str(ws), {'DOCKER_HOST': 'unix:///tmp/d.sock'})
    assert AGENT_SHIM_TARGET not in ' '.join(argv)


def test_containerize_respects_image_override(monkeypatch, tmp_path):
    from ingest.scaffolds.runner import containerize_agent_cmd

    ws = tmp_path / 'workspace_aabbccddeeff'
    ws.mkdir()
    monkeypatch.setenv('INGEST_AGENT_CONTAINER_IMAGE', 'ingest-runtime:v9')
    argv, _ = containerize_agent_cmd(['codex'], str(ws), {'DOCKER_HOST': 'unix:///tmp/d.sock'})
    assert 'ingest-runtime:v9' in argv


def test_agent_container_defaults_on(monkeypatch):
    from ingest.scaffolds.runner import agent_container_enabled

    monkeypatch.delenv('INGEST_AGENT_CONTAINER', raising=False)
    assert agent_container_enabled()  # the default
    monkeypatch.setenv('INGEST_AGENT_CONTAINER', '1')
    assert agent_container_enabled()
    for off in ('0', 'off', 'false', 'no'):
        monkeypatch.setenv('INGEST_AGENT_CONTAINER', off)
        assert not agent_container_enabled()


def _stream(tmp_path, monkeypatch, script, timeout):
    monkeypatch.setenv('INGEST_AGENT_CONTAINER', '0')
    cmd = [sys.executable, '-u', '-c', script]
    return stream_agent_process(cmd, str(tmp_path), dict(os.environ),
                                str(tmp_path / 'trajectory.jsonl'), timeout, 'hint')


def test_stream_agent_process_kills_runaway_at_timeout(tmp_path, monkeypatch):
    """The stdout loop blocks while the agent keeps writing; the deadline must still fire."""
    script = 'import time,json\nwhile True:\n print(json.dumps({"type":"tool_progress"}));time.sleep(0.05)'
    events, return_code, elapsed = _stream(tmp_path, monkeypatch, script, 2)
    assert return_code == -9
    assert 1.5 < elapsed < 10
    assert events  # output up to the kill is kept


def test_stream_agent_process_kills_the_grandchild_that_holds_stdout(tmp_path, monkeypatch):
    """The npm codex wrapper re-spawns the real binary, so the deadline must kill the whole process group."""
    script = ('import subprocess,sys,time\n'
              'child = subprocess.Popen([sys.executable, "-u", "-c", "import time,json\\nwhile True:\\n print(json.dumps({\\"type\\":\\"tool_progress\\"}));time.sleep(0.05)"])\n'
              'child.wait()')
    events, return_code, elapsed = _stream(tmp_path, monkeypatch, script, 2)
    assert return_code == -9 and 1.5 < elapsed < 10 and events


def test_stream_agent_process_leaves_normal_runs_alone(tmp_path, monkeypatch):
    events, return_code, elapsed = _stream(
        tmp_path, monkeypatch, 'import json;print(json.dumps({"type":"turn.completed"}))', 30)
    assert return_code == 0
    assert elapsed < 10
    assert events == [{'type': 'turn.completed'}]


def test_stream_agent_process_preserves_nonzero_exit(tmp_path, monkeypatch):
    _, return_code, _ = _stream(tmp_path, monkeypatch, 'raise SystemExit(3)', 30)
    assert return_code == 3


def test_transcript_keeps_json_lines_and_wraps_the_rest():
    import io

    from ingest.scaffolds.runner import _copy_transcript

    log, events = io.StringIO(), []
    _copy_transcript(['{"type": "turn.completed"}\n', '\n', '  npm warn deprecated\n', '[1, 2]\n'], log, events)
    assert events == [{'type': 'turn.completed'}, [1, 2]]
    assert log.getvalue().splitlines() == [
        '{"type": "turn.completed"}', '{"type": "raw", "text": "npm warn deprecated"}', '[1, 2]']


def test_sandbox_isolates_processes_hides_docker_and_freezes_the_mirrors(monkeypatch, tmp_path):
    from ingest.scaffolds import runner

    monkeypatch.setattr(runner.shutil, 'which', lambda name: '/usr/bin/bwrap')
    socket, mirrors, workspace = tmp_path / 'docker.sock', tmp_path / 'mirrors', tmp_path / 'ws'
    socket.write_text('')
    mirrors.mkdir()
    workspace.mkdir()
    argv = runner.sandbox_host_cmd(['codex', 'exec'], str(workspace),
                                   {'DOCKER_HOST': f'unix://{socket}', 'INGEST_GIT_MIRRORS': str(mirrors)})
    triples = list(zip(argv, argv[1:], argv[2:]))
    assert argv[0] == '/usr/bin/bwrap' and argv[-3:] == ['--', 'codex', 'exec']
    assert {'--unshare-pid', '--die-with-parent'} <= set(argv) and ('--proc', '/proc') in zip(argv, argv[1:])
    assert ('--ro-bind', '/dev/null', os.path.realpath(socket)) in triples
    assert ('--ro-bind', os.path.realpath(mirrors), os.path.realpath(mirrors)) in triples
    assert argv[argv.index('--chdir') + 1] == str(workspace)


def test_sandbox_gives_a_private_tmp_but_keeps_a_workspace_under_it(monkeypatch):
    from ingest.scaffolds import runner

    monkeypatch.setattr(runner.shutil, 'which', lambda name: '/usr/bin/bwrap')
    argv = runner.sandbox_host_cmd(['codex'], '/tmp/ws-1', {})
    assert argv[argv.index('--tmpfs') + 1] == '/tmp'
    assert argv.index('--bind') > argv.index('--tmpfs') and argv[argv.index('--bind') + 1:][:2] == ['/tmp/ws-1', '/tmp/ws-1']


def test_sandbox_refuses_to_run_the_agent_unsandboxed_without_bwrap(monkeypatch, tmp_path):
    from ingest.scaffolds import runner

    monkeypatch.setattr(runner.shutil, 'which', lambda name: None)
    with pytest.raises(RuntimeError, match='bwrap'):
        runner.sandbox_host_cmd(['codex'], str(tmp_path), {})


def test_host_run_agents_go_through_the_sandbox_only_when_asked(tmp_path, monkeypatch):
    from ingest.scaffolds import runner

    wrapped = []
    monkeypatch.setattr(runner, 'sandbox_host_cmd', lambda cmd, workspace, env: wrapped.append(cmd) or cmd)
    done = 'import json;print(json.dumps({"type":"turn.completed"}))'
    monkeypatch.setenv('INGEST_AGENT_SANDBOX', 'bwrap')
    assert _stream(tmp_path, monkeypatch, done, 30)[1] == 0 and len(wrapped) == 1
    monkeypatch.setenv('INGEST_AGENT_SANDBOX', 'off')
    assert _stream(tmp_path, monkeypatch, done, 30)[1] == 0 and len(wrapped) == 1


def test_agent_env_keeps_the_memory_wall_and_the_mirror_pool(monkeypatch):
    """Both are read past the scaffold: the docker shim caps memory, the host sandbox keeps the mirror pool read-only."""
    from ingest.scaffolds.runner import build_agent_env

    monkeypatch.setenv('INGEST_RUN_MEMORY_GB', '16')
    monkeypatch.setenv('INGEST_GIT_MIRRORS', '/srv/mirrors')
    env = build_agent_env()
    assert env['INGEST_RUN_MEMORY_GB'] == '16' and env['INGEST_GIT_MIRRORS'] == '/srv/mirrors'


def test_codex_resume_uses_explicit_session_and_workspace(tmp_path, monkeypatch):
    from ingest.scaffolds.codex import run_codex
    captured = []
    monkeypatch.setattr('ingest.scaffolds.codex.codex_provider_from_env', lambda: None)
    monkeypatch.setattr('ingest.scaffolds.codex.build_agent_env', lambda **kw: {})
    monkeypatch.setattr('ingest.scaffolds.codex._extra_config_args', lambda: [])

    def stream(cmd, workspace, *args):
        captured.append((cmd, workspace))
        return [], 0, .1

    monkeypatch.setattr('ingest.scaffolds.codex.stream_agent_process', stream)
    run_codex('Correct output', str(tmp_path), 'test-model', str(tmp_path / 'log'), 30, 1000,
              resume_session='chosen-session')
    cmd, workspace = captured[0]
    assert cmd[:3] == ['codex', 'exec', 'resume']
    assert cmd[-2] == 'chosen-session' and '--last' not in cmd and '--cd' not in cmd
    assert workspace == str(tmp_path)
    assert (tmp_path / 'TASK.md').read_text() == 'Correct output'


def test_codex_agent_gets_its_provider_key_and_no_other_credentials(tmp_path, monkeypatch):
    from ingest.scaffolds.codex import run_codex
    captured = {}
    monkeypatch.setenv('CODEX_BASE_URL', 'http://x:8080')
    monkeypatch.setenv('CODEX_API_KEY_ENV', 'CUSTOM_KEY')   # the key may sit in a variable of another name
    monkeypatch.setenv('CUSTOM_KEY', 'sk-custom')
    monkeypatch.setenv('OPENAI_API_KEY', 'sk-openai')
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'sk-anthropic')
    monkeypatch.setattr('ingest.scaffolds.codex._extra_config_args', list)
    monkeypatch.setattr('ingest.scaffolds.codex.stream_agent_process',
                        lambda cmd, workspace, env, *args: captured.update(env=env) or ([], 0, .1))
    run_codex('x', str(tmp_path), 'test-model', str(tmp_path / 'log'), 30, 1000)
    env = captured['env']
    assert env['CUSTOM_KEY'] == 'sk-custom' and env['CODEX_BASE_URL'] == 'http://x:8080'
    assert env['OPENAI_API_KEY'] == 'sk-openai' and 'ANTHROPIC_API_KEY' not in env


def _alive(pid):
    """Running or sleeping; a zombie (killed, not yet reaped) counts as dead."""
    import subprocess
    state = subprocess.run(['ps', '-o', 'stat=', '-p', str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith('Z')


def _agent_with_grandchild(pid_file):
    """An agent that spawns a grandchild, records both pids, then streams events forever."""
    return ('import os,subprocess,sys,time,json\n'
            'child = subprocess.Popen([sys.executable, "-c", "import time\\nwhile True: time.sleep(0.05)"])\n'
            f'open({str(pid_file)!r}, "w").write(f"{{os.getpid()}} {{child.pid}}")\n'
            'while True:\n print(json.dumps({"type":"tool_progress"}), flush=True); time.sleep(0.05)')


def _assert_group_gone(pid_file):
    pids = [int(x) for x in pid_file.read_text().split()]
    deadline = time.time() + 5
    while time.time() < deadline and any(_alive(p) for p in pids):
        time.sleep(0.1)
    assert not any(_alive(p) for p in pids), pids


def test_terminate_agents_kills_live_runs_and_marks_them_interrupted(tmp_path, monkeypatch):
    """Ctrl-C reaches only the coordinator (agents sit in their own sessions), so it kills them itself; a killed run
    surfaces as interrupted, and the coordinator records nothing."""
    import threading
    from ingest.scaffolds import runner
    monkeypatch.setattr(runner, '_INTERRUPTED', threading.Event())
    monkeypatch.setattr(runner, '_LIVE', {})
    pid_file = tmp_path / 'pids'
    threading.Timer(1.0, runner.terminate_agents).start()
    with pytest.raises(RuntimeError, match='SIGINT'):
        _stream(tmp_path, monkeypatch, _agent_with_grandchild(pid_file), 30)
    _assert_group_gone(pid_file)
    assert runner._LIVE == {}


def test_stream_agent_process_kills_the_agent_on_keyboard_interrupt(tmp_path, monkeypatch):
    """An interrupt raised in the reading thread itself: the agent must not outlive it."""
    import _thread
    import threading
    pid_file = tmp_path / 'pids'
    threading.Timer(1.0, _thread.interrupt_main).start()
    with pytest.raises(KeyboardInterrupt):
        _stream(tmp_path, monkeypatch, _agent_with_grandchild(pid_file), 30)
    _assert_group_gone(pid_file)
