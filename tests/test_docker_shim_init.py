"""The shim runs every container with docker's init as PID 1, so the SIGTERM of `timeout`, `docker stop` and G6's
verifier limit reaches the command instead of being dropped by a bash PID 1."""

import importlib.util
from pathlib import Path

import pytest

SHIM_PATH = Path(__file__).resolve().parent.parent / 'docker' / 'docker_shim.py'
_spec = importlib.util.spec_from_file_location('docker_shim_init', SHIM_PATH)
shim = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(shim)


@pytest.fixture(autouse=True)
def no_daemon(monkeypatch):
    """No cpuset placement or cpu/online mount, so with_run_limits never asks a daemon."""
    monkeypatch.setenv('INGEST_RUN_CPUSET', 'off')
    monkeypatch.setenv('INGEST_RUN_CPU_ONLINE', 'off')
    monkeypatch.delenv('INGEST_RUN_INIT', raising=False)


def test_a_run_and_a_create_get_an_init_before_the_image():
    for argv in (['run', '--rm', 'img', 'bash', '-c', 'make test'], ['create', 'img'], ['container', 'run', 'img']):
        out = shim.with_run_limits(argv)
        assert out.count('--init') == 1 and out.index('--init') < out.index('img'), out


def test_an_explicit_init_choice_is_kept():
    assert shim.with_run_limits(['run', '--init', 'img']).count('--init') == 1
    out = shim.with_run_limits(['run', '--init=false', 'img'])
    assert '--init' not in out and '--init=false' in out


def test_the_environment_switch_turns_it_off(monkeypatch):
    monkeypatch.setenv('INGEST_RUN_INIT', 'off')
    assert '--init' not in shim.with_run_limits(['run', 'img'])


def test_other_subcommands_are_untouched():
    assert shim.with_run_limits(['exec', 'c1', 'ls']) == ['exec', 'c1', 'ls']
