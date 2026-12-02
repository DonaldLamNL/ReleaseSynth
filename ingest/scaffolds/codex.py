"""Codex scaffold: CLI invocation and transcript token parsing (codex-cli >= 0.143)."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Iterable
from pathlib import Path

from ingest.scaffolds.runner import (
    RunResult,
    TASK_INSTRUCTION,
    TOKEN_FIELDS,
    build_agent_env,
    codex_provider_from_env,
    stream_agent_process,
    write_agent_files,
    write_task_instruction,
)

logger = logging.getLogger(__name__)

_CLI_HINT = (
    "The 'codex' CLI is not installed or not on PATH. "
    'Install it (https://developers.openai.com/codex/cli) before running an agent stage.'
)


def run_codex(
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
    """bash_timeout_ms is accepted for signature parity; codex has no per-command timeout knob."""
    workspace_dir = os.path.abspath(workspace_dir)  # --cd resolves against the subprocess cwd
    write_agent_files(workspace_dir, system_prompt_path)  # codex reads AGENTS.md natively
    write_task_instruction(workspace_dir, instruction)
    provider = codex_provider_from_env()
    env = build_agent_env(extra_prefixes=('CODEX_', 'OPENAI_'),
                          extra_keys=(provider.env_key,) if provider else (),
                          workspace_dir=workspace_dir)

    cmd = [
        'codex', 'exec',
        '--json',
        '--skip-git-repo-check',  # the workspace is not a git repository
        '--dangerously-bypass-approvals-and-sandbox',  # the agent must run docker build and docker run
        '--cd', workspace_dir,
    ]
    if resume_session:
        cmd[2:2] = ['resume']
        cd = cmd.index('--cd')
        del cmd[cd:cd + 2]
    if model:
        cmd += ['--model', model]
    if reasoning_effort:
        cmd += ['-c', f'model_reasoning_effort="{reasoning_effort}"']
    if provider:
        cmd += provider.config_args()  # service_tier is an OpenAI-only knob; leave it off
        if model.lower().rsplit('/', 1)[-1] == 'glm-5.3-flash':
            # codex's fallback model metadata clips tool output to about 10 KB, which can cut a long patch in the middle
            cmd += ['-c', 'tool_output_token_limit=24000']
    else:
        # never the `fast` service tier of a user's ~/.codex/config.toml
        cmd += ['-c', 'service_tier="default"']
    cmd += _extra_config_args()
    if resume_session:
        cmd.append(resume_session)
    cmd.append(TASK_INSTRUCTION)
    logger.info('Running codex in %s (model=%s, timeout=%ss)', workspace_dir, model or '(configured default)', timeout)

    events, return_code, _ = stream_agent_process(cmd, workspace_dir, env, log_path, timeout, _CLI_HINT)
    return RunResult(return_code, transcript_usage(events))


def _extra_config_args() -> list[str]:
    """CODEX_EXTRA_CONFIG: JSON list of raw `key=value` overrides, each passed as -c."""
    raw = os.environ.get('CODEX_EXTRA_CONFIG', '')
    if not raw:
        return []
    return [arg for override in json.loads(raw) for arg in ('-c', str(override))]


def transcript_usage(events: Iterable[object]) -> dict[str, int]:
    """Tokens of a codex transcript, by TOKEN_FIELDS. The `usage` of every completed turn is added up; a transcript
    without any is read from its `token_count` records, which are cumulative, so the last value of each field stands."""
    per_turn = dict.fromkeys(TOKEN_FIELDS, 0)
    cumulative = dict.fromkeys(TOKEN_FIELDS, 0)
    for record in (event for event in events if isinstance(event, dict)):
        turn = record.get('usage')
        if isinstance(turn, dict):
            for name in TOKEN_FIELDS:
                per_turn[name] += turn.get(name) or 0
            continue
        counts = record.get('msg')
        if isinstance(counts, dict) and counts.get('type') == 'token_count':
            for level in ('info', 'total_token_usage'):   # either wrapper may be absent
                if isinstance(counts.get(level), dict):
                    counts = counts[level]
            for name in TOKEN_FIELDS:
                cumulative[name] = counts.get(name) or cumulative[name]
    return per_turn if per_turn['input_tokens'] or per_turn['output_tokens'] else cumulative
