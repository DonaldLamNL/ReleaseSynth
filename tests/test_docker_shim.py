import importlib.util
import os
from pathlib import Path

import pytest

SHIM_PATH = Path(__file__).resolve().parent.parent / 'docker' / 'docker_shim.py'
_spec = importlib.util.spec_from_file_location('docker_shim', SHIM_PATH)
shim = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(shim)


def test_transform_injects_after_every_from():
    text = 'FROM ubuntu:22.04\nRUN pip install requests\n'
    out = shim.transform(text)
    assert out.startswith('FROM ubuntu:22.04\n')
    assert out.count(shim.MARKER) == 1
    assert out.index(shim.MARKER) < out.index('RUN pip install')


def test_transform_covers_multi_stage_builds():
    text = 'FROM node:22 AS builder\nRUN true\nFROM ubuntu:24.04\nRUN true\n'
    assert shim.transform(text).count(shim.MARKER) == 2


def test_transform_is_idempotent():
    once = shim.transform('FROM ubuntu:22.04\n')
    assert shim.transform(once) == once


def test_transform_handles_missing_trailing_newline():
    out = shim.transform('FROM ubuntu:22.04')
    assert '\nFROM ubuntu:22.04\n' in '\n' + out
    assert shim.MARKER in out


@pytest.mark.parametrize(('argv', 'expected'), [
    (['build', '-t', 'x', '.'], (['build'], ['-t', 'x', '.'])),
    (['buildx', 'build', '-t', 'x', '.'], (['buildx', 'build'], ['-t', 'x', '.'])),
    (['run', '--rm', 'ubuntu'], None),
    (['buildx', 'ls'], None),
    ([], None),
])
def test_split_build_args(argv, expected):
    assert shim.split_build_args(argv) == expected


def test_find_dockerfile_flag():
    assert shim.find_dockerfile_flag(['-t', 'x', '-f', 'my.Dockerfile', '.']) == 3
    assert shim.find_dockerfile_flag(['--file', 'a', '.']) == 1
    assert shim.find_dockerfile_flag(['-t', 'x', '.']) is None


def test_context_dockerfile_uses_the_last_positional():
    assert shim.context_dockerfile(['-t', 'x', 'ctx/']) == 'ctx/Dockerfile'
    assert shim.context_dockerfile(['.']) == './Dockerfile'
    assert shim.context_dockerfile([]) == './Dockerfile'


def test_context_dockerfile_skips_flag_values():
    # `plain` is the value of --progress, not the build context
    assert shim.context_dockerfile(['.', '--progress', 'plain']) == './Dockerfile'
    assert shim.context_dockerfile(['--build-arg', 'FOO=1', 'ctx']) == 'ctx/Dockerfile'
    assert shim.context_dockerfile(['--platform=linux/amd64', 'ctx']) == 'ctx/Dockerfile'


def test_from_inside_a_heredoc_is_not_a_stage():
    """`from x import y` in a `RUN python - <<PY` body is data, not a stage boundary."""
    text = ("FROM ubuntu:22.04\n"
            "RUN python - <<'PY'\n"
            "from pathlib import Path\n"
            "print(Path.cwd())\n"
            "PY\n")
    out = shim.transform(text)
    assert out.count(shim.MARKER) == 1
    body = out.split("<<'PY'\n", 1)[1]
    assert shim.MARKER not in body.split('\nPY', 1)[0]


def test_unquoted_and_dash_heredocs_are_tracked():
    text = ('FROM ubuntu:22.04\n'
            'RUN cat <<-EOF > /tmp/x\n'
            'FROM nowhere\n'
            'EOF\n'
            'RUN true\n')
    assert shim.transform(text).count(shim.MARKER) == 1


def test_heredoc_terminator_reopens_normal_parsing():
    text = ("FROM ubuntu:22.04\n"
            "RUN python - <<'PY'\n"
            "from a import b\n"
            "PY\n"
            "FROM alpine\n")           # a real second stage after the heredoc closes
    assert shim.transform(text).count(shim.MARKER) == 2


def test_from_on_a_continuation_line_is_not_a_stage():
    text = ('FROM ubuntu:22.04\n'
            'RUN echo one \\\n'
            'FROM-looking-but-not python\n')
    assert shim.transform(text).count(shim.MARKER) == 1


def test_cpu_soft_caps_injected_only_when_budgeted():
    capped = shim.transform('FROM ubuntu:22.04\nRUN make\n', cpus=16)
    assert 'ARG MAKEFLAGS=-j16' in capped
    assert 'ARG PYTEST_XDIST_AUTO_NUM_WORKERS=16' in capped
    uncapped = shim.transform('FROM ubuntu:22.04\nRUN make\n')
    assert 'MAKEFLAGS' not in uncapped


def test_cpu_soft_caps_are_args_not_envs():
    # ARG stays out of the image config; ENV would ship a 16-thread cap with the image
    out = shim.transform('FROM ubuntu:22.04\n', cpus=16)
    for line in out.splitlines():
        assert not line.startswith('ENV ')


def _quota_only(monkeypatch):
    """with_run_limits with its other limits off (memory wall, init, cpuset block, cpu/online mount): the --cpus quota alone."""
    for name, value in (('INGEST_RUN_MEMORY_GB', '0'), ('INGEST_RUN_INIT', 'off'), ('INGEST_RUN_CPUSET', 'off'), ('INGEST_RUN_CPU_ONLINE', 'off')):
        monkeypatch.setenv(name, value)


def test_run_quota_inserted_from_env(monkeypatch):
    _quota_only(monkeypatch)
    monkeypatch.setenv('INGEST_RUN_CPUS', '8')
    assert shim.with_run_limits(['run', '--rm', 'ubuntu'])[:2] == ['run', '--cpus=8']


def test_run_quota_defers_to_explicit_flags(monkeypatch):
    _quota_only(monkeypatch)
    monkeypatch.setenv('INGEST_RUN_CPUS', '8')
    assert shim.with_run_limits(['run', '--cpus=2', 'ubuntu']) == ['run', '--cpus=2', 'ubuntu']
    assert shim.with_run_limits(['run', '--cpuset-cpus=0-3', 'u']) == ['run', '--cpuset-cpus=0-3', 'u']


def test_run_quota_noop_without_env(monkeypatch):
    _quota_only(monkeypatch)
    monkeypatch.delenv('INGEST_RUN_CPUS', raising=False)
    assert shim.with_run_limits(['run', '--rm', 'ubuntu']) == ['run', '--rm', 'ubuntu']


def test_build_cpus_ignores_garbage(monkeypatch):
    monkeypatch.setenv('INGEST_BUILD_CPUS', 'lots')
    assert shim._build_cpus() == shim.DEFAULT_BUILD_CPUS   # the default, so every build gets the same caps
    monkeypatch.setenv('INGEST_BUILD_CPUS', '0')
    assert shim._build_cpus() is None
    monkeypatch.setenv('INGEST_BUILD_CPUS', '24')
    assert shim._build_cpus() == 24


def _arm(monkeypatch, instance='pandas-dev__pandas_2.0.0', lane='chain'):
    monkeypatch.setenv('INGEST_INSTANCE_ID', instance)
    monkeypatch.setenv('INGEST_LANE', lane)


def test_naming_guard_is_inert_outside_agents(monkeypatch):
    monkeypatch.delenv('INGEST_INSTANCE_ID', raising=False)
    monkeypatch.delenv('INGEST_LANE', raising=False)
    argv = ['build', '-t', 'anything', '.']
    assert shim.naming_guard(argv) == (None, argv)


def test_naming_guard_accepts_owned_names_and_suffixes(monkeypatch):
    _arm(monkeypatch)
    build = ['build', '-t', 'ingest-chain-build:pandas-dev__pandas_2.0.0-try2', '.']
    assert shim.naming_guard(build) == (None, build)
    run = ['run', '--rm', '--name', 'ingest-chain-build-pandas-dev__pandas_2.0.0-before', 'img']
    assert shim.naming_guard(run) == (None, run)


def test_naming_guard_refuses_foreign_names(monkeypatch, capsys):
    _arm(monkeypatch)
    code, _ = shim.naming_guard(['build', '-t', 'my-task-test', '.'])
    assert code == 3 and 'ingest-chain-build:pandas-dev__pandas_2.0.0' in capsys.readouterr().err
    assert shim.naming_guard(['run', '--name', 'my-task-solved', 'img'])[0] == 3
    assert shim.naming_guard(['tag', 'ingest-chain-build:pandas-dev__pandas_2.0.0', 'mine:latest'])[0] == 3
    assert shim.naming_guard(['commit', 'c1', 'snap:1'])[0] == 3


def test_chain_build_and_synth_have_their_own_names_and_labels(monkeypatch):
    _arm(monkeypatch, instance='o__r_1.0', lane='synth')
    code, argv = shim.naming_guard(['build', '.'])
    assert code is None and argv[:3] == ['build', '-t', 'ingest-chain-synth:o__r_1.0']
    assert shim.naming_guard(['build', '-t', 'ingest-chain-build:o__r_1.0', '.'])[0] == 3   # synth may not build the build stage's image
    assert shim.label_args(['-t', 'ingest-chain-build:o__r_1.0', '.']) == ['--label', 'ingest.instance=o__r_1.0']
    assert shim.label_args(['-t', 'ingest-chain-synth:o__r_1.0', '.']) == ['--label', 'ingest.instance=o__r_1.0']
    assert shim.label_args(['-t', 'other:o__r_1.0', '.']) == []   # an image of no stage gets no instance label


def test_naming_guard_names_the_nameless(monkeypatch):
    _arm(monkeypatch, instance='Acme__Lib_1.0.0_2.0.0', lane='chain')
    code, argv = shim.naming_guard(['build', '.'])
    assert code is None and argv[:3] == ['build', '-t', 'ingest-chain-build:acme__lib_1.0.0_2.0.0']
    code, argv = shim.naming_guard(['run', '--rm', 'ubuntu:22.04', 'true'])
    assert code is None and argv[1] == '--name' and argv[2].startswith('ingest-chain-build-acme__lib_1.0.0_2.0.0-')


def test_naming_guard_matches_ingest_helpers(monkeypatch):
    from ingest.utils.docker import task_container_name, task_image_name
    for instance, lane in (('NVIDIA__MatX_1.0.0', 'chain'), ('Org/Repo#123', 'synth'), ('pandas-dev__pandas_2.0.0', 'chain'),
                           ('redis__hiredis_1.0.0_1.1.0', 'synth')):
        _arm(monkeypatch, instance, lane)
        image, stem = shim._naming_scope()
        assert image == task_image_name(instance, lane) and stem == task_container_name(instance, lane)


# ---------------- post-export history timeout ----------------

DEADLINE_LINES = [
    'ERROR: failed to build: failed to solve: Internal: context deadline exceeded',
    'ERROR: failed to build: failed to solve: Internal: failed commit on ref "history-migrate-sha256:0788": commit failed: context deadline exceeded',
    'ERROR: failed to build: failed to solve: Internal: stream terminated by RST_STREAM with error code: CANCEL: context deadline exceeded',
]


@pytest.mark.parametrize('line', DEADLINE_LINES)
def test_history_deadline_recognises_the_daemon_wording(line):
    assert shim._history_deadline(['#12 DONE 3.1s', line])


def test_history_deadline_ignores_ordinary_failures():
    assert not shim._history_deadline([
        'ERROR: failed to build: failed to solve: process "/bin/sh -c make" did not complete successfully: exit code: 2',
        'ERROR: failed to solve: DeadlineExceeded: context deadline exceeded',
    ])


def test_parse_stamp_handles_docker_formats():
    assert shim._parse_stamp('2026-09-11T16:20:33.123456789Z') == 1789143633.0
    assert shim._parse_stamp('2026-09-11T18:20:33+02:00') == 1789143633.0
    assert shim._parse_stamp('0001-01-01T00:00:00Z') is None
    assert shim._parse_stamp('') is None
    # .Metadata.LastTagTime prints Go's default layout: space separator, numeric zone, zone name
    assert shim._parse_stamp('2026-09-11 16:20:33.85199285 +0000 UTC') == 1789143633.0
    assert shim._parse_stamp('2026-09-11 18:20:33 +0200 CEST') == 1789143633.0
    assert shim._parse_stamp('0001-01-01 00:00:00 +0000 UTC') is None


class _Inspect:
    def __init__(self, returncode, stdout=''):
        self.returncode, self.stdout = returncode, stdout


def test_exported_after_requires_every_tag_to_be_fresh(monkeypatch):
    stamps = {'a:1': '2026-09-11T16:20:33Z\t0001-01-01T00:00:00Z',
              'b:1': '2026-09-11T10:00:00Z\t2026-09-11T16:20:40Z',
              'old:1': '2026-09-11T10:00:00Z\t2026-09-11T10:00:01Z'}
    monkeypatch.setattr(shim.subprocess, 'run', lambda cmd, **kw: (
        _Inspect(0, stamps[cmd[-1]]) if cmd[-1] in stamps else _Inspect(1)))
    started = 1789143630.0  # 2026-09-11T16:20:30Z
    assert shim._exported_after(['a:1'], started)
    assert shim._exported_after(['a:1', 'b:1'], started)
    assert not shim._exported_after(['a:1', 'old:1'], started)
    assert not shim._exported_after(['missing:1'], started)
    assert not shim._exported_after([], started)


def _fail_with(line):
    return ['sh', '-c', f'echo "#1 DONE 0.1s" >&2; echo {line!r} >&2; exit 1']


def test_run_build_reports_success_when_the_image_was_exported(monkeypatch, capsys):
    monkeypatch.setattr(shim, '_exported_after', lambda tags, started: tags == ['t:1'])
    assert shim.run_build(_fail_with(DEADLINE_LINES[0]), tags=['t:1']) == 0
    err = capsys.readouterr().err
    assert 'Internal: context deadline exceeded' in err   # daemon output still passes through
    assert 'reporting success' in err


def test_run_build_keeps_the_failure_when_the_image_is_missing(monkeypatch, capsys):
    monkeypatch.setattr(shim, '_exported_after', lambda tags, started: False)
    assert shim.run_build(_fail_with(DEADLINE_LINES[0]), tags=['t:1']) == 1
    assert 'reporting success' not in capsys.readouterr().err


def test_run_build_leaves_ordinary_exit_codes_alone(monkeypatch):
    monkeypatch.setattr(shim, '_exported_after', lambda tags, started: True)
    assert shim.run_build(_fail_with('process "/bin/sh -c make" did not complete successfully: exit code: 2'), tags=['t:1']) == 1
    assert shim.run_build(_fail_with(DEADLINE_LINES[0])) == 1        # no -t: nothing to verify
    assert shim.run_build(['sh', '-c', 'exit 0'], tags=['t:1']) == 0


def test_run_build_feeds_stdin_and_streams_stderr(capsys):
    rc = shim.run_build(['sh', '-c', 'cat >&2; exit 0'], stdin_data=b'FROM x\n', tags=['t:1'])
    assert rc == 0
    assert 'FROM x' in capsys.readouterr().err


def test_run_build_explains_a_declined_history_deadline_rescue(monkeypatch, capsys):
    """A post-export deadline whose tag is missing keeps the failure and logs the probe."""
    monkeypatch.setattr(shim, '_exported_after', lambda tags, started: False)
    monkeypatch.setattr(shim, '_tag_probe', lambda tags: f'probe-detail for {tags[0]}')
    assert shim.run_build(_fail_with(DEADLINE_LINES[0]), tags=['t:1']) == 1
    err = capsys.readouterr().err
    assert 'probe-detail for t:1' in err
    assert 'reporting success' not in err


def test_exported_after_accepts_a_fresh_last_tag_time_on_a_cached_build(monkeypatch):
    """A fully cached rebuild keeps the old Created but re-tags now: LastTagTime alone must count."""
    real = '2026-09-12T06:46:22.543673648Z\t2026-09-12 07:28:10.952015946 +0000 UTC\n'
    monkeypatch.setattr(shim.subprocess, 'run', lambda *a, **k: _Inspect(0, real))
    started = shim._parse_stamp('2026-09-12T07:27:00Z')
    assert shim._exported_after(['ingest-chain-build:spf13__viper_1.0'], started) is True
    assert shim._exported_after(['ingest-chain-build:spf13__viper_1.0'], started + 600) is False


def test_strip_stamped_labels_drops_only_the_shim_owned_keys():
    args = ['--label', 'ingest.instance=forged', '--label=ingest.instance=x', '--label', 'team=a',
            '--label=stage=b', '-t', 'ingest-chain-build:t', '-']
    assert shim.strip_stamped_labels(args) == ['--label', 'team=a', '--label=stage=b', '-t', 'ingest-chain-build:t', '-']


def test_main_stamps_the_instance_label_on_file_builds_and_rewrites_the_dockerfile_flag(tmp_path, monkeypatch):
    dockerfile = tmp_path / 'Dockerfile'
    dockerfile.write_text('FROM ubuntu:22.04\nRUN true\n')
    seen = {}

    def fake_run_build(cmd, stdin_data=None, tags=None):
        seen['cmd'] = cmd
        return 0

    monkeypatch.setattr(shim, 'run_build', fake_run_build)
    monkeypatch.setattr(shim.sys, 'argv', ['docker', 'build', '--label', 'ingest.instance=forged',
                                            '-t', 'ingest-chain-build:octo__webapp_1.0', '-f', str(dockerfile), str(tmp_path)])
    assert shim.main() == 0
    cmd = seen['cmd']
    assert cmd.count('--label') == 1  # the forged label is dropped; the instance label is stamped by the shim
    assert 'ingest.instance=octo__webapp_1.0' in cmd
    assert 'ingest.instance=forged' not in cmd
    rewritten = cmd[cmd.index('-f') + 1]
    assert rewritten != str(dockerfile) and os.path.basename(rewritten) == 'Dockerfile'  # -f still points at the rewrite


def test_rewritten_dockerfile_sits_alone_in_its_own_directory_and_is_removed(tmp_path, monkeypatch):
    """buildx walks the Dockerfile's whole directory; in a shared /tmp a vanishing sibling drops it."""
    dockerfile = tmp_path / 'Dockerfile'
    dockerfile.write_text('FROM ubuntu:22.04\nRUN true\n')
    seen = {}

    def fake_run_build(cmd, stdin_data=None, tags=None):
        rewritten = cmd[cmd.index('-f') + 1]
        seen['path'] = rewritten
        seen['siblings'] = os.listdir(os.path.dirname(rewritten))
        return 0

    monkeypatch.setattr(shim, 'run_build', fake_run_build)
    monkeypatch.setattr(shim.sys, 'argv', ['docker', 'build', '-t', 'x:y', str(tmp_path)])
    assert shim.main() == 0
    assert seen['siblings'] == ['Dockerfile']
    assert not os.path.exists(os.path.dirname(seen['path']))


def test_filter_value_is_not_used_as_build_context():
    assert shim.context_dockerfile(['.', '--no-cache-filter', 'builder']) == './Dockerfile'


def test_the_rewrite_leaves_the_dockerfiles_own_lines_alone():
    text = 'FROM ubuntu:22.04\nRUN make -C src install\n'
    out = shim.transform(text, cpus=4)
    assert shim.MARKER in out and 'ARG MAKEFLAGS=-j4' in out
    assert [line for line in out.splitlines() if line != shim.MARKER and not line.startswith('ARG ')] == text.splitlines()   # its own lines are untouched
    assert shim.transform(out, cpus=4) == out   # idempotent
