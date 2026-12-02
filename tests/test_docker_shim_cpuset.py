"""The shim's cpuset placement: the emptiest aligned block (agents not counted), the harness's random block replaced,
and an environment cap where the daemon discards cpusets (rootless docker without the cpuset controller)."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

SHIM_PATH = Path(__file__).resolve().parent.parent / 'docker' / 'docker_shim.py'
_spec = importlib.util.spec_from_file_location('docker_shim_cpuset', SHIM_PATH)
shim = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(shim)


@pytest.fixture
def daemon(monkeypatch, tmp_path):
    """A fake daemon on a 16-CPU host (4 blocks of 4); `rows`: the running containers' (cpuset, ingest.agent label)."""
    state = SimpleNamespace(cpuset=True, rows=[], calls=[])

    def run(cmd, **kwargs):
        state.calls.append(cmd[1])
        if cmd[1] == 'info':
            return SimpleNamespace(stdout='true\n' if state.cpuset else 'false\n')
        if cmd[1] == 'ps':
            return SimpleNamespace(stdout=''.join(f'c{i}\n' for i in range(len(state.rows))))
        if cmd[1] == 'inspect':
            return SimpleNamespace(stdout=''.join(f'{c}\t{a}\n' for c, a in state.rows))
        raise AssertionError(cmd)

    monkeypatch.setattr(shim.subprocess, 'run', run)
    monkeypatch.setattr(shim.os, 'cpu_count', lambda: 16)
    monkeypatch.setattr(shim, 'ONLINE_DIR', str(tmp_path))
    monkeypatch.delenv('INGEST_RUN_CPUSET', raising=False)
    return state


def cpuset_of(argv):
    found = [a.split('=', 1)[1] for a in argv if a.startswith('--cpuset-cpus=')]
    assert len(found) == 1 and '--cpuset-cpus' not in argv, argv
    return found[0]


def test_a_run_goes_to_the_emptiest_block_and_agents_do_not_count(daemon):
    daemon.rows = [('0-3', '<no value>'), ('0-3', '<no value>'), ('4-7', '<no value>'), ('8-11', '1'), ('8-11', '1'), ('12-15', '<no value>')]
    for _ in range(20):
        assert cpuset_of(shim.with_run_limits(['run', '--cpus', '4', 'img'])) == '8-11'   # two agents, no test container


def test_ties_spread_at_random(daemon):
    daemon.rows = [('0-3', '<no value>')]
    picked = {cpuset_of(shim.with_run_limits(['run', '--cpus', '4', 'img'])) for _ in range(60)}
    assert picked == {'4-7', '8-11', '12-15'}


def test_the_harness_random_block_is_replaced_but_a_callers_own_is_kept(daemon):
    daemon.rows = [('0-3', '<no value>')] * 3 + [('4-7', '<no value>')] * 3 + [('8-11', '<no value>')] * 3
    out = shim.with_run_limits(['run', '--cpus', '4', '--cpuset-cpus', '0-3', '--env=TOKIO_WORKER_THREADS=4', 'img'])
    assert cpuset_of(out) == '12-15' and out[-1] == 'img'
    assert cpuset_of(shim.with_run_limits(['run', '--cpus', '4', '--cpuset-cpus=0-3', 'img'])) == '0-3'


def test_without_cpuset_support_the_environment_caps_instead(daemon):
    daemon.cpuset = False
    out = shim.with_run_limits(['run', '--cpus', '4', '--cpuset-cpus', '0-3', '--env=TOKIO_WORKER_THREADS=4', '-e', 'GOMAXPROCS=2', 'img'])
    assert not any(a.startswith('--cpuset-cpus') for a in out)   # the daemon would discard it with a warning
    assert '--env=OMP_NUM_THREADS=4' in out and '--env=GOMAXPROCS=4' not in out and out[-1] == 'img'
    shim.with_run_limits(['run', '--cpus', '4', 'img'])
    assert daemon.calls.count('info') == 1   # cached


def test_an_unreachable_daemon_falls_back_to_a_random_block(monkeypatch, daemon):
    def broken(cmd, **kwargs):
        raise OSError('no socket')
    monkeypatch.setattr(shim.subprocess, 'run', broken)
    assert cpuset_of(shim.with_run_limits(['run', '--cpus', '4', 'img'])) in {'0-3', '4-7', '8-11', '12-15'}
