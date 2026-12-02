"""Portable repository and version-transition records."""

from __future__ import annotations

from ingest.chain.collect.versions import parse_tag, version_text


def transition_id(repo: str, from_version: str, to_version: str) -> str:
    return f'{repo.replace("/", "__")}_{from_version}_{to_version}'


def version_bump(a: str, b: str) -> str:
    before, after = parse_tag(a), parse_tag(b)
    if before is None or after is None or after <= before:
        raise ValueError(f'invalid version transition: {a} -> {b}')
    return 'major' if before.major != after.major else 'minor' if before.minor != after.minor else 'micro'


def seed_row(row: dict, metadata: dict | None = None) -> dict:
    """Normalize one collected transition (a chain_transitions.jsonl row)."""
    metadata = metadata or {}
    versions = []
    for side in ('from', 'to'):
        value = row.get(f'{side}_version') or row.get(f'{side}_tag')
        parsed = parse_tag(value or '')
        if parsed is None:
            raise ValueError(f'missing or invalid {side}_version for {row["repo"]}')
        versions.append(version_text(parsed))
    a, b = versions
    repo = row['repo']
    profile = dict(row.get('profile') or metadata.get('profile') or {})
    profile.pop('topic', None)
    profile.pop('topics', None)
    topics = metadata.get('topics', row.get('topics', (row.get('profile') or {}).get('topics', [])))
    result = {
        'instance_id': transition_id(repo, a, b), 'repo': repo, 'link': f'https://github.com/{repo}',
        'language': metadata.get('language') or row.get('language') or None,
        'stars': metadata.get('stars') if metadata.get('stars') is not None else row.get('stars'),
        'topics': list(topics or []),
        'from_tag': row['from_tag'], 'to_tag': row['to_tag'],
        'from_version': a, 'to_version': b,
        'from_sha': row.get('from_sha'), 'to_sha': row.get('to_sha'),
        'from_date': row.get('from_date'), 'to_date': row.get('to_date'),
        'versions_in_range': row.get('versions_in_range') or [b],
        'bump': version_bump(a, b), 'profile': profile,
        'notes_text': row.get('notes_text', ''), 'notes_sources': row.get('notes_sources', []),
        'diff_stats': row.get('diff_stats') or row.get('stats'),
    }
    return result


def portable_repo(row: dict) -> dict:
    return {'repo': row['repo'], 'link': f'https://github.com/{row["repo"]}',
            **{key: value for key, value in row.items() if key not in ('repo', 'link', 'mirror')}}
