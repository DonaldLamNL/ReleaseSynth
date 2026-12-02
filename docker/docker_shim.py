#!/usr/bin/env python3
"""`docker` CLI shim for a host and agent containers that share one Docker daemon. Installed ahead of the real client
on PATH (docker/install_docker_shim.sh); the agent image carries a copy as its `docker`.

  - build: `-j` soft caps as ARG lines after every FROM (INGEST_BUILD_CPUS), a time limit (INGEST_BUILD_TIMEOUT,
    default 3300 s), and a label naming the instance on stage images.
  - run / create: a --cpus quota (INGEST_RUN_CPUS) with a cpuset and a cpu/online file to match, a memory limit
    (INGEST_RUN_MEMORY_GB), docker's init as PID 1.
  - in an agent container (INGEST_INSTANCE_ID + INGEST_LANE): images and containers may only carry the task's names.
  - always: `prune` is refused, and so is removing many targets at once or an agent container.

Everything else goes straight to the real client. DOCKER_SHIM=off turns the Dockerfile rewrite, the run limits and the
build time limit off; the guards and labels stay.
"""

from __future__ import annotations

import collections
import datetime
import math
import hashlib
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

REAL = os.environ.get('DOCKER_REAL_BIN', '/usr/bin/docker')
MARKER = '# docker-shim'

# Soft caps on build parallelism: BuildKit cannot hard-cap a build's CPUs, so these tell the tools not to fan out. An
# ARG reaches RUN as an environment variable and is not persisted in the image.
_CPU_SOFT_CAP_VARS = (
    'MAKEFLAGS=-j{n}', 'CMAKE_BUILD_PARALLEL_LEVEL={n}', 'CARGO_BUILD_JOBS={n}',
    'MAX_JOBS={n}',                       # pytorch/apex-style native builds
    'NPY_NUM_BUILD_JOBS={n}',
    'PYTEST_XDIST_AUTO_NUM_WORKERS={n}',  # tames `pytest -n auto` in build-time test runs
    'GOMAXPROCS={n}', 'UV_CONCURRENT_BUILDS={n}',
)


def _cpu_soft_caps(cpus: int) -> str:
    return ''.join(f'ARG {tpl.format(n=cpus)}\n' for tpl in _CPU_SOFT_CAP_VARS)


def _tags(args: list[str]) -> list[str]:
    out = []
    for i, arg in enumerate(args):
        if arg in ('-t', '--tag') and i + 1 < len(args):
            out.append(args[i + 1])
        elif arg.startswith('--tag='):
            out.append(arg.split('=', 1)[1])
    return out


_LABEL_TAG_RE = re.compile(r'^(ingest-chain-(?:test|verify|build|synth)):([A-Za-z0-9_.-]+)$')   # the build and synth stages' images


def label_args(args: list[str]) -> list[str]:
    """--label ingest.instance=<tag> on stage-image builds: it survives the untagging a retry causes, and cleanup
    deletes by it."""
    for tag in _tags(args):
        m = _LABEL_TAG_RE.match(tag)
        if m:
            return ['--label', f'ingest.instance={m.group(2)}']
    return []



_STAMPED_LABELS = ('ingest.instance',)


def strip_stamped_labels(args: list[str]) -> list[str]:
    """Drop caller-supplied copies of the labels the shim stamps, so they cannot be forged."""
    out: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == '--label' and i + 1 < len(args):
            if args[i + 1].split('=', 1)[0] not in _STAMPED_LABELS:
                out += [arg, args[i + 1]]
            i += 2
            continue
        if arg.startswith('--label=') and arg.split('=', 1)[1].split('=', 1)[0] in _STAMPED_LABELS:
            i += 1
            continue
        out.append(arg)
        i += 1
    return out


_FROM_RE = re.compile(r'^\s*FROM\s', re.IGNORECASE)
# BuildKit heredocs (`RUN <<EOF`, `COPY <<-"X" /f`): their bodies are data, and a body line can begin with FROM.
_HEREDOC_RE = re.compile(r'<<-?\s*(["\']?)(\w+)\1')
# Lines go in after every FROM: parser directives and ARGs before the first FROM must stay at the top of the file.


def transform(text: str, cpus: int | None = None) -> str:
    """Insert the marker line (and the -j soft caps when `cpus` is set) after every real `FROM`; idempotent. Heredoc
    bodies and backslash continuations may start with FROM without being a stage."""
    stage = MARKER + '\n' + (_cpu_soft_caps(cpus) if cpus else '')
    if MARKER in text:
        return text
    out: list[str] = []
    pending: list[str] = []      # heredoc terminators still open, in order
    continued = False            # previous instruction line ended in a backslash
    for line in text.splitlines(keepends=True):
        out.append(line)
        body = line.rstrip('\n')

        if pending:              # inside a heredoc: only its terminator matters
            if body.strip() == pending[0]:
                pending.pop(0)
            continue

        is_instruction = not continued
        continued = body.rstrip().endswith('\\')
        # a continuation line can open a heredoc too, so every line outside a body is scanned for one
        pending.extend(match.group(2) for match in _HEREDOC_RE.finditer(body))
        if is_instruction and _FROM_RE.match(line):
            if not line.endswith('\n'):
                out.append('\n')
            out.append(stage)
    return ''.join(out)


DEFAULT_BUILD_CPUS = 4


def _build_cpus() -> int | None:
    """The -j budget of a build (INGEST_BUILD_CPUS, 0 for none). It has a default rather than no caps: a RUN after an
    ARG keys its cache on the ARG's value, so builds that inject different caps share no layer."""
    raw = os.environ.get('INGEST_BUILD_CPUS', '').strip()
    if not raw:
        return DEFAULT_BUILD_CPUS
    try:
        return int(raw) or None
    except ValueError:
        return DEFAULT_BUILD_CPUS


# ---------------- run / create: the CPU quota, and the CPU count the container sees ----------------
# A quota alone is not enough: os.cpu_count() reads /sys/devices/system/cpu/online, which ignores the quota and the
# cpuset, so a 4-CPU container on a large host would start one worker per host core. A one-line file mounted over it
# changes the number.
ONLINE_DIR = os.path.expanduser('~/.cache/ingest-shim')
_ONLINE_TARGET = '/sys/devices/system/cpu/online'


def _run_prefix_len(argv: list[str]) -> int:
    """Leading subcommand words of a run/create invocation, or 0."""
    if argv[:1] in (['run'], ['create']):
        return 1
    if argv[:2] in (['container', 'run'], ['container', 'create']):
        return 2
    return 0


def _explicit_flag(opts: list[str], *names: str) -> str | None:
    for i, arg in enumerate(opts):
        for name in names:
            if arg.startswith(name + '='):
                return arg.split('=', 1)[1]
            if arg == name and i + 1 < len(opts):
                return opts[i + 1]
    return None


def _online_file(n: int) -> str:
    """Cached '0-<n-1>' file for bind-mounting over cpu/online."""
    path = os.path.join(ONLINE_DIR, f'online-{n}')
    if not os.path.exists(path):
        os.makedirs(ONLINE_DIR, exist_ok=True)
        tmp = f'{path}.{os.getpid()}'
        with open(tmp, 'w') as handle:
            handle.write(f'0-{n - 1}\n' if n > 1 else '0\n')
        os.replace(tmp, path)
    return path


def _cpu_list(text: str) -> list[int]:
    """'0-3,8' -> [0, 1, 2, 3, 8]."""
    cpus: list[int] = []
    for part in text.split(','):
        part = part.strip()
        if part:
            a, _, b = part.partition('-')
            cpus.extend(range(int(a), int(b or a) + 1))
    return cpus


def _cpuset_supported() -> bool:
    """Whether the daemon applies --cpuset-cpus (rootless docker without the cpuset controller discards it). Cached for
    an hour; an answer that cannot be had counts as yes."""
    path = os.path.join(ONLINE_DIR, 'cpuset-supported')
    try:
        if time.time() - os.stat(path).st_mtime < 3600:
            with open(path) as handle:
                return handle.read().strip() != 'false'
    except OSError:
        pass
    try:
        answer = subprocess.run([REAL, 'info', '--format', '{{.CPUSet}}'], capture_output=True, text=True, timeout=20).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return True
    if answer not in ('true', 'false'):
        return True
    try:
        os.makedirs(ONLINE_DIR, exist_ok=True)
        tmp = f'{path}.{os.getpid()}'
        with open(tmp, 'w') as handle:
            handle.write(answer + '\n')
        os.replace(tmp, path)
    except OSError:
        pass
    return answer == 'true'


def _emptiest_block(n: int, total: int) -> int | None:
    """First CPU of the aligned n-CPU block that holds the fewest running containers (ties at random); agent containers
    are not counted, since they mostly wait on the model. None when the daemon cannot be asked."""
    try:
        ids = subprocess.run([REAL, 'ps', '-q'], capture_output=True, text=True, timeout=20).stdout.split()
        rows = subprocess.run([REAL, 'inspect', '--format', '{{.HostConfig.CpusetCpus}}\t{{index .Config.Labels "ingest.agent"}}', *ids],
                              capture_output=True, text=True, timeout=30).stdout.splitlines() if ids else []
    except (OSError, subprocess.TimeoutExpired):
        return None
    counts = [0] * (total // n)
    for row in rows:
        cpuset, _, agent = row.partition('\t')
        if agent.strip() == '1' or not cpuset.strip():
            continue
        try:
            blocks = {cpu // n for cpu in _cpu_list(cpuset)}
        except ValueError:
            continue
        for block in blocks:
            if block < len(counts):
                counts[block] += 1
    least = min(counts)
    return random.choice([i for i, c in enumerate(counts) if c == least]) * n


def _has_env(opts: list[str], name: str) -> bool:
    for i, arg in enumerate(opts):
        value = arg.split('=', 1)[1] if arg.startswith(('--env=', '-e=')) else (opts[i + 1] if arg in ('-e', '--env') and i + 1 < len(opts) else None)
        if value is not None and value.split('=', 1)[0] == name:
            return True
    return False


def _drop_flag(opts: list[str], name: str) -> list[str]:
    out, skip = [], False
    for arg in opts:
        if skip:
            skip = False
        elif arg == name:
            skip = True
        elif not arg.startswith(name + '='):
            out.append(arg)
    return out


def with_run_limits(argv: list[str]) -> list[str]:
    """`docker run` / `create` with the limits added: --cpus from INGEST_RUN_CPUS, the cpu/online mount, a memory
    limit, --init and a cpuset. Explicit flags win."""
    k = _run_prefix_len(argv)
    if not k:
        return argv
    head, opts = argv[:k], argv[k:]
    # the harness's own containers (runner.cpu_limit_args) come with a random cpuset: their block is chosen here instead
    if _explicit_flag(opts, '--cpuset-cpus') is not None and any(a.startswith('--env=TOKIO_WORKER_THREADS=') for a in opts):
        opts = _drop_flag(opts, '--cpuset-cpus')
    cpus = _explicit_flag(opts, '--cpus')
    extra: list[str] = []
    if cpus is None and not any(a == '--cpuset-cpus' or a.startswith('--cpuset-cpus=') for a in opts):
        cpus = os.environ.get('INGEST_RUN_CPUS') or None
        if cpus:
            extra.append(f'--cpus={cpus}')
    if (cpus and os.environ.get('INGEST_RUN_CPU_ONLINE', 'on') != 'off'
            and not any(f':{_ONLINE_TARGET}' in a for a in opts)):
        try:
            extra += ['-v', f'{_online_file(max(1, math.ceil(float(cpus))))}:{_ONLINE_TARGET}:ro']
        except (ValueError, OSError) as error:
            print(f'[docker-shim] cpu/online mount skipped: {error!r}', file=sys.stderr)
    # a memory limit with no swap on top, so that an over-limit container dies instead of thrashing the host's swap;
    # an explicit --memory wins, INGEST_RUN_MEMORY_GB=0 means no default limit
    mem = _explicit_flag(opts, '--memory', '-m')
    if mem is None:
        default_gb = os.environ.get('INGEST_RUN_MEMORY_GB', '32').strip()
        if default_gb and default_gb != '0':
            mem = f'{default_gb}g'
            extra.append(f'--memory={mem}')
    if mem is not None and _explicit_flag(opts, '--memory-swap') is None:
        extra.append(f'--memory-swap={mem}')
    # docker's init as PID 1, so that the SIGTERM of `timeout`, `docker stop` and G6's limit reaches the command (a
    # bash PID 1 would drop it); an explicit --init wins, INGEST_RUN_INIT=off disables
    if os.environ.get('INGEST_RUN_INIT', 'on') != 'off' and not any(a == '--init' or a.startswith('--init=') for a in opts):
        extra.append('--init')
    # nproc, make and ninja size by sched_getaffinity, which only a cpuset changes: the emptiest aligned block. Where
    # the daemon discards cpusets, OMP_NUM_THREADS and GOMAXPROCS stand in.
    if (cpus and os.environ.get('INGEST_RUN_CPUSET', 'on') != 'off'
            and not any(a == '--cpuset-cpus' or a.startswith('--cpuset-cpus=') for a in opts)):
        try:
            n = max(1, math.ceil(float(cpus)))
            total = os.cpu_count() or n
            if n < total and _cpuset_supported():
                start = _emptiest_block(n, total)
                if start is None:
                    start = random.randrange(total // n) * n
                extra.append(f'--cpuset-cpus={start}-{start + n - 1}' if n > 1 else f'--cpuset-cpus={start}')
            elif n < total:
                extra += [f'--env={name}={n}' for name in ('OMP_NUM_THREADS', 'GOMAXPROCS') if not _has_env(opts, name)]
        except ValueError as error:
            print(f'[docker-shim] cpuset skipped: {error!r}', file=sys.stderr)
    return head + extra + opts


# ---------------- build time limit ----------------
# A hung build would hold its agent's slot forever. The limit stays below the scaffold's 3600 s Bash limit, so the
# agent sees exit 124 instead of an orphaned build. INGEST_BUILD_TIMEOUT=0 disables it.
DEFAULT_BUILD_TIMEOUT = 3300


def _build_timeout() -> int | None:
    raw = os.environ.get('INGEST_BUILD_TIMEOUT', '').strip()
    if not raw:
        return DEFAULT_BUILD_TIMEOUT
    try:
        return int(raw) or None
    except ValueError:
        return DEFAULT_BUILD_TIMEOUT


# BuildKit can fail a build with `Internal: context deadline exceeded` after the image was exported (its history
# record timed out). The image store decides then: success when every -t tag was tagged after the build started.
_HISTORY_DEADLINE_RE = re.compile(r'failed to solve: Internal: .*context deadline exceeded')
# RFC3339 (`.Created`) and Go's default `2006-01-02 15:04:05 -0700 MST` (`.Metadata.LastTagTime`).
_STAMP_RE = re.compile(r'(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.\d+)?\s*(Z|UTC|[+-]\d{2}:?\d{2})?')


def _history_deadline(lines) -> bool:
    return any(_HISTORY_DEADLINE_RE.search(line) for line in lines)


def _parse_stamp(text: str) -> float | None:
    m = _STAMP_RE.search(text)
    if not m or m.group(1).startswith('0001'):
        return None
    base = datetime.datetime.strptime(f'{m.group(1)}T{m.group(2)}', '%Y-%m-%dT%H:%M:%S')
    offset = 0
    zone = m.group(3) or 'Z'
    if zone not in ('Z', 'UTC'):
        sign = -1 if zone[0] == '-' else 1
        digits = zone[1:].replace(':', '')
        offset = sign * (int(digits[:2]) * 3600 + int(digits[2:]) * 60)
    return base.replace(tzinfo=datetime.timezone.utc).timestamp() - offset


def _exported_after(tags: list[str], started: float) -> bool:
    """True when every tag resolves to an image created or tagged at/after `started`."""
    if not tags:
        return False
    for tag in tags:
        try:
            proc = subprocess.run([REAL, 'image', 'inspect', '--format',
                                   '{{.Created}}\t{{.Metadata.LastTagTime}}', tag],
                                  capture_output=True, text=True, timeout=120)
        except (OSError, subprocess.SubprocessError):
            return False
        if proc.returncode != 0:
            return False
        stamps = [_parse_stamp(part) for part in proc.stdout.strip().split('\t')]
        if not any(stamp is not None and stamp >= started - 1 for stamp in stamps):
            return False
    return True


def _tag_probe(tags: list[str]) -> str:
    """Raw `image inspect` per tag, used only to explain a declined history-deadline rescue."""
    out = []
    for tag in tags:
        try:
            proc = subprocess.run([REAL, 'image', 'inspect', '--format',
                                   '{{.Created}}\t{{.Metadata.LastTagTime}}', tag],
                                  capture_output=True, text=True, timeout=60)
            out.append(f'{tag}: rc={proc.returncode} out={proc.stdout.strip()!r} '
                       f'err={proc.stderr.strip()[:120]!r}')
        except (OSError, subprocess.SubprocessError) as error:
            out.append(f'{tag}: probe failed {error!r}')
    return '; '.join(out)


def run_build(cmd: list[str], stdin_data: bytes | None = None, tags: list[str] | None = None) -> int:
    """Run the real client under the time limit; exit 124 like timeout(1). TERM and HUP are forwarded, so that a
    killed shim leaves no build running; the tail of stderr is kept to recognise a history timeout."""
    limit = _build_timeout()
    started = time.time()
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE if stdin_data is not None else None,
                            stderr=subprocess.PIPE)
    tail: collections.deque = collections.deque(maxlen=40)

    def pump() -> None:
        for line in proc.stderr:
            sys.stderr.buffer.write(line)
            sys.stderr.buffer.flush()
            tail.append(line)

    pumper = threading.Thread(target=pump, daemon=True)
    pumper.start()
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda *_: proc.terminate())
    try:
        if stdin_data is not None:
            try:
                proc.stdin.write(stdin_data)
            except BrokenPipeError:
                pass
            proc.stdin.close()
        proc.wait(timeout=limit)
    except subprocess.TimeoutExpired:
        print(f'[docker-shim] build exceeded INGEST_BUILD_TIMEOUT={limit}s, killing it', file=sys.stderr)
        proc.terminate()              # closing the CLI session makes BuildKit cancel the job
        try:
            proc.wait(15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        return 124
    pumper.join(5)
    rc = proc.returncode
    if rc and tags:
        lines = b''.join(tail).decode('utf-8', 'replace').splitlines()
        if _history_deadline(lines):
            if _exported_after(list(tags), started):
                print('[docker-shim] build history write timed out after the image was exported; '
                      f'{", ".join(tags)} present, reporting success', file=sys.stderr)
                return 0
            # say why the build still counts as failed
            print('[docker-shim] history deadline but the tag is not a fresh image, keeping failure: '
                  f'{_tag_probe(list(tags))}', file=sys.stderr)
    return rc


def split_build_args(argv: list[str]) -> tuple[list[str], list[str]] | None:
    """(prefix, build arguments) of a `docker build` or `docker buildx build` invocation, else None."""
    if not argv:
        return None
    if argv[0] == 'build':
        return ['build'], argv[1:]
    if argv[0] == 'buildx' and len(argv) > 1 and argv[1] == 'build':
        return ['buildx', 'build'], argv[2:]
    return None


def find_dockerfile_flag(args: list[str]) -> int | None:
    """Index of the value after -f/--file, or None. Handles `--file=path` by returning None."""
    for i, arg in enumerate(args):
        if arg in ('-f', '--file') and i + 1 < len(args):
            return i + 1
    return None


def _inline_file_flag(args: list[str]) -> int | None:
    """Index of a `--file=path` style argument, or None."""
    for i, arg in enumerate(args):
        if arg.startswith('--file='):
            return i
    return None


# Build flags whose value is a separate argument; without the list, `--progress plain` would read as a context.
VALUE_FLAGS = frozenset({
    '-t', '--tag', '-f', '--file', '-o', '--output', '-m', '--memory',
    '--build-arg', '--build-context', '--target', '--platform', '--label', '--network',
    '--cache-from', '--cache-to', '--no-cache-filter', '--progress', '--secret', '--ssh', '--add-host',
    '--iidfile', '--metadata-file', '--builder', '--shm-size', '--ulimit', '--isolation',
    '--security-opt', '--memory-swap', '--cpuset-cpus', '--cpuset-mems', '--cpu-shares',
    '--cpu-period', '--cpu-quota', '--allow', '--attest', '--annotation',
})


def context_dockerfile(args: list[str]) -> str:
    """The implicit `<context>/Dockerfile` used when no -f is given (context = last positional)."""
    positional: list[str] = []
    skip_next = False
    for arg in args:
        if skip_next:
            skip_next = False
            continue
        if arg in VALUE_FLAGS:
            skip_next = True
            continue
        if arg.startswith('-'):
            continue
        positional.append(arg)
    return os.path.join(positional[-1] if positional else '.', 'Dockerfile')


_REMOVE_VERBS = (('rm',), ('kill',), ('stop',), ('restart',), ('rmi',),
                 ('container', 'rm'), ('container', 'kill'), ('container', 'stop'),
                 ('container', 'restart'), ('image', 'rm'), ('image', 'rmi'))
_REMOVE_VALUE_FLAGS = ('-s', '--signal', '-t', '--time', '--timeout')
MAX_REMOVE = int(os.environ.get('DOCKER_SHIM_MAX_REMOVE') or 25)


def remove_targets(argv: list[str]) -> list[str] | None:
    """Container/image names this rm/kill/stop/rmi call would destroy; None if not such a call."""
    for k in (2, 1):
        if tuple(argv[:k]) in _REMOVE_VERBS:
            targets, skip = [], False
            for arg in argv[k:]:
                if skip:
                    skip = False
                elif arg in _REMOVE_VALUE_FLAGS:
                    skip = True
                elif not arg.startswith('-'):
                    targets.append(arg)
            return targets
    return None


def agent_targets(targets: list[str]) -> list[str]:
    """Those targets that are harness-owned agent containers (they carry ingest.agent)."""
    try:
        listing = subprocess.run(
            [REAL, 'inspect', '-f', '{{.Name}}\t{{index .Config.Labels "ingest.agent"}}', *targets],
            capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return []
    found = []
    for line in (listing.stdout or '').splitlines():
        name, _, label = line.partition('\t')
        if label.strip() not in ('', '<no value>'):
            found.append(name.strip().lstrip('/'))
    return found


def removal_guard(argv: list[str]) -> int | None:
    """Exit code when a removal reaches beyond the caller's task (too many targets at once, or an agent container),
    else None. The harness removes agent containers through DOCKER_REAL_BIN, past this guard."""
    if os.environ.get('DOCKER_SHIM_ALLOW_SWEEP') == '1':
        return None
    targets = remove_targets(argv)
    if not targets:
        return None
    if len(targets) > MAX_REMOVE:
        print(f'[docker-shim] refused: {argv[0]} of {len(targets)} targets at once '
              f'(limit {MAX_REMOVE}). `$(docker ps -aq)` and `$(docker images -q)` select every other '
              'task\'s work too -- name the containers/images your task created instead. '
              'Human override: DOCKER_SHIM_ALLOW_SWEEP=1.', file=sys.stderr)
        return 3
    agents = agent_targets(targets)
    if agents:
        print(f'[docker-shim] refused: {", ".join(agents[:5])} belong to the harness, not to '
              'your task (removing one kills a running agent, including possibly your own shell). '
              'Human override: DOCKER_SHIM_ALLOW_SWEEP=1.', file=sys.stderr)
        return 3
    return None


# ---------------- naming guard (armed by INGEST_INSTANCE_ID + INGEST_LANE) ----------------
# In an agent container the harness exports the instance id and lane; from them the shim derives the one image ref
# and container stem the agent may create, the same names as ingest/utils/docker.py.
_LANE_TEST_IMAGE = {'chain': 'ingest-chain-build', 'synth': 'ingest-chain-synth'}
_TAG_UNSAFE = re.compile(r'[^a-zA-Z0-9_.-]+')


def _naming_scope() -> tuple[str, str] | None:
    """(image ref, container stem) this agent may use, or None outside an armed agent container."""
    instance = os.environ.get('INGEST_INSTANCE_ID', '').strip()
    lane = os.environ.get('INGEST_LANE', '').strip()
    if not instance or lane not in _LANE_TEST_IMAGE:
        return None
    tag = _TAG_UNSAFE.sub('__', instance).strip('._-').lower() or 'task'
    if len(tag) > 128:
        tag = f"{tag[:119]}-{hashlib.sha256(instance.encode()).hexdigest()[:8]}"
    repo = _LANE_TEST_IMAGE[lane]
    return f'{repo}:{tag}', f'{repo}-{tag}'   # a container stem is the image ref with a dash for the colon


def _owned(name: str, allowed: str) -> bool:
    return name == allowed or name.startswith(allowed + '-')


def _refuse_name(kind: str, name: str, allowed: str, unit: str) -> int:
    print(f'[docker-shim] refused: {kind} name {name!r}. This task may only create {unit} named '
          f'{allowed} or {allowed}-<suffix> (lowercase); retry with that name.', file=sys.stderr)
    return 3


def naming_guard(argv: list[str]) -> tuple[int | None, list[str]]:
    """Images built/tagged/committed must be `<lane test image>:<tag>[-suffix]`, containers created must be
    `<lane test image>-<tag>[-suffix]`; a tagless build and an unnamed run get the canonical name.
    Returns (refusal exit code or None, argv to execute)."""
    scope = _naming_scope()
    if scope is None:
        return None, argv
    image, stem = scope
    parts = split_build_args(argv)
    if parts is not None:
        prefix, args = parts
        tags = _tags(args)
        for tag in tags:
            if not _owned(tag, image):
                return _refuse_name('image', tag, image, 'images'), argv
        return None, argv if tags else prefix + ['-t', image] + args
    if argv[:1] == ['tag'] and len(argv) >= 3 and not _owned(argv[-1], image):
        return _refuse_name('image', argv[-1], image, 'images'), argv
    if argv[:1] == ['commit'] and len(argv) >= 3 and not argv[-1].startswith('-') and not _owned(argv[-1], image):
        return _refuse_name('image', argv[-1], image, 'images'), argv
    k = _run_prefix_len(argv)
    if k:
        head, opts = argv[:k], argv[k:]
        name = _explicit_flag(opts, '--name')
        if name is None:
            return None, head + ['--name', f'{stem}-{os.urandom(3).hex()}'] + opts
        if not _owned(name, stem):
            return _refuse_name('container', name, stem, 'containers'), argv
    return None, argv


def rewritten_dockerfile(data: str) -> str:
    """The Dockerfile text a `docker build` hands BuildKit for `data`."""
    return transform(data, _build_cpus())


def main() -> int:
    argv = sys.argv[1:]
    # prune deletes the cache of every task on the daemon; DOCKER_SHIM_ALLOW_PRUNE=1 overrides
    if os.environ.get('DOCKER_SHIM_ALLOW_PRUNE') != '1' and (
            argv[:2] in (['builder', 'prune'], ['buildx', 'prune'], ['system', 'prune'],
                         ['container', 'prune'], ['volume', 'prune'], ['network', 'prune'])
            or (argv[:2] == ['image', 'prune'] and any(a in ('-a', '--all') for a in argv))):
        print('[docker-shim] refused: prune is not allowed '
              '(it deletes the build cache and the images of every other task on this daemon). '
              'If you are cleaning YOUR OWN task, `docker rm`/`rmi` the named leftovers instead. '
              'Human override: DOCKER_SHIM_ALLOW_PRUNE=1.', file=sys.stderr)
        return 3
    verdict = removal_guard(argv)
    if verdict is not None:
        return verdict
    verdict, argv = naming_guard(argv)
    if verdict is not None:
        return verdict
    if os.environ.get('DOCKER_SHIM', 'on') == 'off':
        parts = split_build_args(argv)
        if parts is not None:
            argv = parts[0] + label_args(parts[1]) + parts[1]
        os.execv(REAL, [REAL] + argv)
    if _run_prefix_len(argv):
        os.execv(REAL, [REAL] + with_run_limits(argv))
    parts = split_build_args(argv)
    if parts is None:
        os.execv(REAL, [REAL] + argv)

    prefix, args = parts
    args = strip_stamped_labels(args)
    args = label_args(args) + args
    tmp_dir: str | None = None
    try:
        flag_index = find_dockerfile_flag(args)
        inline_index = _inline_file_flag(args)
        if inline_index is not None:
            path = args[inline_index].split('=', 1)[1]
        elif flag_index is not None:
            path = args[flag_index]
        else:
            path = None

        # `-f -`, or a trailing `-` context, means the Dockerfile arrives on stdin.
        if path == '-' or (path is None and args and args[-1] == '-'):
            data = sys.stdin.buffer.read().decode('utf-8', 'replace')
            return run_build([REAL] + prefix + args, rewritten_dockerfile(data).encode(),
                             tags=_tags(args))

        with open(path or context_dockerfile(args), encoding='utf-8', errors='replace') as handle:
            data = handle.read()

        # a directory of its own: buildx ships the Dockerfile's whole directory, and /tmp changes under it
        tmp_dir = tempfile.mkdtemp(prefix='docker-shim-')
        tmp_path = os.path.join(tmp_dir, 'Dockerfile')
        with open(tmp_path, 'w', encoding='utf-8') as tmp:
            tmp.write(rewritten_dockerfile(data))

        if inline_index is not None:
            args[inline_index] = f'--file={tmp_path}'
        elif flag_index is not None:
            args[flag_index] = tmp_path
        else:
            args = ['-f', tmp_path] + args
        return run_build([REAL] + prefix + args, tags=_tags(args))
    except Exception as error:  # never let the shim be the reason a build fails
        print(f'[docker-shim] passthrough, rewrite failed: {error!r}', file=sys.stderr)
        if tmp_dir:
            shutil.rmtree(tmp_dir, ignore_errors=True)  # execv never reaches the finally
        os.execv(REAL, [REAL] + argv)
    finally:
        if tmp_dir:
            shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == '__main__':
    sys.exit(main())
