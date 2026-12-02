import pytest

from ingest.chain.schema import portable_repo, seed_row, version_bump


@pytest.mark.parametrize('a,b,bump', [('1.9.0', '2.0.0', 'major'), ('2.0.0', '2.1.0', 'minor'),
                                      ('2.1.0', '2.1.1', 'micro')])
def test_bump_names(a, b, bump):
    assert version_bump(a, b) == bump


def test_transition_row_is_portable_and_carries_no_stage_results():
    changes = [{'id': 'change_1', 'original': 'A fix.', 'extend': 'Fix parsing.', 'github': [], 'type': ['fix']}]
    row = seed_row({'repo': 'acme/lib', 'from_tag': 'v1.9', 'to_tag': 'v2.0',
                    'from_sha': 'a' * 40, 'to_sha': 'b' * 40, 'kind': 'major', 'mirror': '/machine/repo.git',
                    'tags_in_range': ['v2.0'], 'triage': {'model': 'old'}, 'stats': {'files': 3},
                    'notes_text': 'A fix.', 'changes': changes},
                   {'language': 'Python', 'stars': 0, 'topics': ['database']})
    assert row['instance_id'] == 'acme__lib_1.9.0_2.0.0'
    assert list(row)[:3] == ['instance_id', 'repo', 'link']
    assert row['link'] == 'https://github.com/acme/lib'
    assert row['stars'] == 0 and row['topics'] == ['database']
    assert row['diff_stats'] == {'files': 3} and not {'extraction', 'matching', 'changes'} & row.keys()   # results live in chain_seed.db
    assert row['from_sha'] == 'a' * 40 and row['to_sha'] == 'b' * 40
    assert not {'mirror', 'kind', 'tags_in_range', 'triage', 'stats'} & row.keys()


def test_repo_link_follows_repo_and_drops_local_path():
    row = portable_repo({'stars': 1, 'repo': 'acme/lib', 'mirror': '/machine/repo.git', 'link': 'old'})
    assert list(row)[:2] == ['repo', 'link']
    assert row == {'repo': 'acme/lib', 'link': 'https://github.com/acme/lib', 'stars': 1}


def test_missing_repo_metadata_is_not_silently_accepted():
    from ingest.chain.collect.repos import ensure_metadata
    with pytest.raises(ValueError, match='metadata is required'):
        ensure_metadata({'repo': 'acme/lib', 'language': '', 'stars': None})

    class Client:
        def rest_json(self, path):
            return {'language': 'Zig', 'stargazers_count': 0, 'topics': ['compiler']}

    row = ensure_metadata({'repo': 'acme/lib'}, Client())
    assert row['language'] == 'zig' and row['stars'] == 0   # GitHub's own name for the language, lower-cased
    assert row['topics'] == ['compiler']
