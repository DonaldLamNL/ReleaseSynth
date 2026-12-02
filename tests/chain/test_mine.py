import json
import os
import subprocess
from pathlib import Path

import pytest

from ingest.chain.collect.mine import (MineConfig, assemble_notes, classify_path, diff_stats, docs_tree_notes,
                                       gate, mine_transitions, select_transitions)
from ingest.chain.store import SEED_DB, SUCCESS, FAILED, ChainFiles, SeedDB
from ingest.utils import gitmirror


def _git(cwd, *args, date=None):
    env = dict(os.environ, GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@t', GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@t')
    if date:
        env['GIT_AUTHOR_DATE'] = env['GIT_COMMITTER_DATE'] = date
    subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True, env=env)


def _commit(work, files: dict, tag: str, date: str):
    for name, text in files.items():
        path = work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(work, 'add', '-A'); _git(work, 'commit', '-q', '-m', tag, date=date); _git(work, 'tag', tag, date=date)


@pytest.fixture(autouse=True)
def extraction_agent(monkeypatch):
    from ingest.chain.extract import fill_workspace

    def run(codebase, note_path, workspace, **kwargs):
        fill_workspace(codebase, note_path, workspace, kwargs['ref'], kwargs['from_ref'], kwargs['repository'])
        note = note_path.read_text()
        row = {'id': 'change_1', 'original': note.splitlines()[-1], 'extend': 'The core adds a new engine.',
               'github': [], 'type': ['feature']}
        (workspace / 'changes.jsonl').write_text(json.dumps(row) + '\n')
        return {'success': True, 'changes': 1, 'errors': []}

    monkeypatch.setattr('ingest.chain.extract.extract_changes', run)


@pytest.fixture
def mirror(tmp_path):
    work = tmp_path / 'work'; work.mkdir()
    _git(work, 'init', '-q', '-b', 'main')
    _commit(work, {'setup.py': 'from setuptools import setup, Extension\nsetup(ext_modules=[Extension("x", ["x.c"])])\n',
                   'x.c': 'int a;\n', 'pkg/core.py': 'A = 1\n'}, 'v1.0.0', '2020-01-01T00:00:00Z')
    _commit(work, {'pkg/core.py': 'A = 2\n'}, 'v1.1.0', '2021-01-01T00:00:00Z')
    big = '\n'.join(f'def f{i}():\n    return {i}' for i in range(200)) + '\n'
    _commit(work, {'pkg/core.py': big, 'pkg/new1.py': big, 'pkg/new2.py': big, 'pkg/new3.py': big, 'pkg/new4.py': big,
                   'tests/test_core.py': 'def test():\n    pass\n' * 50, 'vendor/lib.js': 'x\n' * 500,
                   'doc/source/whatsnew/v2.0.0.rst': 'What is new in 2.0.0\n' + 'A brand new engine and API with faster parsing.\n' * 40,
                   'CHANGELOG.md': '## 2.0.0\n' + '- new engine with a much faster core and a cleaner API surface\n' * 6 + '\n## 1.1.0\n' + '- old release with small fixes and documentation updates only\n' * 6}, 'v2.0.0', '2022-06-01T00:00:00Z')
    _commit(work, {'pkg/core.py': big + '# backport\n'}, 'v1.1.1', '2022-09-01T00:00:00Z')  # released after 2.0.0
    _git(work, 'checkout', '-q', 'v2.0.0')
    root = tmp_path / 'mirrors'; root.mkdir()
    _git(root, 'clone', '-q', '--mirror', str(work), 'acme_widget.git')
    return root


def test_tags_and_transition_selection_skips_backports(mirror):
    m = gitmirror.mirror_path(mirror, 'acme/widget')
    tags = gitmirror.list_tags(m)
    assert [t['tag'] for t in tags] == ['v1.0.0', 'v1.1.0', 'v2.0.0', 'v1.1.1']
    cands = select_transitions(tags)
    assert cands[0]['to_tag'] == 'v2.0.0' and cands[0]['from_tag'] == 'v1.1.0' and cands[0]['bump'] == 'major'
    assert cands[1]['to_tag'] == 'v1.0.0' and cands[1]['reason'] == 'no_predecessor'
    assert cands[0]['versions_in_range'] == ['2.0.0']  # v1.1.1 (backport dated after 2.0.0) excluded
    assert cands[0]['to_version'] == '2.0.0' and cands[0]['from_version'] == '1.1.0'  # canonical strings in output


def test_notes_from_docs_tree_and_changelog(mirror):
    m = gitmirror.mirror_path(mirror, 'acme/widget')
    found = docs_tree_notes(m, 'v2.0.0', ['2.0.0'])
    assert found and found[0][0] == 'docs-tree:doc/source/whatsnew/v2.0.0.rst' and 'brand new engine' in found[0][1]
    text, sources = assemble_notes(m, 'acme/widget', 'v2.0.0', client=None, cap=60_000, versions=['2.0.0'])
    assert 'docs-tree:doc/source/whatsnew/v2.0.0.rst' in sources and text.startswith('## docs-tree')
    # a cumulative root changelog is a docs-tree source too (sections per version in range)
    sources = [s for s, _ in docs_tree_notes(m, 'v2.0.0', ['1.1.0', '2.0.0'])]
    assert 'docs-tree:doc/source/whatsnew/v2.0.0.rst' in sources


def test_diff_stats_classification(mirror):
    m = gitmirror.mirror_path(mirror, 'acme/widget')
    stats = diff_stats(m, 'v1.1.0', 'v2.0.0')
    assert stats['diff_files'] == 6 and stats['diff_loc'] > stats['lines_of_changes'] > 2000   # 5 code + 1 test file; vendor and docs excluded
    assert stats['code_lines'] >= 1000 and stats['files_by_kind']['code'] == 5
    assert stats['files_by_kind']['tests'] == 1 and stats['files_by_kind']['vendor'] == 1 and stats['files_by_kind']['docs'] == 2
    assert stats['commits'] == 1
    assert classify_path('vendor/x.js') == 'vendor' and classify_path('src/a.c') == 'code'


def test_gate_reasons():
    repo_row = {'repo': 'acme/widget', 'profile': {'build_systems': ['python'], 'friction_tier': 'low'}}
    config = MineConfig(root=Path('x'), mirror_root=Path('y'), blocklist=frozenset({'acme/widget'}), min_tier='mid')
    reasons = gate(repo_row, {'reason': None}, {'code_lines': 10, 'files': 2, 'files_by_kind': {'code': 1}}, 50, config)
    assert set(reasons) == {'blocklisted', 'tier_below_min', 'no_notes', 'diff_too_small'}


def test_collect_end_to_end_writes_the_layers(mirror, tmp_path):
    from ingest.chain.collect.repos import build_profile
    m = gitmirror.mirror_path(mirror, 'acme/widget')
    repo_row = {'repo': 'acme/widget', 'language': 'python', 'stars': 10, 'topics': [], 'tags': gitmirror.list_tags(m),
                'profile': build_profile(m, 'v2.0.0')}
    assert repo_row['profile']['friction_tier'] == 'high'  # ext_modules + a .c file
    root = tmp_path / 'data'
    summary = mine_transitions([repo_row], MineConfig(root=root, mirror_root=mirror, min_code_files=3))
    assert summary['kept'] == 1 and summary['dropped'] == {'no_predecessor': 1}
    files = ChainFiles(root)
    kept, = files.latest('transitions').values()
    assert kept['from_tag'] == 'v1.1.0' and kept['to_tag'] == 'v2.0.0' and 'extraction' not in kept and 'matching' not in kept
    assert 'brand new engine' in kept['notes_text'] and kept['diff_stats']['code_lines'] >= 1000
    stats = kept['diff_stats']   # source files only: vendor/lib.js (500 lines) and the docs are not counted
    assert stats['diff_files'] == 6 and 2000 < stats['lines_of_changes'] < stats['diff_loc'] and 'large' not in stats
    assert len(list(files.rows('dropped'))) == 1



def test_slice_changelog_with_project_prefix():
    from ingest.chain.collect.versions import slice_changelog
    text = "Release notes\n=============\n\nScrapy 2.0.0 (2020-03-03)\n-------------------------\n\nHighlights:\n\n* Python 2 removed\n\nScrapy 1.8.0 (2019-10-28)\n-------------------------\n\n* old stuff\n"
    section = slice_changelog(text, '2.0.0')
    assert section.startswith('Scrapy 2.0.0') and 'Python 2 removed' in section and 'old stuff' not in section
    md = "## Scrapy 2.0.0\n- a\n- b\n## Scrapy 1.8.0\n- c\n"
    assert slice_changelog(md, '2.0.0') == '## Scrapy 2.0.0\n- a\n- b'


def test_thin_notes_gate():
    repo_row = {'repo': 'acme/widget', 'profile': {'build_systems': ['python'], 'friction_tier': 'high'}}
    config = MineConfig(root=Path('x'), mirror_root=Path('y'))
    stats = {'code_lines': 5000, 'files': 50, 'files_by_kind': {'code': 20}}
    assert gate(repo_row, {'reason': None}, stats, 700, config) == ['thin_notes']
    assert gate(repo_row, {'reason': None}, stats, 5000, config) == []


def test_list_repo_gate():
    repo_row = {'repo': 'x/antigravity-awesome-skills', 'profile': {'build_systems': ['python'], 'friction_tier': 'low'}}
    assert 'list_repo' in gate(repo_row, {'reason': None}, None, 5000, MineConfig(root=Path('x'), mirror_root=Path('y')))


def test_major_rule_is_uniform_and_date_ordered():
    # calver-looking tags are just majors: first release of each year vs the predecessor
    tags = [{'tag': '2023.01.0', 'date': '2023-01-05', 'sha': 'a'}, {'tag': '2023.06.0', 'date': '2023-06-05', 'sha': 'b'},
            {'tag': '2024.01.0', 'date': '2024-01-05', 'sha': 'c'}, {'tag': '2024.03.0', 'date': '2024-03-05', 'sha': 'd'}]
    cands = select_transitions(tags)
    assert (cands[0]['from_tag'], cands[0]['to_tag'], cands[0]['bump']) == ('2023.06.0', '2024.01.0', 'major')
    assert cands[0]['versions_in_range'] == ['2024.1.0'] and cands[1]['reason'] == 'no_predecessor'
    # superset-like: a 2020/2021 calver era then semver 5.x/6.x -> newest by DATE first, majors untouched
    tags = [{'tag': '0.38.0', 'date': '2020-08-01', 'sha': 'a'}, {'tag': 'v2020.51.0', 'date': '2020-12-20', 'sha': 'b'},
            {'tag': 'v2021.41.0', 'date': '2021-10-10', 'sha': 'c'}, {'tag': '1.0.0', 'date': '2021-01-20', 'sha': 'd'},
            {'tag': '5.0.0', 'date': '2025-04-01', 'sha': 'e'}, {'tag': '6.0.0', 'date': '2025-11-01', 'sha': 'f'},
            {'tag': '6.1.0', 'date': '2026-02-01', 'sha': 'g'}]
    cands = select_transitions(tags)
    assert [(c['from_tag'], c['to_tag']) for c in cands[:2]] == [('5.0.0', '6.0.0'), ('1.0.0', '5.0.0')]
    # two-digit years (black): plain majors too
    tags = [{'tag': '24.10.0', 'date': '2024-10-07', 'sha': 'a'}, {'tag': '25.1.0', 'date': '2025-01-29', 'sha': 'b'},
            {'tag': '25.12.0', 'date': '2025-12-06', 'sha': 'c'}, {'tag': '26.1.0', 'date': '2026-01-15', 'sha': 'd'}]
    cands = select_transitions(tags)
    assert (cands[0]['from_tag'], cands[0]['to_tag']) == ('25.12.0', '26.1.0') and (cands[1]['from_tag'], cands[1]['to_tag']) == ('24.10.0', '25.1.0')


def test_release_matching_by_base_version():
    from ingest.chain.collect.mine import release_notes
    releases = [{'tag_name': 'v2.0.0rc1', 'body': 'rc notes', 'published_at': '2023-03-01'},
                {'tag_name': 'v2.0a1', 'body': 'alpha notes', 'published_at': '2023-01-15'},
                {'tag_name': '2.0.0-beta1', 'body': 'beta notes', 'published_at': '2023-02-01'},
                {'tag_name': 'v2.0.0', 'body': 'final notes', 'published_at': '2023-04-01'},
                {'tag_name': 'v2.0.1', 'body': 'patch notes', 'published_at': '2023-05-01'},
                {'tag_name': '2.0.0.post1', 'body': 'post notes', 'published_at': '2023-04-15'},
                {'tag_name': 'nightly', 'body': 'x', 'published_at': '2023-05-02'}]
    got = release_notes(releases, '2.0.0')
    assert [s for s, _ in got] == ['release:v2.0a1', 'release:2.0.0-beta1', 'release:v2.0.0rc1', 'release:v2.0.0']  # v2.0a1 belongs to 2.0.0
    bodies = ' '.join(b for _, b in got)
    assert 'patch notes' not in bodies and 'post notes' not in bodies  # 2.0.1 and 2.0.0.post1 are later versions


def test_post_release_is_a_later_final_not_the_first_of_its_major():
    from ingest.chain.collect.mine import finals
    tags = [{'tag': 'v1.9.0', 'date': '2022-01-01', 'sha': 'a'}, {'tag': 'v2.0.0.post1', 'date': '2022-06-10', 'sha': 'b'},
            {'tag': 'v2.0.0', 'date': '2022-06-01', 'sha': 'c'}, {'tag': 'v2.0.0rc1', 'date': '2022-05-01', 'sha': 'd'}]
    rows = finals(tags)
    assert [r['tag'] for r in rows] == ['v1.9.0', 'v2.0.0', 'v2.0.0.post1']  # rc dropped, post kept and ordered after
    cands = select_transitions(tags)
    assert (cands[0]['from_tag'], cands[0]['to_tag']) == ('v1.9.0', 'v2.0.0') and cands[0]['versions_in_range'] == ['2.0.0']


def test_docs_file_matching_uses_version_equality(mirror):
    m = gitmirror.mirror_path(mirror, 'acme/widget')
    assert docs_tree_notes(m, 'v2.0.0', ['2.0'])[0][0].endswith('v2.0.0.rst')  # 2.0 == 2.0.0
    assert docs_tree_notes(m, 'v2.0.0', ['2.0.1']) == [] or all('CHANGELOG' in s for s, _ in docs_tree_notes(m, 'v2.0.0', ['2.0.1']))


def test_tag_family_recovers_prefixed_tags_only_when_dominant():
    from ingest.chain.collect.mine import finals
    from ingest.chain.collect.versions import tag_family
    sqlalchemy = [{'tag': f'rel_2_0_{i}', 'date': f'2024-01-{i+1:02d}', 'sha': 'x'} for i in range(5)] + \
                 [{'tag': 'rel_2_1_0b3', 'date': '2024-02-01', 'sha': 'y'}]
    assert tag_family([t['tag'] for t in sqlalchemy]) == 'rel_'
    got = finals(sqlalchemy)
    assert [str(r['version']) for r in got] == ['2.0.0', '2.0.1', '2.0.2', '2.0.3', '2.0.4']  # b3 is a pre-release
    monorepo = [{'tag': 'langchain==1.3.13', 'date': '2026-01-01', 'sha': 'a'}, {'tag': 'langchain-core==0.3.4', 'date': '2026-01-02', 'sha': 'b'},
                {'tag': 'langchain-quickjs==0.3.4', 'date': '2026-01-03', 'sha': 'c'}]
    assert tag_family([t['tag'] for t in monorepo]) is None and finals(monorepo) == []
    plain = [{'tag': 'v1.0.0', 'date': '2020-01-01', 'sha': 'a'}, {'tag': 'v2.0.0', 'date': '2021-01-01', 'sha': 'b'}]
    assert [str(r['version']) for r in finals(plain)] == ['1.0.0', '2.0.0']  # untouched when tags parse as-is


def test_collect_resume_skips_done_and_records_repo_verdict_once(mirror, tmp_path):
    from ingest.chain.collect.repos import build_profile
    m = gitmirror.mirror_path(mirror, 'acme/widget')
    repo_row = {'repo': 'acme/widget', 'language': 'python', 'stars': 10, 'topics': [], 'tags': gitmirror.list_tags(m),
                'profile': build_profile(m, 'v2.0.0')}
    config = MineConfig(root=tmp_path / 'a', mirror_root=mirror, min_code_files=3)
    first = mine_transitions([repo_row], config)
    second = mine_transitions([repo_row], config)  # resume: nothing new to do
    assert first['kept'] == 1 and second['kept'] == 0 and second['already'] >= 1
    assert len(list(ChainFiles(config.root).rows('transitions'))) == 1
    blocked = MineConfig(root=tmp_path / 'b', mirror_root=mirror, blocklist=frozenset({'acme/widget'}))
    mine_transitions([repo_row], blocked); mine_transitions([repo_row], blocked)
    assert len(list(ChainFiles(blocked.root).rows('dropped'))) == 1  # one repo-level row, not two



def test_failed_extraction_is_recorded_and_retried_by_the_next_run(mirror, tmp_path, monkeypatch):
    from ingest.chain.collect.repos import build_profile
    from ingest.chain.stages import StageConfig, run_stages
    import ingest.chain.extract as extraction

    original = extraction.extract_changes
    m = gitmirror.mirror_path(mirror, 'acme/widget')
    repo = {'repo': 'acme/widget', 'language': 'Python', 'stars': 0, 'topics': ['parser'],
            'tags': gitmirror.list_tags(m), 'profile': build_profile(m, 'v2.0.0')}
    root = tmp_path / 'data'
    assert mine_transitions([repo], MineConfig(root=root, mirror_root=mirror))['kept'] == 1
    row, = ChainFiles(root).latest('transitions').values()
    assert row['notes_text'] and len(row['from_sha']) == len(row['to_sha']) == 40
    assert not {'triage', 'kind', 'tags_in_range', 'mirror'} & row.keys()
    stage = StageConfig(root=root, mirror_root=mirror, work_dir=tmp_path / 'runs')

    monkeypatch.setattr(extraction, 'extract_changes', lambda *a, **k: {'success': False, 'errors': ['invalid output']})
    assert run_stages(('extraction',), stage, poll_seconds=.01) == {'extraction': {FAILED: 1}}
    db = SeedDB(root / SEED_DB)
    before = db.get('extraction', row['instance_id'])
    assert before['status'] == FAILED and before['details']['reason'] == 'invalid output' and before['changes'] == []
    monkeypatch.setattr(extraction, 'extract_changes', original)
    assert run_stages(('extraction',), stage, poll_seconds=.01) == {'extraction': {SUCCESS: 1}}
    after = db.get('extraction', row['instance_id'])
    assert after['status'] == SUCCESS and after['changes'][0]['id'] == 'change_1'
    assert db.todo(('matching',)) == [row['instance_id']] and db.get('matching', row['instance_id'])['status'] is None



def test_notes_are_not_truncated_when_collecting(mirror):
    m = gitmirror.mirror_path(mirror, 'acme/widget')

    class Releases:
        def rest_json(self, path, params):
            return [{'tag_name': 'v2.0.0', 'body': 'X' * 80000 + ' LAST', 'published_at': '2022-06-01'}]

    text, _ = assemble_notes(m, 'acme/widget', 'v2.0.0', Releases(), None, ['2.0.0'])
    assert len(text) > 80000 and text.endswith(' LAST')


def test_incomplete_mirror_is_rebuilt(tmp_path, mirror):
    # a fake broken mirror of the fixture's source repo
    broken = tmp_path / 'mirrors' / 'acme_broken.git'
    broken.mkdir(parents=True)
    (broken / 'objects').mkdir()  # no HEAD: looks like a killed clone
    assert not gitmirror.healthy(broken) and gitmirror.healthy(gitmirror.mirror_path(mirror, 'acme/widget'))


def test_friction_tier_and_classification_for_rust_ruby_node():
    from ingest.chain.collect.repos import friction_tier
    assert friction_tier(['cargo'], 0, False, '') == 'high'            # rust: cargo is a compiled build
    assert friction_tier(['bundler', 'gem'], 0, False, '') == 'low'    # pure gem
    assert friction_tier(['bundler', 'gem'], 0, True, '') == 'high'    # ext/*/extconf.rb C extension
    assert friction_tier(['npm'], 0, False, '') == 'low'               # plain npm package
    assert friction_tier(['npm', 'tsc'], 0, False, '') == 'mid'        # TypeScript compile step
    assert friction_tier(['node-gyp', 'npm'], 0, False, '') == 'high'  # native addon
    assert friction_tier(['rake', 'gem'], 0, False, '') == 'mid'
    assert classify_path('spec/models/user_spec.rb') == 'tests'
    assert classify_path('src/index.test.ts') == 'tests' and classify_path('src/App.spec.tsx') == 'tests'
    assert classify_path('pnpm-lock.yaml') == 'vendor' and classify_path('Gemfile.lock') == 'vendor'
    assert classify_path('src/lib.rs') == 'code' and classify_path('lib/rails.rb') == 'code'


def test_a_finished_run_left_on_disk_is_reused_without_calling_the_agent(mirror, tmp_path, monkeypatch):
    from ingest.chain.extract import fill_workspace, agent_log_path
    from ingest.chain.schema import seed_row
    from ingest.chain.stages import StageConfig, extract_transition

    m = gitmirror.mirror_path(mirror, 'acme/widget')
    row = seed_row({'repo': 'acme/widget', 'from_tag': 'v1.1.0', 'to_tag': 'v2.0.0',
                    'notes_text': 'Add engine.',
                    'from_sha': gitmirror.git(['rev-parse', 'v1.1.0'], cwd=m).strip(),
                    'to_sha': gitmirror.git(['rev-parse', 'v2.0.0'], cwd=m).strip()})
    config = StageConfig(root=tmp_path, mirror_root=mirror, work_dir=tmp_path / 'runs')
    workspace = config.work_dir / row['instance_id'] / 'run-interrupted'
    note = tmp_path / 'note.md'
    note.write_text(row['notes_text'])
    fill_workspace(m, note, workspace, row['to_sha'], row['from_sha'])
    changes = [{'id': 'change_1', 'original': 'Add engine.', 'extend': 'Add engine.', 'github': [], 'type': ['feature']}]
    (workspace / 'changes.jsonl').write_text(json.dumps(changes[0]) + '\n')
    log = agent_log_path(workspace)
    log.parent.mkdir(exist_ok=True)
    log.write_text(json.dumps({'type': 'turn.completed'}) + '\n')
    monkeypatch.setattr('ingest.chain.extract.extract_changes', lambda *a, **k: pytest.fail('must recover without another model call'))
    status, details, result = extract_transition(row, m, config)
    assert status == SUCCESS and result == {'changes': changes} and details['usage'] is None



def test_collect_never_calls_the_model_and_extract_runs_from_its_output(mirror, tmp_path, monkeypatch):
    from ingest.chain.collect.repos import build_profile
    from ingest.chain.stages import StageConfig, run_stages
    import ingest.chain.extract as extraction

    original = extraction.extract_changes
    m = gitmirror.mirror_path(mirror, 'acme/widget')
    repo = {'repo': 'acme/widget', 'language': 'Python', 'stars': 1, 'topics': [],
            'tags': gitmirror.list_tags(m), 'profile': build_profile(m, 'v2.0.0')}
    config = MineConfig(root=tmp_path / 'data', mirror_root=mirror)
    monkeypatch.setattr(extraction, 'extract_changes', lambda *a, **k: pytest.fail('collect must not call the model'))
    assert mine_transitions([repo], config)['kept'] == 1
    monkeypatch.setattr(extraction, 'extract_changes', original)
    stage = StageConfig(root=config.root, mirror_root=mirror, work_dir=tmp_path / 'runs')
    assert run_stages(('extraction',), stage, poll_seconds=0.01) == {'extraction': {SUCCESS: 1}}
    assert mine_transitions([repo], config)['kept'] == 0
    assert run_stages(('extraction',), stage) == {'extraction': {}}



def test_a_watching_stage_picks_up_newly_collected_transitions_without_retrying_a_content_failure(tmp_path, monkeypatch):
    from ingest.chain import stages
    from ingest.chain.schema import seed_row
    import threading

    files = ChainFiles(tmp_path)
    row = seed_row({'repo': 'acme/widget', 'from_tag': 'v1', 'to_tag': 'v2',
                    'notes_text': 'Add engine.', 'from_sha': 'a' * 40, 'to_sha': 'b' * 40})
    files.append('transitions', row)
    started, calls = threading.Event(), []

    def failed(row, mirror, config):
        calls.append(row['instance_id'])
        started.set()
        return FAILED, stages._details(config, 'invalid output'), {'changes': []}

    monkeypatch.setattr(stages, 'extract_transition', failed)
    monkeypatch.setattr(stages.gitmirror, 'ensure_mirror', lambda *a, **k: tmp_path)
    monkeypatch.setattr(stages.gitmirror, 'has_ref', lambda *a: True)

    def producer():
        assert started.wait(5)
        files.append('transitions', dict(row, instance_id='new', notes_text='Another.'))

    thread = threading.Thread(target=producer)
    thread.start()
    result = stages.run_stages(('extraction',), stages.StageConfig(root=tmp_path, mirror_root=tmp_path, limit=2), watch=True, poll_seconds=0.01)
    thread.join()
    assert result == {'extraction': {FAILED: 2}} and sorted(calls) == sorted({row['instance_id'], 'new'})


def test_minor_selection_groups_by_minor_within_a_major(mirror):
    m = gitmirror.mirror_path(mirror, 'acme/widget')
    tags = gitmirror.list_tags(m)   # v1.0.0, v1.1.0, v2.0.0, v1.1.1 (a backport dated after 2.0.0)
    minors = select_transitions(tags, bumps=('minor',))
    assert [(c['from_tag'], c['to_tag'], c['bump']) for c in minors] == [('v1.0.0', 'v1.1.0', 'minor')]
    assert minors[0]['versions_in_range'] == ['1.1.0'] and minors[0]['reason'] is None
    both = select_transitions(tags, bumps=('major', 'minor'))
    assert [(c['to_tag'], c['bump']) for c in both] == [('v2.0.0', 'major'), ('v1.1.0', 'minor'), ('v1.0.0', 'major')]  # newest first
    assert select_transitions(tags) == select_transitions(tags, bumps=('major',)) == [c for c in both if c['bump'] == 'major']
    with pytest.raises(ValueError):
        select_transitions(tags, bumps=('micro',))


def test_minor_candidates_skip_a_majors_first_final_and_follow_the_latest_patch():
    tags = [{'tag': '1.0.0', 'date': '2020-01-01', 'sha': 'a'}, {'tag': '2.1.0', 'date': '2021-01-01', 'sha': 'b'},   # no 2.0.0
            {'tag': '2.1.5', 'date': '2021-06-01', 'sha': 'c'}, {'tag': '2.2.0', 'date': '2022-01-01', 'sha': 'd'},
            {'tag': '3.0.0', 'date': '2023-01-01', 'sha': 'e'}, {'tag': '3.1.0', 'date': '2024-01-01', 'sha': 'f'}]
    minors = select_transitions(tags, bumps=('minor',))
    assert [(c['from_tag'], c['to_tag']) for c in minors] == [('3.0.0', '3.1.0'), ('2.1.5', '2.2.0')]   # 2.1.0 follows 1.0.0: a major
    assert minors[1]['versions_in_range'] == ['2.2.0'] and all(c['bump'] == 'minor' for c in minors)
    majors = select_transitions(tags)
    assert [(c['from_tag'], c['to_tag']) for c in majors] == [('2.2.0', '3.0.0'), ('1.0.0', '2.1.0'), (None, '1.0.0')]


def test_per_repo_caps_count_per_bump_so_minors_follow_kept_majors(mirror, tmp_path):
    from ingest.chain.collect.repos import build_profile
    m = gitmirror.mirror_path(mirror, 'acme/widget')
    repo_row = {'repo': 'acme/widget', 'language': 'python', 'stars': 10, 'topics': [], 'tags': gitmirror.list_tags(m),
                'profile': build_profile(m, 'v2.0.0')}
    root = tmp_path / 'data'
    assert mine_transitions([repo_row], MineConfig(root=root, mirror_root=mirror, min_code_files=3, per_repo=1))['kept'] == 1
    # the repo sits at its major cap; a minor run still evaluates its minor (1.0.0 -> 1.1.0: a one-line diff without notes)
    summary = mine_transitions([repo_row], MineConfig(root=root, mirror_root=mirror, min_code_files=3, per_repo=1, bumps=('minor',)))
    assert summary['candidates'] == 1 and summary['kept'] == 0 and set(summary['dropped']) == {'no_notes', 'diff_too_small'}
    dropped = [r for r in ChainFiles(root).rows('dropped') if r.get('to_tag') == 'v1.1.0']
    assert len(dropped) == 1 and dropped[0]['bump'] == 'minor' and dropped[0]['from_tag'] == 'v1.0.0'
    # a combined run finds the major kept and the minor recorded as a drop; the capped major kind skips 1.0.0 silently
    again = mine_transitions([repo_row], MineConfig(root=root, mirror_root=mirror, min_code_files=3, per_repo=1, bumps=('major', 'minor')))
    assert again['candidates'] == 0 and again['already'] == 2


def test_releases_are_listed_once_per_repo(mirror, tmp_path):
    from ingest.chain.collect.repos import build_profile
    m = gitmirror.mirror_path(mirror, 'acme/widget')
    repo_row = {'repo': 'acme/widget', 'language': 'python', 'stars': 10, 'topics': [], 'tags': gitmirror.list_tags(m),
                'profile': build_profile(m, 'v2.0.0')}
    calls = []

    class Releases:
        def rest_json(self, path, params):
            calls.append(path)
            return [{'tag_name': 'v1.1.0', 'body': 'minor release notes ' * 200, 'published_at': '2021-01-01'}]

    config = MineConfig(root=tmp_path / 'data', mirror_root=mirror, min_code_files=3, bumps=('major', 'minor'))
    summary = mine_transitions([repo_row], config, client=Releases())
    assert summary['candidates'] == 3 and calls == ['/repos/acme/widget/releases']   # two transitions with a predecessor, one listing
    kept = ChainFiles(config.root).latest('transitions')
    assert [row['bump'] for row in kept.values()] == ['major']
    dropped = {r['to_tag']: r for r in ChainFiles(config.root).rows('dropped')}
    assert dropped['v1.1.0']['bump'] == 'minor' and dropped['v1.1.0']['notes_sources'] == ['release:v1.1.0']
    assert dropped['v1.1.0']['gates']['reasons'] == ['diff_too_small']   # rich release notes, but a two-line diff


def test_bumps_option_is_validated():
    import argparse
    from ingest.chain.cli import _bumps
    assert _bumps('major, minor') == ('major', 'minor') and _bumps('major') == ('major',) and _bumps('minor,minor') == ('minor',)
    for bad in ('micro', '', 'major,patch'):
        with pytest.raises(argparse.ArgumentTypeError):
            _bumps(bad)


def test_collect_only_file_filters_repos(tmp_path, monkeypatch):
    import argparse
    from ingest.chain import cli
    files = ChainFiles(tmp_path)
    for repo in ('a/x', 'b/y', 'c/z'):
        files.append('repos', {'repo': repo, 'language': 'python', 'stars': 1, 'topics': [], 'tags': []})
    listed = tmp_path / 'repos.txt'
    listed.write_text('b/y\n\nc/z\n')
    seen = {}
    monkeypatch.setattr('ingest.chain.collect.mine.mine_transitions', lambda rows, config, client_factory=None: seen.update(rows=[r['repo'] for r in rows]) or {'errors': [], 'kept': 0})
    args = argparse.Namespace(root=tmp_path, mirrors=str(tmp_path), per_repo=2, bumps=('minor',), min_tier='low', min_code_lines=300, limit=None,
                              no_releases=True, blocklist=None, workers=1, only='a/x', only_file=listed, drop_unkept_mirrors=False, min_free_gb=0.0)
    assert cli.cmd_collect(args) == 0 and sorted(seen['rows']) == ['a/x', 'b/y', 'c/z']


def test_drop_unkept_mirrors_removes_only_mirrors_cloned_by_the_run(mirror, tmp_path, monkeypatch):
    import shutil
    from ingest.chain.collect.repos import build_profile
    import ingest.chain.collect.mine as mine
    m = gitmirror.mirror_path(mirror, 'acme/widget')
    tags, profile = gitmirror.list_tags(m), build_profile(m, 'v2.0.0')
    row = lambda repo: {'repo': repo, 'language': 'python', 'stars': 1, 'topics': [], 'tags': tags, 'profile': profile}
    pool = tmp_path / 'pool'; pool.mkdir()
    shutil.copytree(m, pool / 'pre_existing.git')   # a mirror that existed before the run

    def fake_ensure(root, repo, want_ref=None, timeout=3600):   # "clone" = copy the fixture mirror under the repo's name
        path = Path(root) / f"{repo.replace('/', '_')}.git"
        if not path.is_dir():
            shutil.copytree(m, path)
        return path

    monkeypatch.setattr(mine.gitmirror, 'ensure_mirror', fake_ensure)
    strict = MineConfig(root=tmp_path / 'a', mirror_root=pool, min_code_lines=10**6, drop_unkept_mirrors=True)
    summary = mine_transitions([row('new/repo'), row('pre/existing')], strict)   # nothing passes the gates
    assert summary['kept'] == 0 and summary['mirrors_cloned'] == 1 and summary['mirrors_dropped'] == 1
    assert not (pool / 'new_repo.git').exists() and (pool / 'pre_existing.git').is_dir()
    normal = MineConfig(root=tmp_path / 'b', mirror_root=pool, min_code_files=3, drop_unkept_mirrors=True)
    summary = mine_transitions([row('new/repo')], normal)   # the kept repo's mirror stays
    assert summary['kept'] == 1 and summary['mirrors_dropped'] == 0 and (pool / 'new_repo.git').is_dir()
    mine_transitions([row('other/repo')], MineConfig(root=tmp_path / 'c', mirror_root=pool, min_code_lines=10**6))
    assert (pool / 'other_repo.git').is_dir()   # without the flag nothing is deleted


def test_low_disk_stops_new_clones_but_not_mirrored_repos(mirror, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from ingest.chain.collect.repos import build_profile
    import ingest.chain.collect.mine as mine
    m = gitmirror.mirror_path(mirror, 'acme/widget')
    tags, profile = gitmirror.list_tags(m), build_profile(m, 'v2.0.0')
    row = lambda repo: {'repo': repo, 'language': 'python', 'stars': 1, 'topics': [], 'tags': tags, 'profile': profile}

    def ensure(root, repo, want_ref=None, timeout=3600):
        path = gitmirror.mirror_path(root, repo)
        assert path is not None, f'must not clone {repo} on a full disk'
        return path

    monkeypatch.setattr(mine.gitmirror, 'ensure_mirror', ensure)
    monkeypatch.setattr(mine.shutil, 'disk_usage', lambda path: SimpleNamespace(total=1, used=1, free=0))
    config = MineConfig(root=tmp_path / 'data', mirror_root=mirror, min_code_files=3, min_free_gb=1)
    summary = mine_transitions([row('acme/widget'), row('new/repo')], config)
    assert summary['kept'] == 1 and summary['skipped_low_disk'] == 1 and summary['mirrors_cloned'] == 0


def test_a_finished_repo_is_skipped_without_touching_its_mirror(mirror, tmp_path, monkeypatch):
    from ingest.chain.collect.repos import build_profile
    import ingest.chain.collect.mine as mine
    m = gitmirror.mirror_path(mirror, 'acme/widget')
    repo_row = {'repo': 'acme/widget', 'language': 'python', 'stars': 10, 'topics': [], 'tags': gitmirror.list_tags(m),
                'profile': build_profile(m, 'v2.0.0')}
    config = MineConfig(root=tmp_path / 'data', mirror_root=mirror, min_code_files=3, bumps=('major', 'minor'))
    first = mine_transitions([repo_row], config)
    assert first['kept'] == 1 and first['candidates'] == 3   # 2.0.0 kept, 1.1.0 (minor) and 1.0.0 dropped
    monkeypatch.setattr(mine.gitmirror, 'ensure_mirror', lambda *a, **k: pytest.fail('a finished repo must not be cloned or read again'))
    second = mine_transitions([repo_row], config)
    assert second['candidates'] == 0 and second['already'] == 3
    # a run that still wants something (a higher cap) goes to the mirror as before
    monkeypatch.setattr(mine.gitmirror, 'ensure_mirror', lambda root, repo, want_ref=None, timeout=3600: m)
    assert mine_transitions([repo_row], MineConfig(root=tmp_path / 'data', mirror_root=mirror, min_code_files=3, per_repo=3))['already'] >= 1


def test_a_rejected_github_token_stops_collect_without_recording_drops(mirror, tmp_path):
    from ingest.chain.collect.repos import build_profile
    from ingest.utils.github import GitHubClient, GitHubTokenRejected
    from tests.utils.test_github_client import Response, Session
    m = gitmirror.mirror_path(mirror, 'acme/widget')
    tags, profile = gitmirror.list_tags(m), build_profile(m, 'v2.0.0')
    rows = [{'repo': repo, 'language': 'python', 'stars': 10, 'topics': [], 'tags': tags, 'profile': profile}
            for repo in ('acme/widget', 'acme/unmirrored')]
    factory = lambda: GitHubClient('a', session=Session({'a': [Response(401)]}))
    config = MineConfig(root=tmp_path / 'data', mirror_root=mirror, min_code_files=3, bumps=('major', 'minor'), workers=1)
    with pytest.raises(GitHubTokenRejected):   # releases listing fails: not 'no notes'
        mine_transitions(rows, config, client_factory=factory)
    files = ChainFiles(config.root)
    assert list(files.rows('dropped')) == [] and files.latest('transitions') == {}
    assert gitmirror.mirror_path(mirror, 'acme/unmirrored') is None   # the next repo was not even cloned
