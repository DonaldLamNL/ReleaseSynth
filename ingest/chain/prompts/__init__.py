"""Render chain prompts as plain text, with missing template variables rejected."""

from pathlib import Path
from typing import Any

from jinja2 import Environment, PackageLoader, StrictUndefined

_ENV = Environment(loader=PackageLoader('ingest.chain', 'prompts'), undefined=StrictUndefined, autoescape=False,
                   trim_blocks=True, lstrip_blocks=True, keep_trailing_newline=True)


def render_template(name: str, **context: Any) -> str:
    return _ENV.get_template(name).render(**context)


def write_system_prompt(name: str, path: Path, **context: Any) -> Path:
    """Write the rendered system prompt to `path`; the scaffold copies that file into AGENTS.md or CLAUDE.md."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_template(name, **context), encoding='utf-8')
    return path
