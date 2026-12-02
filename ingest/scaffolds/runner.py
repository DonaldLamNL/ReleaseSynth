"""The agent run shared by the scaffolds: run_agent, the agent's environment, the agent container, the host sandbox."""

from __future__ import annotations

import json
import logging
import math
import os
import random
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO

logger = logging.getLogger(__name__)

SCAFFOLD_CHOICES = ('codex', 'claudecode')

# All the scaffold CLI gets as its prompt: the task is a file in the workspace, so its length never meets the limit on
# a command line.
TASK_INSTRUCTION = 'The task is in ./TASK.md: read the whole file, then do what it asks.'

# What a scaffold counts from a transcript. Cached tokens are part of the input, reasoning tokens part of the output.
TOKEN_FIELDS = ('input_tokens', 'cached_input_tokens', 'output_tokens', 'reasoning_output_tokens')

# What an agent inherits from the harness environment. A scaffold adds the variables its own CLI reads, the model
# credentials among them; nothing else gets through.
_PROXY_VARIABLES = ('http_proxy', 'https_proxy', 'all_proxy', 'no_proxy')
_INHERITED = frozenset({
    'PATH', 'HOME', 'SHELL', 'USER', 'LOGNAME', 'TMPDIR', 'TMP', 'TEMP',
    'LANG', 'LC_ALL', 'LC_CTYPE', 'TERM', 'COLORTERM',
    # the Docker daemon: its socket, or the runtime directory where a rootless daemon keeps it
    'DOCKER_HOST', 'XDG_RUNTIME_DIR',
    # for the docker shim: the CPU and memory budgets, and the task whose image and container names this agent may use
    'INGEST_BUILD_CPUS', 'INGEST_RUN_CPUS', 'INGEST_RUN_MEMORY_GB', 'INGEST_INSTANCE_ID', 'INGEST_LANE',
    # the mirror pool that the host sandbox keeps read-only
    'INGEST_GIT_MIRRORS',
    # proxies, in both spellings: tools disagree on which they read
    *_PROXY_VARIABLES, *(name.upper() for name in _PROXY_VARIABLES),
})


@dataclass(frozen=True)
class CodexProvider:
    """A custom endpoint for `codex`, declared through `-c model_providers.<id>.*`. It must serve the Responses API:
    codex-cli >= 0.146 has no chat-completions wire API."""

    provider_id: str
    base_url: str
    env_key: str
    wire_api: str

    def config_args(self) -> list[str]:
        entry = f'model_providers.{self.provider_id}'
        return [
            '-c', f'model_provider="{self.provider_id}"',
            '-c', f'{entry}.name="{self.provider_id}"',
            '-c', f'{entry}.base_url="{self.base_url}"',
            '-c', f'{entry}.env_key="{self.env_key}"',
            '-c', f'{entry}.wire_api="{self.wire_api}"',
            # few retries of codex's own: the pool paces the requests
            '-c', f'{entry}.request_max_retries=2',
            '-c', f'{entry}.stream_max_retries=2',
        ]


def codex_provider_from_env() -> CodexProvider | None:
    """The provider that CODEX_BASE_URL and its companions describe; None leaves codex on its own login."""
    base_url = (os.environ.get('CODEX_BASE_URL') or '').strip()
    if not base_url:
        return None
    provider = CodexProvider(
        provider_id=os.environ.get('CODEX_PROVIDER_ID', 'custom').strip() or 'custom',
        base_url=base_url.rstrip('/'),
        env_key=os.environ.get('CODEX_API_KEY_ENV', 'OPENAI_API_KEY').strip() or 'OPENAI_API_KEY',
        wire_api=os.environ.get('CODEX_WIRE_API', 'responses').strip() or 'responses',
    )
    if not os.environ.get(provider.env_key):
        logger.warning('CODEX_BASE_URL is set but $%s is empty; codex will authenticate with nothing',
                       provider.env_key)
    return provider


@dataclass
class RunResult:
    """How one agent session ended: the CLI's return code (-9: killed at the timeout, -1: the run itself broke) and the
    tokens counted from its transcript, by TOKEN_FIELDS."""

    return_code: int
    usage: dict[str, int] = field(default_factory=dict)


def run_agent(
    scaffold: str,
    *,
    instruction: str,
    workspace_dir: str,
    model: str,
    log_path: str,
    timeout: int,
    bash_timeout_ms: int,
    reasoning_effort: str | None = None,
    system_prompt_path: Path | None = None,
    instance_id: str | None = None,
    lane: str | None = None,
    resume_session: str | None = None,
) -> RunResult:
    """Run one agent session through the scaffold's CLI. With `instance_id` and `lane`, the agent's environment arms
    the docker shim's naming guard."""
    if scaffold == 'codex':
        from ingest.scaffolds.codex import run_codex as impl
    elif scaffold == 'claudecode':
        from ingest.scaffolds.claudecode import run_claudecode as impl
    else:
        raise ValueError(f'unknown scaffold {scaffold!r}; expected one of {SCAFFOLD_CHOICES}')
    from ingest.utils.docker import agent_naming_env
    scoped = agent_naming_env(instance_id, lane) if instance_id and lane else {}
    saved = {key: os.environ.get(key) for key in scoped}
    os.environ.update(scoped)
    try:
        return impl(
            instruction=instruction,
            workspace_dir=workspace_dir,
            model=model,
            log_path=log_path,
            timeout=timeout,
            bash_timeout_ms=bash_timeout_ms,
            reasoning_effort=reasoning_effort,
            system_prompt_path=system_prompt_path,
            **({'resume_session': resume_session} if resume_session else {}),
        )
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def write_agent_files(workspace_dir: str, system_prompt_path: Path | None = None,
                      filename: str = 'AGENTS.md') -> None:
    """Copy the rendered system prompt into the workspace as the scaffold's memory file (AGENTS.md for codex, CLAUDE.md
    for claudecode)."""
    if system_prompt_path is None or not system_prompt_path.is_file():
        logger.warning('no system prompt (%s): the agent runs without %s', system_prompt_path, filename)
        return
    Path(workspace_dir, filename).write_bytes(system_prompt_path.read_bytes())


def write_task_instruction(workspace_dir: str, instruction: str) -> None:
    """Put the task where TASK_INSTRUCTION sends the agent: <workspace>/TASK.md."""
    Path(workspace_dir, 'TASK.md').write_text(instruction, encoding='utf-8')


AGENT_HOME_DIRNAME = '.agent_home'


def build_agent_env(extra_prefixes: tuple[str, ...] = (), extra_keys: tuple[str, ...] = (),
                    workspace_dir: str | None = None) -> dict[str, str]:
    """The agent's environment: what every agent inherits, plus the scaffold's own variables (`extra_keys`, and every
    name that starts with one of `extra_prefixes`). With `workspace_dir`, HOME and TMPDIR point into
    <workspace>/.agent_home, so that what test suites write under ~ stays in the workspace; CODEX_HOME keeps pointing
    at the real one. The shim uses $HOME/.cache/ingest-shim as a bind-mount source, so the agent's home must be a path
    the daemon can resolve."""
    names = _INHERITED.union(extra_keys)
    prefixes = tuple(extra_prefixes)
    env = {name: value for name, value in os.environ.items() if name in names or name.startswith(prefixes)}
    if workspace_dir:
        real_home = env.get('HOME', '')
        agent_home = os.path.join(os.path.abspath(workspace_dir), AGENT_HOME_DIRNAME)
        os.makedirs(os.path.join(agent_home, '.cache'), exist_ok=True)
        os.makedirs(os.path.join(agent_home, 'tmp'), exist_ok=True)
        env['HOME'] = agent_home
        env['TMPDIR'] = os.path.join(agent_home, 'tmp')
        if real_home:
            env.setdefault('CODEX_HOME', os.path.join(real_home, '.codex'))
            _copy_docker_proxies(real_home, agent_home)
    return env


def _copy_docker_proxies(real_home: str, agent_home: str) -> None:
    """Copy the proxy settings of the docker CLI ($HOME/.docker/config.json) into the agent's home."""
    try:
        proxies = json.loads(Path(real_home, '.docker', 'config.json').read_text()).get('proxies')
    except (OSError, ValueError):
        return
    dst = Path(agent_home, '.docker', 'config.json')
    if not proxies or dst.exists():
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(json.dumps({'proxies': proxies}, indent=2))


# ---------------- agent container (INGEST_AGENT_CONTAINER=1) ----------------
# The scaffold CLI runs in a container that reaches the host's Docker daemon through the mounted socket. The workspace
# is mounted at the same absolute path: the agent passes that path to `docker run -v`, and the host daemon resolves it.
AGENT_CONTAINER_FLAG = 'INGEST_AGENT_CONTAINER'
AGENT_CONTAINER_IMAGE_ENV = 'INGEST_AGENT_CONTAINER_IMAGE'
DEFAULT_AGENT_CONTAINER_IMAGE = 'ingest-runtime:v1'
AGENT_CONTAINER_LABEL = 'ingest.agent'


def agent_container_enabled() -> bool:
    """Whether the agent runs in the agent container: INGEST_AGENT_CONTAINER, which every stage sets (on when unset)."""
    return os.environ.get(AGENT_CONTAINER_FLAG, '1').strip().lower() not in ('0', 'off', 'false', 'no')


def _docker_host_socket(env: dict[str, str] | None = None) -> str:
    """The unix:// DOCKER_HOST of `env` or of the environment, else the rootless socket when it exists, else ''."""
    for source in (env or {}, os.environ):
        value = (source.get('DOCKER_HOST') or '').strip()
        if value:
            return value if value.startswith('unix://') else ''
    default_socket = f'/run/user/{os.getuid()}/docker.sock'
    return f'unix://{default_socket}' if os.path.exists(default_socket) else ''


# ---------------- host sandbox (INGEST_AGENT_SANDBOX=bwrap) ----------------
# An agent on the host would share its processes and Docker daemons; bubblewrap gives it a PID namespace and a /tmp
# of its own and hides the Docker sockets. Files, uid and network stay the host's.
AGENT_SANDBOX_FLAG = 'INGEST_AGENT_SANDBOX'
_ROOT_DOCKER_SOCKETS = ('/run/docker.sock', '/var/run/docker.sock')


def host_sandbox_enabled() -> bool:
    return os.environ.get(AGENT_SANDBOX_FLAG, '').strip().lower() == 'bwrap'


def sandbox_host_cmd(cmd: list[str], workspace_dir: str, env: dict[str, str] | None = None) -> list[str]:
    """`cmd` under bubblewrap: own PID namespace and /tmp, every docker socket hidden, the git mirrors read-only."""
    bwrap = shutil.which('bwrap')
    if not bwrap:
        raise RuntimeError(f'{AGENT_SANDBOX_FLAG}=bwrap but bwrap is not installed: install bubblewrap, or set it to off')
    workspace = os.path.abspath(workspace_dir)
    argv = [bwrap, '--dev-bind', '/', '/', '--unshare-pid', '--die-with-parent', '--proc', '/proc', '--tmpfs', '/tmp']
    if workspace == '/tmp' or workspace.startswith('/tmp/'):
        argv += ['--bind', workspace, workspace]   # the private /tmp would hide it
    sockets = [_docker_host_socket(env).removeprefix('unix://'), f'/run/user/{os.getuid()}/docker.sock', *_ROOT_DOCKER_SOCKETS]
    for socket in dict.fromkeys(os.path.realpath(path) for path in sockets if path and os.path.exists(path)):
        argv += ['--ro-bind', '/dev/null', socket]
    mirrors = (env or {}).get('INGEST_GIT_MIRRORS') or os.environ.get('INGEST_GIT_MIRRORS')
    if mirrors and os.path.isdir(mirrors):
        mirrors = os.path.realpath(mirrors)
        argv += ['--ro-bind', mirrors, mirrors]
    return argv + ['--chdir', workspace, '--', *cmd]


def _real_docker() -> str:
    """The docker client itself, not the shim."""
    return os.environ.get('DOCKER_REAL_BIN') or '/usr/bin/docker'


def _agent_image() -> str:
    return os.environ.get(AGENT_CONTAINER_IMAGE_ENV) or DEFAULT_AGENT_CONTAINER_IMAGE


_ONLINE_TARGET = '/sys/devices/system/cpu/online'
AGENT_SHIM_TARGET = '/usr/local/bin/docker'  # where ingest-runtime keeps its docker shim


def cpu_limit_args(cpus: str) -> tuple[list[str], dict[str, str]]:
    """docker run options and env that cap a container at `cpus` CPUs. A quota alone leaves every host CPU visible, so
    a cpuset and a mounted cpu/online file show the container as many CPUs as it may use."""
    cpus = (cpus or '').strip()
    if not cpus or cpus == '0':
        return [], {}
    argv = ['--cpus', cpus]
    n = max(1, math.ceil(float(cpus)))
    total = os.cpu_count() or n
    if n < total:
        start = random.randrange(total // n) * n
        argv += ['--cpuset-cpus', f'{start}-{start + n - 1}' if n > 1 else str(start)]
    try:
        argv += ['-v', f'{_online_file(n)}:{_ONLINE_TARGET}:ro']
    except OSError as error:
        logger.warning('container cpu/online mount skipped: %s', error)
    return argv, {'TOKIO_WORKER_THREADS': str(n)}


def _online_file(n: int) -> str:
    """A cached file reading '0-<n-1>', to mount over cpu/online (the shim keeps the same files)."""
    online_dir = os.path.expanduser('~/.cache/ingest-shim')
    path = os.path.join(online_dir, f'online-{n}')
    if not os.path.exists(path):
        os.makedirs(online_dir, exist_ok=True)
        tmp = f'{path}.{os.getpid()}'
        with open(tmp, 'w') as handle:
            handle.write(f'0-{n - 1}\n' if n > 1 else '0\n')
        os.replace(tmp, path)
    return path


def agent_container_name(workspace_dir: str) -> str:
    """The agent container's name, from the workspace's directory name."""
    return f'ingest-agent-{os.path.basename(os.path.abspath(workspace_dir))}'


def containerize_agent_cmd(
    cmd: list[str], workspace_dir: str, env: dict[str, str],
) -> tuple[list[str], str]:
    """Wrap a scaffold argv in `docker run` of the agent image; returns (argv, container name). Mounted at their host
    paths: the workspace, the Docker socket, CODEX_HOME, the claude binary; the host's shim goes over the image's.
    `--network host` keeps the model API reachable as on the host. The agent's env goes in with -e, PATH and SHELL
    excepted."""
    workspace_dir = os.path.abspath(workspace_dir)
    name = agent_container_name(workspace_dir)
    env = dict(env)
    docker_host = _docker_host_socket(env)
    socket_path = docker_host[len('unix://'):] if docker_host.startswith('unix://') else ''
    if socket_path:
        env['DOCKER_HOST'] = docker_host  # the in-container CLI needs it even if the caller had none
    else:
        logger.warning('agent container gets no docker socket (DOCKER_HOST not unix:// and no '
                       'rootless socket found) — every docker call inside will fail')
    argv = [
        _real_docker(), 'run', '-i', '--rm', '--init',
        '--name', name,
        '--label', f'{AGENT_CONTAINER_LABEL}=1',
        '--network', 'host',
        '-w', workspace_dir,
        '-v', f'{workspace_dir}:{workspace_dir}',
    ]
    shared_source = Path(workspace_dir) / 'codebase'
    if shared_source.is_symlink() and shared_source.is_dir():
        source = shared_source.resolve()
        argv += ['-v', f'{source}:{source}:ro']
    # the limits the shim would add: this `docker run` does not go through it
    limit, limit_env = cpu_limit_args(env.get('INGEST_RUN_CPUS') or '')
    argv += limit
    for key, value in limit_env.items():
        env.setdefault(key, value)
    mem_gb = (os.environ.get('INGEST_AGENT_MEMORY_GB') or '32').strip()
    if mem_gb and mem_gb != '0':  # memory-swap == memory: over-limit dies instead of thrashing host swap
        argv += ['--memory', f'{mem_gb}g', '--memory-swap', f'{mem_gb}g']
    if socket_path:
        argv += ['-v', f'{socket_path}:{socket_path}']
    codex_home = env.get('CODEX_HOME', '')
    if codex_home and os.path.isdir(codex_home):
        argv += ['-v', f'{codex_home}:{codex_home}']
    claude_bin = env.get('INGEST_CLAUDE_BIN', '')
    if claude_bin and os.path.isfile(claude_bin):
        argv += ['-v', f'{claude_bin}:{claude_bin}:ro']  # host claude binary at its identical path
    # the host's shim over the image's copy, so that its guards are never a rebuild behind
    shim = os.environ.get('INGEST_DOCKER_SHIM') or os.path.expanduser('~/bin/docker')
    if os.path.isfile(shim):
        argv += ['-v', f'{shim}:{AGENT_SHIM_TARGET}:ro']
    for key, value in sorted(env.items()):
        if key in ('PATH', 'SHELL'):
            continue
        argv += ['-e', f'{key}={value}']
    argv += ['-e', 'SHELL=/bin/bash', '-e', 'LANG=C.UTF-8']
    argv.append(_agent_image())
    argv += cmd
    return argv, name


def _client_env() -> dict[str, str]:
    """The harness environment with the rootless DOCKER_HOST resolved, for our own docker calls."""
    env = dict(os.environ)
    docker_host = _docker_host_socket()
    if docker_host:
        env['DOCKER_HOST'] = docker_host
    return env


def remove_agent_container(name: str) -> None:
    """Stop and remove the agent container after a timeout or a crash (a normal exit has --rm). Docker clients inside
    get SIGTERM first: a killed build client leaves its BuildKit lease behind."""
    _quiet_docker(['exec', name, 'sh', '-c', _CANCEL_DOCKER_CLIENTS_SH], timeout=45)
    _quiet_docker(['stop', '-t', '15', name], timeout=60)
    _quiet_docker(['rm', '-f', name], timeout=60)


# TERM every docker client in the container (docker.real, docker-buildx, ...; never the docker-init pid 1),
# then wait up to 20 s for them to exit.
_CANCEL_DOCKER_CLIENTS_SH = (
    'for p in /proc/[0-9]*; do case "$(cat $p/comm 2>/dev/null)" in docker-init) ;; docker*) kill -TERM ${p#/proc/} 2>/dev/null;; esac; done; '
    'for i in $(seq 20); do n=0; for p in /proc/[0-9]*; do case "$(cat $p/comm 2>/dev/null)" in docker-init) ;; docker*) n=1;; esac; done; '
    '[ $n = 0 ] && exit 0; sleep 1; done; exit 1'
)


def _quiet_docker(args: list[str], timeout: int) -> None:
    try:
        subprocess.run([_real_docker(), *args], env=_client_env(),
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        pass


_LIVE: dict[subprocess.Popen, str | None] = {}   # live agent CLIs -> their docker-run container name (if containerized)
_LIVE_LOCK = threading.Lock()
_INTERRUPTED = threading.Event()


def terminate_agents() -> int:
    """Kill every live agent; returns how many. Agents run in their own sessions, so Ctrl-C and SIGTERM reach only
    this process."""
    _INTERRUPTED.set()
    with _LIVE_LOCK:
        live = list(_LIVE.items())
    for proc, container_name in live:
        _halt(proc, container_name)
    return len(live)


def _kill_group(proc: subprocess.Popen) -> None:
    """SIGKILL the CLI's whole session: a surviving child would hold the stdout pipe open, and the reader would never
    see EOF."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        proc.kill()


def _halt(proc: subprocess.Popen, container_name: str | None) -> None:
    """Stop an agent for good. Its container goes first: killing the `docker run` client alone leaves it running."""
    try:
        if container_name:
            remove_agent_container(container_name)
    finally:
        if proc.poll() is None:
            _kill_group(proc)


def stream_agent_process(
    cmd: list[str],
    workspace_dir: str,
    env: dict[str, str],
    log_path: str,
    timeout: int,
    cli_hint: str,
) -> tuple[list[dict], int, float]:
    """Run the scaffold CLI to its end, keeping its output in `log_path` as one JSON object a line. Returns (the events
    it printed, its return code, elapsed seconds). A run past `timeout` seconds is killed and returns -9; a CLI that is
    not installed raises RuntimeError(cli_hint)."""
    started = time.monotonic()
    os.makedirs(os.path.dirname(log_path) or '.', exist_ok=True)
    container_name = None
    if agent_container_enabled():
        cmd, container_name = containerize_agent_cmd(cmd, workspace_dir, env)
        env = _client_env()   # for the docker client: the agent's own environment is in the command, as -e options
    elif host_sandbox_enabled():
        cmd = sandbox_host_cmd(cmd, workspace_dir, env)

    events: list[dict] = []
    return_code = -1
    try:
        # No terminal: the CLI is outside the foreground group, where a read from the tty would stop it. A session of
        # its own: a kill then takes its children too (the npm `codex` wrapper re-spawns the real binary).
        proc = subprocess.Popen(
            cmd, cwd=workspace_dir, env=env, text=True, errors='replace', stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
    except FileNotFoundError:
        raise RuntimeError(cli_hint) from None
    except (OSError, ValueError) as error:
        logger.error('could not start %s: %s', cmd[0], error)
    else:
        return_code = _follow(proc, container_name, log_path, timeout, events)

    if _INTERRUPTED.is_set():
        raise RuntimeError('agent killed: coordinator interrupted (SIGINT)')   # coordinators never record interrupted runs
    if container_name and return_code in (125, 126, 127):
        # a failure of `docker run`, not of the agent: a missing image, or a missing or unrunnable CLI
        raise RuntimeError(
            f'agent container failed (docker run exit {return_code}); check that image '
            f'{_agent_image()} exists on this daemon and contains the scaffold CLI. {cli_hint}')
    return events, return_code, time.monotonic() - started


def _follow(proc: subprocess.Popen, container_name: str | None, log_path: str, timeout: int, events: list) -> int:
    """Copy a started CLI's output into the log until it exits; returns its return code, -9 when it was killed at the
    timeout, -1 when the copying broke. Reading the output blocks, so a timer holds the deadline."""
    overdue = threading.Event()

    def expire() -> None:
        overdue.set()
        logger.warning('%s is past its limit of %ss: killing it', proc.args[0], timeout)
        _halt(proc, container_name)

    deadline = threading.Timer(timeout, expire)
    deadline.daemon = True
    try:
        with _LIVE_LOCK:
            _LIVE[proc] = container_name
        deadline.start()
        with open(log_path, 'w') as log:
            _copy_transcript(proc.stdout, log, events)
        proc.wait()
    except Exception as error:
        logger.error('lost the run of %s: %s', proc.args[0], error)
        _halt(proc, container_name)
        proc.wait()
        return -1
    except BaseException:   # an interrupt reaches pool workers directly: the agent must not outlive its caller
        _halt(proc, container_name)
        proc.wait()
        raise
    finally:
        deadline.cancel()
        with _LIVE_LOCK:
            _LIVE.pop(proc, None)
    # a kill at the deadline can surface as a code of `docker run` (125, 137): the timeout is what counts
    return -9 if overdue.is_set() else proc.returncode


def _copy_transcript(stream: Iterable[str], log: TextIO, events: list) -> None:
    """Copy the CLI's output to the log line by line, as it arrives: a JSON line as it is (and parsed, into `events`),
    any other line wrapped in a raw event."""
    for line in stream:
        text = line.strip()
        if not text:
            continue
        try:
            events.append(json.loads(text))
        except ValueError:
            text = json.dumps({'type': 'raw', 'text': text})
        log.write(text + '\n')
        log.flush()


# ---------------- how a run ended ----------------

def _terminal_error(events: list) -> str:
    """The message of the error event the transcript ends on, '' when the agent finished its turn; trailing raw lines
    and token counts are skipped."""
    for event in reversed(events):
        if not isinstance(event, dict):
            continue
        kind = str(event.get('type', ''))
        msg = event.get('msg') if isinstance(event.get('msg'), dict) else {}
        if kind == 'raw' or (not kind and msg.get('type') == 'token_count'):
            continue
        kind = kind or str(msg.get('type', ''))
        if 'error' in kind or 'failed' in kind or 'error' in event:
            error = event.get('error')
            message = (event.get('message') or msg.get('message')
                       or (error.get('message') if isinstance(error, dict) else ''))
            return str(message or json.dumps(event, ensure_ascii=False))[:300]
        return ''
    return ''


# ---------------- the model endpoint ----------------

@dataclass(frozen=True)
class Endpoint:
    """The model API the agents call and the scaffold CLI that talks to it: codex needs the Responses API under
    `base_url`, claudecode the Anthropic Messages API (`base_url` without /v1)."""

    base_url: str
    api_key: str
    scaffold: str = 'codex'

    def codex_home(self) -> str:
        """A CODEX_HOME of our own, apart from the user's ~/.codex with its login, config and state."""
        return str(Path.home() / '.codex-ingest')

    def env_overrides(self) -> dict[str, str | None]:
        """The environment changes for the process that starts the scaffold CLI (None unsets). CODEX_WIRE_API,
        CODEX_EXTRA_CONFIG and CLAUDE_EXTRA_ARGS stay as the caller exported them."""
        if self.scaffold == 'claudecode':
            return {
                'ANTHROPIC_BASE_URL': self.base_url,
                'ANTHROPIC_AUTH_TOKEN': self.api_key,
                'ANTHROPIC_API_KEY': self.api_key,
                'ANTHROPIC_MODEL': None,
            }
        return {
            'CODEX_BASE_URL': self.base_url,
            'CODEX_PROVIDER_ID': 'ingest',
            'CODEX_API_KEY_ENV': 'OPENAI_API_KEY',
            'OPENAI_API_KEY': self.api_key,
            'CODEX_HOME': self.codex_home(),
        }


def apply_env_overrides(overrides: dict[str, str | None]) -> None:
    """Apply an env patch to this process; None removes the variable."""
    for key, value in overrides.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    ensure_codex_home(overrides.get('CODEX_HOME'))


def ensure_codex_home(path: str | None) -> None:
    """The agent container mounts CODEX_HOME only when the dir exists; on a first run there is none yet."""
    if path:
        try:
            os.makedirs(path, exist_ok=True)
        except OSError as error:
            logger.warning('cannot create CODEX_HOME %s: %s', path, error)
