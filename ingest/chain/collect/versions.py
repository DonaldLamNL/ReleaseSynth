"""Version tags and changelog slicing; a version is a `packaging.version.Version` throughout."""

from __future__ import annotations

import re
from collections.abc import Iterator

from packaging.version import InvalidVersion, Version, parse

_VERSION_TOKEN_RE = re.compile(r'v?\d+(?:[._-]\d+)+')  # digit runs only; meaning comes from Version
_UNDERLINE_CHARS = set('-=~^')


def parse_tag(text: str) -> Version | None:
    """`parse()` with InvalidVersion -> None: whatever PEP 440 cannot read is not a version."""
    try:
        return parse(text.strip())
    except InvalidVersion:
        return None


def version_text(version: Version) -> str:
    """The one on-disk/log format: release padded to three parts ('2.0' -> '2.0.0'), then Version's own
    pre/post/dev/local suffixes ('2.0.0rc1', '2.0.0.post1'). An epoch is not written."""
    release = list(version.release) + [0] * max(0, 3 - len(version.release))
    text = '.'.join(str(part) for part in release)
    if version.pre is not None:
        text += f'{version.pre[0]}{version.pre[1]}'
    if version.post is not None:
        text += f'.post{version.post}'
    if version.dev is not None:
        text += f'.dev{version.dev}'
    if version.local:
        text += f'+{version.local}'
    return text


def versions_in(text: str) -> list[Version]:
    """Every version-looking token of a file name or header line, parsed ('[2.0.0] - 2026-01-01' -> 2.0.0, 2026.1.1)."""
    found = []
    for match in _VERSION_TOKEN_RE.finditer(text):
        version = parse_tag(match.group(0).replace('_', '.').replace('-', '.'))
        if version is not None:
            found.append(version)
    return found


def tag_family(tags: list[str], min_share: float = 0.8) -> str | None:
    """When a repo's tags do not parse as-is (sqlalchemy rel_2_0_50, akshare release-v1.18.92), the
    prefix before the version token shared by >= `min_share` of tags; None if no single family."""
    prefixes: dict[str, int] = {}
    for tag in tags:
        match = _VERSION_TOKEN_RE.search(tag)
        if match:
            prefixes[tag[:match.start()]] = prefixes.get(tag[:match.start()], 0) + 1
    if not prefixes:
        return None
    prefix, count = max(prefixes.items(), key=lambda item: item[1])
    return prefix if count >= min_share * len(tags) else None


def parse_family_tag(tag: str, family: str) -> Version | None:
    """The version of a tag inside its family: the prefix stripped, underscores as dots (rel_2_1_0b3 -> 2.1.0b3)."""
    return parse_tag(tag[len(family):].replace('_', '.')) if tag.startswith(family) else None


def version_in_name(name: str) -> Version | None:
    """The version a docs file name carries (whatsnew/v1.0.rst, release/2.0.0-notes.rst), else None."""
    found = versions_in(name)
    return found[0] if found else None


def _is_underline(line: str) -> bool:
    stripped = line.strip()
    return len(stripped) >= 3 and len(set(stripped)) == 1 and stripped[0] in _UNDERLINE_CHARS


def _headers(lines: list[str]) -> Iterator[tuple[int, str]]:
    """(line index, header text) for markdown '#' headers and rst underlined titles."""
    for index, line in enumerate(lines):
        if line.startswith('#'):
            yield index, line.lstrip('#').strip()
        elif line.strip() and not _is_underline(line) and index + 1 < len(lines) and _is_underline(lines[index + 1]):
            yield index, line.strip()


def belongs_to(version: Version, target: Version) -> bool:
    """`version` is `target` itself or one of its pre-releases (2.0b3 -> 2.0.0); post releases are not."""
    if version == target:
        return True
    return version.pre is not None and version.post is None and Version(version.base_version) == Version(target.base_version)


def slice_changelog(text: str, version: str | Version) -> str:
    """Sections of a cumulative changelog whose header names `version` or one of its pre-releases
    (PEP 440 equality: 'Scrapy 2.0 (2020-03-03)' is 2.0.0). Each runs to the next versioned header."""
    target = version if isinstance(version, Version) else parse_tag(version)
    if target is None:
        return ''
    lines = text.splitlines()
    headers = list(_headers(lines))
    sections = []
    for position, (start, header) in enumerate(headers):
        if not any(belongs_to(v, target) for v in versions_in(header)):
            continue
        end = next((index for index, later in headers[position + 1:] if versions_in(later)), len(lines))
        sections.append('\n'.join(lines[start:end]).strip())
    return '\n\n'.join(sections)
