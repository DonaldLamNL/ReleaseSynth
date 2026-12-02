"""clean.txt: what the harness deletes after setup.sh and before the mask, kept out of the patches."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from ingest.chain.grader import clean_patterns, cleaned, leak_verdict, split_patches
from ingest.chain.synthesis import CLEAN, LEAKSCAN

ENV = {**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t', 'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t'}


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(['git', '-C', str(cwd), *args], check=True, capture_output=True, text=True, env=ENV).stdout


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def repo(root: Path) -> Path:
    """A B checkout with source, a committed bundle, a root bundle and a test."""
    for name, text in {'src/cart.py': 'def total():\n    return 1\n', 'dist/index.js': 'bundle();\n', 'dist/index.js.map': '{}\n',
                       'chai.js': 'chai();\n', 'tests/test_cart.py': 'def test_total():\n    pass\n'}.items():
        write(root / name, text)
    git(root, 'init', '-q')
    git(root, 'add', '-A')
    git(root, 'commit', '-q', '-m', 'B')
    return root


def clean(tmp_path: Path, lines: list[str], p2p: list[str] = ()) -> tuple[subprocess.CompletedProcess, dict, str]:
    (tmp_path / 'clean.txt').write_text('# what goes\n' + ''.join(line + '\n' for line in lines))
    (tmp_path / 'p2p.txt').write_text(''.join(p + '\n' for p in p2p))
    run = subprocess.run([sys.executable, str(CLEAN), str(tmp_path / 'clean.txt'), str(tmp_path / 'clean.json'), '--p2p', str(tmp_path / 'p2p.txt'),
                          '--exclude-out', str(tmp_path / 'exclude.txt')], capture_output=True, text=True,
                         env={**ENV, 'CLEAN_TESTBED': str(tmp_path / 'testbed')})
    exclude = (tmp_path / 'exclude.txt').read_text() if (tmp_path / 'exclude.txt').is_file() else ''
    return run, json.loads((tmp_path / 'clean.json').read_text()), exclude


def test_clean_deletes_the_listed_copies_and_excludes_the_repository_ones(tmp_path):
    testbed = repo(tmp_path / 'testbed')
    write(tmp_path / 'cache' / 'shop-2.0' / 'cart.py', 'copy\n')
    write(tmp_path / 'cache' / 'wheels' / 'shop-2.0-py3-none-any.whl', 'zip\n')
    write(tmp_path / 'cache' / 'wheels' / 'other-1.0-py3-none-any.whl', 'zip\n')
    run, report, exclude = clean(tmp_path, [f'{testbed}/dist', f'{testbed}/chai.js', f'{tmp_path}/cache/shop-2.0',
                                            f'{tmp_path}/cache/**/shop-2*.whl', f'{tmp_path}/not/in/the/image'])
    assert run.returncode == 0, run.stdout + run.stderr
    assert not (testbed / 'dist').exists() and not (testbed / 'chai.js').exists() and not (tmp_path / 'cache' / 'shop-2.0').exists()
    assert not (tmp_path / 'cache' / 'wheels' / 'shop-2.0-py3-none-any.whl').exists() and (tmp_path / 'cache' / 'wheels' / 'other-1.0-py3-none-any.whl').exists()
    assert (testbed / 'src' / 'cart.py').exists() and (testbed / 'tests' / 'test_cart.py').exists()
    assert exclude == '/dist/\n/chai.js\n'   # the task image's .git/info/exclude: rebuilt output never lands in a commit
    assert {'entry': f'{tmp_path}/not/in/the/image', 'skipped': 'not in the image'} in report['entries'] and report['files'] == 5   # dist/ holds 2


def test_clean_refuses_tests_the_repository_itself_relative_and_unknown_paths_and_then_deletes_nothing(tmp_path):
    testbed = repo(tmp_path / 'testbed')
    for line, why in ((f'{testbed}/tests', 'holds test files'), (f'{testbed}/src/cart.py', 'holds test files'),
                      (f'{testbed}', 'the repository or a whole system directory'), (str(tmp_path), 'the repository or a whole system directory'),
                      ('dist', 'not an absolute path'), (f'{testbed}/nope', 'B has no such path'), (f'{testbed}/.git', 'git directory')):
        run, report, _ = clean(tmp_path, [f'{testbed}/chai.js', line], p2p=['src/cart.py'])   # src/cart.py stands for a pass-to-pass file here
        assert run.returncode == 1 and any(why in e for e in report['errors']), (line, report)
        assert (testbed / 'chai.js').exists()   # a refusal deletes nothing


def test_the_patches_leave_out_what_clean_txt_deletes(tmp_path):
    codebase = repo(tmp_path / 'codebase')
    write(codebase / 'src' / 'cart.py', 'def total():\n    pass\n')       # the mask
    (codebase / 'dist' / 'index.js').unlink()                           # deleted in codebase/ AND listed in clean.txt
    write(codebase / 'chai.js', 'edited();\n')                          # edited AND listed
    write(codebase / 'tests' / 'test_hidden.py', 'def test_new():\n    pass\n')
    write(codebase / 'test.sh', '#!/bin/bash\n')
    patches, errors = split_patches(codebase, ['tests/test_hidden.py', 'test.sh'], '# c\n/testbed/dist\n/testbed/chai.js\n/root/.npm/x\n')
    assert errors == []
    for name in ('mask.patch', 'solution.patch'):
        text = patches[name].decode()
        assert 'src/cart.py' in text and 'dist/index.js' not in text and 'chai.js' not in text, name
    patches, _ = split_patches(codebase, ['tests/test_hidden.py', 'test.sh'])   # not listed: an ordinary mask
    assert 'dist/index.js' in patches['mask.patch'].decode()


def test_clean_patterns_match_paths_globs_and_directories():
    patterns = clean_patterns('/testbed/dist/\n/testbed/**/*.min.js\n/testbed/lib/chai.js\n/root/.npm\nrelative\n')
    assert patterns == ['/testbed/dist', '/testbed/**/*.min.js', '/testbed/lib/chai.js', '/root/.npm']
    assert cleaned('dist', patterns) and cleaned('dist/a/b.js', patterns) and cleaned('x/y/app.min.js', patterns) and cleaned('app.min.js', patterns)
    assert not cleaned('distribution/a.js', patterns) and not cleaned('lib/chai.json', patterns) and not cleaned('src/app.js', patterns)
    assert cleaned('dist/x.js', clean_patterns('/*/dist\n'))   # a line written above /testbed reaches into it, as clean.py would


AGREE_FILES = ('src/cart.py', 'dist/index.js', 'dist/index.js.map', 'lib/chai.js', 'lib/chai.json', 'web/app.min.js', 'web/.hidden.min.js',
               '.storybook/x.min.js', 'build/.cache/y.min.js', '.eslintrc.js', '[ab].js', 'a.js', 'b.js', 'q?.js', 'qa.js', 'tests/test_cart.py',
               'logs/app.log')
AGREE = [   # a clean.txt line, and the repository files it deletes
    ('/testbed/**/*.min.js', {'web/app.min.js', 'web/.hidden.min.js', '.storybook/x.min.js', 'build/.cache/y.min.js'}),   # dot-files too
    ('/testbed/**/.cache', {'build/.cache/y.min.js'}),
    ('/testbed/**/logs', {'logs/app.log'}),                  # never .git/logs: a wildcard does not reach .git
    ('/testbed/*.js', {'.eslintrc.js', '[ab].js', 'a.js', 'b.js', 'q?.js', 'qa.js'}),
    ('/testbed/[ab].js', {'[ab].js'}),                       # `[` and `?` are literal
    ('/testbed/q?.js', {'q?.js'}),
    ('/testbed/./dist', {'dist/index.js', 'dist/index.js.map'}),   # normalised alike
    ('/testbed//lib/../lib/chai.js', {'lib/chai.js'}),
    ('/testbed/dist/', {'dist/index.js', 'dist/index.js.map'}),
    ('/testbed/dist/**', {'dist/index.js', 'dist/index.js.map'}),
    ('/testbed/lib/chai.*', {'lib/chai.js', 'lib/chai.json'}),
]


def test_grader_and_clean_py_agree_on_what_a_line_deletes(tmp_path):
    import importlib.util
    from ingest.chain.grader import clean_regex
    spec = importlib.util.spec_from_file_location('synth_clean', CLEAN)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    for line, _ in AGREE:   # one matcher, kept in both files
        assert script.clean_regex(script.normal(line)) == clean_regex(clean_patterns(line)[0]), line
    base = tmp_path / 'base'
    for name in AGREE_FILES:
        write(base / name, 'x\n')
    git(base, 'init', '-q')
    git(base, 'add', '-A')
    git(base, 'commit', '-q', '-m', 'B')
    for i, (line, expected) in enumerate(AGREE):
        assert {p for p in AGREE_FILES if cleaned(p, clean_patterns(line))} == expected, line
        case = tmp_path / f'case{i}'
        shutil.copytree(base, case / 'testbed', symlinks=True)
        run, report, _ = clean(case, [line.replace('/testbed', str(case / 'testbed'), 1)])
        assert run.returncode == 0, (line, run.stdout + run.stderr)
        assert {p for p in AGREE_FILES if not os.path.lexists(case / 'testbed' / p)} == expected, (line, report)


def test_another_clone_is_a_finding_the_agent_answers(tmp_path):
    ws, out = tmp_path / 'ws', tmp_path / 'out'
    ws.mkdir()
    out.mkdir()
    (out / 'answers.json').write_text(json.dumps({'files': [{'path': 'shop/cart.py', 'lines': ['line one of the change'], 'weights': [18]}], 'lines': 1, 'chars': 18}))
    (out / 'repo.txt').write_text('Acme/shop\n')
    scan = {'lines': 1, 'complete': True, 'seconds': 1, 'stats': {}, 'hits': {},
            'repos': [{'path': '/opt/shop', 'urls': ['git@github.com:acme/Shop.git']}, {'path': '/root/.cargo/git/db/serde', 'urls': ['https://github.com/serde-rs/serde']}]}
    (out / 'leaks.json').write_text(json.dumps(scan))
    verdict, error, record = leak_verdict(ws, out, ('DONE', ''))
    assert verdict == 'fail' and '1 other git repository(ies) whose remote is Acme/shop: /opt/shop' in error
    assert record['clones'] == [{'path': '/opt/shop', 'kept': False}]
    # a finding, not a verdict: the agent may answer that the clone is no leak (here: pinned at an old version)
    (ws / 'status.json').write_text(json.dumps({'env_leaks': [{'path': '/opt/shop', 'reason': 'a git dependency pinned at 0.9, fetched shallow'}]}))
    verdict, error, record = leak_verdict(ws, out, ('DONE', ''))
    assert verdict == 'pass' and record['clones'] == [{'path': '/opt/shop', 'kept': True}]
    (ws / 'status.json').unlink()
    scan['repos'] = scan['repos'][1:]   # another project's repository is no finding
    (out / 'leaks.json').write_text(json.dumps(scan))
    assert leak_verdict(ws, out, ('DONE', ''))[0] == 'pass'


def test_the_scan_names_repositories_and_writes_the_checkout_as_testbed(tmp_path):
    root = tmp_path / 'root'
    line = '    discount = compute_member_discount(customer, total, season=current_season())'
    write(root / 'go' / 'src' / 'acme' / 'shop' / 'dist' / 'bundle.js', '\n'.join([line, line + ' # 2', line + ' # 3']) + '\n')
    write(root / 'go' / 'src' / 'acme' / 'shop' / '.git' / 'config', '[remote "origin"]\n\turl = https://github.com/acme/shop.git\n')
    (root / 'testbed').symlink_to(root / 'go' / 'src' / 'acme' / 'shop')            # the checkout, behind a symlink
    write(root / 'opt' / 'shop-copy' / '.git' / 'config', '[remote "origin"]\n\turl = https://github.com/acme/shop\n')
    write(root / 'opt' / 'shop-copy' / '.git' / 'objects' / 'pack' / 'p.pack', line + '\n')   # never read
    bare = root / 'root' / '.cargo' / 'git' / 'db' / 'shop-1a2b'
    for d in ('objects', 'refs'):
        (bare / d).mkdir(parents=True)
    write(bare / 'HEAD', 'ref: refs/heads/main\n')
    write(bare / 'config', '[remote "origin"]\n\turl = https://github.com/acme/shop.git\n')
    lines = tmp_path / 'answers.json'
    texts = [' '.join(x.split()) for x in (line, line + ' # 2', line + ' # 3')]
    lines.write_text(json.dumps({'files': [{'path': 'shop/cart.py', 'lines': texts, 'weights': [len(t) - t.count(' ') for t in texts]}]}))
    out = tmp_path / 'leaks.json'
    subprocess.run([sys.executable, str(LEAKSCAN), str(lines), str(out)], env={**os.environ, 'LEAKSCAN_ROOT': str(root)}, check=True, capture_output=True)
    scan = json.loads(out.read_text())
    assert list(scan['hits']) == [f'{root}/testbed/dist/bundle.js']   # written /testbed/..., the checkout's own .git skipped
    assert sorted((r['path'].replace(str(root), ''), r['urls']) for r in scan['repos']) == [
        ('/opt/shop-copy', ['https://github.com/acme/shop']), ('/root/.cargo/git/db/shop-1a2b', ['https://github.com/acme/shop.git'])]


def test_clean_takes_repository_paths_only_as_testbed_and_never_through_a_symlink(tmp_path):
    real = repo(tmp_path / 'go' / 'src' / 'shop')                # the checkout, with /testbed a symlink to it
    (tmp_path / 'testbed').symlink_to(real)
    (tmp_path / 'cache').mkdir()
    (tmp_path / 'cache' / 'link').symlink_to(real / 'tests')      # a link from outside into the repository's tests
    for line, why in ((f'{real}/dist', 'write it as /testbed/dist'),                       # the real path: the patches would keep it
                      (f'{tmp_path}/cache/**/test_*.py', 'write it as /testbed/tests/test_cart.py')):   # ** through the link
        run, report, _ = clean(tmp_path, [line])
        assert run.returncode == 1 and any(why in e for e in report['errors']), (line, report)
        assert (real / 'dist' / 'index.js').exists() and (real / 'tests' / 'test_cart.py').exists()
    run, report, exclude = clean(tmp_path, [f'{tmp_path}/testbed/dist'])   # the same directory, written /testbed/...
    assert run.returncode == 0 and not (real / 'dist').exists() and exclude == '/dist/\n'
