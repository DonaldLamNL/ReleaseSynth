"""Claude Code scaffold: CLI invocation and stream-json usage parsing (claude >= 2.1). The endpoint must serve the
Anthropic Messages API (`<base_url>/v1/messages`)."""

from __future__ import annotations

import json
import logging
import os
import shutil
from collections.abc import Iterable
from pathlib import Path

from ingest.scaffolds.runner import (
    RunResult,
    TASK_INSTRUCTION,
    TOKEN_FIELDS,
    build_agent_env,
    stream_agent_process,
    write_agent_files,
    write_task_instruction,
)

logger = logging.getLogger(__name__)

_CLI_HINT = (
    "The 'claude' CLI is not installed or not on PATH. "
    'Install it (https://claude.com/claude-code, native binary preferred) before running an agent stage.'
)


def claude_binary() -> str:
    """The host's claude binary, symlinks resolved so that the same path can be mounted in the agent container; the
    bare 'claude' when none is found."""
    candidates = (os.environ.get('INGEST_CLAUDE_BIN'), shutil.which('claude'),
                  os.path.expanduser('~/.local/bin/claude'))
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return os.path.realpath(candidate)
    return 'claude'


def run_claudecode(
    instruction: str,
    workspace_dir: str,
    model: str,
    log_path: str,
    timeout: int,
    bash_timeout_ms: int,
    reasoning_effort: str | None = None,
    system_prompt_path: Path | None = None,
    resume_session: str | None = None,
) -> RunResult:
    _validate_reasoning_effort(model, reasoning_effort)
    workspace_dir = os.path.abspath(workspace_dir)
    write_agent_files(workspace_dir, system_prompt_path, filename='CLAUDE.md')  # claude's native memory file
    _append_claude_notes(workspace_dir)
    settings_path = _write_claude_hooks(workspace_dir)
    write_task_instruction(workspace_dir, instruction)
    env = _claude_env(workspace_dir, model, bash_timeout_ms)

    binary = claude_binary()
    if binary != 'claude':
        env['INGEST_CLAUDE_BIN'] = binary  # containerize_agent_cmd bind-mounts it at this same path
    cmd = [
        binary, '--print', '--verbose', '--output-format', 'stream-json',
        '--dangerously-skip-permissions',  # the agent must run docker build and docker run
        '--disallowedTools', 'WebSearch',  # a server-side tool: a self-hosted endpoint does not provide it
        '--settings', settings_path,  # the workspace is mounted at the same path inside the container
    ]
    if model:
        cmd += ['--model', model]
    cmd += _extra_args()
    if _effort_drops_thinking(model):
        # DeepSeek thinks by default; --effort (or an inherited CLAUDE_CODE_EFFORT_LEVEL) turns it off.
        env.pop('CLAUDE_CODE_EFFORT_LEVEL', None)
    elif reasoning_effort is not None:
        cmd += ['--effort', reasoning_effort]
        # our setting wins over an inherited one
        env['CLAUDE_CODE_EFFORT_LEVEL'] = reasoning_effort
    if resume_session:
        cmd += ['--resume', resume_session]   # the session is under HOME (<workspace>/.agent_home), mounted with it
    cmd += ['--', TASK_INSTRUCTION]
    logger.info('Running claude in %s (model=%s, effort=%s, timeout=%ss)',
                workspace_dir, model or '(configured default)',
                reasoning_effort or '(configured default)', timeout)

    events, return_code, _ = stream_agent_process(cmd, workspace_dir, env, log_path, timeout, _CLI_HINT)
    return RunResult(return_code, transcript_usage(events))


def _validate_reasoning_effort(model: str, effort: str | None) -> None:
    if effort is None:
        return
    levels = ('low', 'medium', 'high', 'xhigh', 'max')
    # GLM's template silently turns unsupported values (including medium) into max.
    if model.lower().rsplit('/', 1)[-1] == 'glm-5.3-flash':
        levels = ('low', 'high', 'max')
    if effort not in levels:
        raise ValueError(f'Invalid reasoning effort {effort!r} for {model or "Claude Code"}; '
                         f'expected one of {", ".join(levels)}')


def _effort_drops_thinking(model: str) -> bool:
    """Models whose thinking an effort level switches off instead of scaling."""
    return 'deepseek' in model.lower()


_CLAUDE_NOTES = """

## Claude Code specifics

- Run builds and tests in the foreground. Never set `run_in_background`, and never wait with `sleep`; a hook rejects both.
- Every Bash call starts in the workspace directory: a `cd` does not carry over to the next call, so write `cd <dir> && <command>`.
- If the harness moves a long command to the background, wait for it with the `TaskOutput` tool, then continue.
"""

_GUARD_SCRIPT = '''#!/usr/bin/env python3
"""PreToolUse hook: reject backgrounded Bash calls and sleep-polling (exit 2 blocks; stderr goes to the model)."""
import json, re, sys

inp = (json.load(sys.stdin) or {}).get('tool_input') or {}
cmd = ' '.join(str(inp.get('command') or '').split())
LEADING_SLEEP = r'^(?:cd [^&;|]+\\s*(?:&&|;)\\s*)*(?:timeout \\S+\\s+|nohup\\s+)?sleep\\b'
reason = None
if inp.get('run_in_background'):
    reason = 'run_in_background is disabled here: run the command in the foreground and wait for it.'
elif re.match(LEADING_SLEEP, cmd) or re.search(r'\\bsleep\\s+(?:[6-9]\\d|\\d{3,})\\b', cmd):
    reason = ('sleep-polling is disabled here: do not wait with sleep; if a command was moved to the '
              'background, wait for it with the TaskOutput tool.')
if reason:
    print(reason, file=sys.stderr)
    sys.exit(2)
'''


def _append_claude_notes(workspace_dir: str) -> None:
    """Scaffold-specific rules go under the shared prompt in CLAUDE.md (created if no prompt was given)."""
    with open(os.path.join(workspace_dir, 'CLAUDE.md'), 'a', encoding='utf-8') as handle:
        handle.write(_CLAUDE_NOTES)


def _write_claude_hooks(workspace_dir: str) -> str:
    """Settings with a PreToolUse guard against backgrounding and sleep-polling; returns its path.
    Kept under .agent_home (loaded via --settings) so a repo's own .claude/ is never overwritten."""
    hooks_dir = Path(workspace_dir, '.agent_home', 'claude')
    hooks_dir.mkdir(parents=True, exist_ok=True)
    guard = hooks_dir / 'guard_bash.py'
    guard.write_text(_GUARD_SCRIPT, encoding='utf-8')
    settings = hooks_dir / 'settings.json'
    settings.write_text(json.dumps({'hooks': {'PreToolUse': [{'matcher': 'Bash', 'hooks': [
        {'type': 'command', 'command': f'python3 {guard}'}]}]}}, indent=2), encoding='utf-8')
    return str(settings)


def _claude_env(workspace_dir: str, model: str, bash_timeout_ms: int) -> dict[str, str]:
    """The agent's environment plus what the claude CLI itself reads."""
    env = build_agent_env(extra_prefixes=('CLAUDE_', 'ANTHROPIC_'), workspace_dir=workspace_dir)
    env.pop('CODEX_HOME', None)  # never mount codex auth into a claudecode agent container
    env['IS_SANDBOX'] = '1'  # allow --dangerously-skip-permissions as the container's root user
    env.setdefault('CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC', '1')
    env.setdefault('DISABLE_AUTOUPDATER', '1')   # the binary is bind-mounted read-only
    # every Bash call starts in the workspace: a `cd` that carried over would add a system message, which breaks the
    # prefix cache of endpoints that merge it into the leading system block
    env.setdefault('CLAUDE_BASH_MAINTAIN_PROJECT_WORKING_DIR', '1')
    # MAX too, else the agent's own longer per-call requests are capped at the default.
    env['BASH_DEFAULT_TIMEOUT_MS'] = str(bash_timeout_ms)
    env['BASH_MAX_TIMEOUT_MS'] = str(bash_timeout_ms)
    if model:
        # Claude Code's background requests go to the same model
        env.setdefault('ANTHROPIC_DEFAULT_HAIKU_MODEL', model)
        env.setdefault('ANTHROPIC_SMALL_FAST_MODEL', model)
    return env


def _extra_args() -> list[str]:
    """CLAUDE_EXTRA_ARGS: JSON list of raw CLI args appended before the prompt."""
    raw = os.environ.get('CLAUDE_EXTRA_ARGS', '')
    return [str(arg) for arg in json.loads(raw)] if raw else []


def transcript_usage(events: Iterable[object]) -> dict[str, int]:
    """Tokens of a Claude Code transcript, by TOKEN_FIELDS; the input counts both cache legs. A `result` record holds
    the cumulative usage of one `claude -p` process, and a resumed session has several: they are added up. The calls
    made after the last `result` (a process killed before it reported) come from their `assistant` records, once per
    message id."""
    spent = dict.fromkeys(TOKEN_FIELDS, 0)
    unreported: dict[str, dict] = {}   # message id -> usage of the calls since the last `result`
    for position, record in enumerate(events):
        kind = record.get('type') if isinstance(record, dict) else None
        if kind == 'result' and isinstance(record.get('usage'), dict):
            _count(spent, record['usage'])
            unreported.clear()
        elif kind == 'assistant':
            message = record.get('message')
            if isinstance(message, dict) and isinstance(message.get('usage'), dict):
                unreported[str(message.get('id') or f'event-{position}')] = message['usage']
    for usage in unreported.values():
        _count(spent, usage)
    return spent


def _count(spent: dict[str, int], usage: dict) -> None:
    """Add one usage block of the Messages API: its input is the uncached part, the cache reads and the cache writes."""
    cache_read = usage.get('cache_read_input_tokens') or 0
    cache_written = usage.get('cache_creation_input_tokens') or 0
    spent['input_tokens'] += (usage.get('input_tokens') or 0) + cache_read + cache_written
    spent['cached_input_tokens'] += cache_read
    spent['output_tokens'] += usage.get('output_tokens') or 0
    details = usage.get('output_tokens_details')
    spent['reasoning_output_tokens'] += (details.get('thinking_tokens') or 0) if isinstance(details, dict) else 0
