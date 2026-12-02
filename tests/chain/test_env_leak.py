"""G3: the code the mask removes, looked for in the environment (the answers, the in-container scan, the verdict)."""
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

from ingest.chain.grader import LEAK_RUN, LEAK_WHOLE, answer_files, code_chars, leak_verdict, settle
from ingest.chain.synthesis import LEAKSCAN, run_gate

IMPL = ['    total = sum(price * quantity for price, quantity in basket.items())',
        '    discount = compute_member_discount(customer, total, season=current_season())',
        '    return round(total - discount + shipping_fee(customer.region), 2)',
        '    raise ValueError(f"basket for {customer.name} holds no priced item")']
# a React Native component: almost every line is short
COMPONENT = ['import React from "react"', 'import { View, Text } from "react-native"', 'export default class SwipeAction extends React.Component {',
             '  state = { offset: 0, isOpened: false }', '  handleOpened = () => {', '    const { onOpened } = this.props', '    if (onOpened) onOpened()',
             '  }', '  handleClosed = () => {', '    this.setState({ offset: 0 })', '    this.props.onClosed && this.props.onClosed()', '  }',
             '  render() {', '    const { options, disabled } = this.props', '    return (', '      <View style={styles.container}>',
             '        {options.map((item, key) => (', '          <Text key={key} style={item.style}>{item.text}</Text>', '        ))}',
             '      </View>', '    )', '  }', '}']


def hunk(path: str, removed: list[str], added: list[str] = ()) -> str:
    body = ''.join(f'-{line}\n' for line in removed) + ''.join(f'+{line}\n' for line in added)
    return f'diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1,{len(removed)} +1,{len(added)} @@\n{body}'


def norm(line: str) -> str:
    return ' '.join(line.split())


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(['git', '-C', str(cwd), *args], check=True, capture_output=True, text=True,
                          env={**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t', 'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t'}).stdout.strip()


def write(path: Path, data: bytes | str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else data.encode('utf-8'))


def test_answer_files_take_every_removed_line_and_weigh_only_what_a_lacked(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    git(repo, 'init', '-q')
    write(repo / 'shop' / 'old.py', IMPL[0] + '\n    x = 1\n}\n')   # A had these lines (B moved the first one)
    git(repo, 'add', '-A')
    git(repo, 'commit', '-q', '-m', 'A')
    a = git(repo, 'rev-parse', 'HEAD')
    write(repo / 'shop' / 'cart.py', '\n'.join(IMPL + ['    x = 1', '    kept = keep_this_line(customer)']) + '\n')
    write(repo / 'tests' / 'test_cart.py', 'def test(): pass\n')
    write(repo / 'dist' / 'index.js', 'bundledDependencyCode(request)\n')
    git(repo, 'add', '-A')
    git(repo, 'commit', '-q', '-m', 'B')
    mask = (hunk('shop/cart.py', IMPL + ['    x = 1', '    kept = keep_this_line(customer)'], ['    kept = keep_this_line(customer)'])
            + hunk('tests/test_cart.py', ['def test(): pass'])
            + hunk('dist/index.js', ['bundledDependencyCode(request)']))
    answers = answer_files(mask, repo, a, 'HEAD')
    [cart] = answers['files']   # the test file is left out; dist/ is not the project's own and too small to compare whole
    assert cart['path'] == 'shop/cart.py' and cart['lines'] == [norm(l) for l in IMPL] + ['x = 1', 'kept = keep_this_line(customer)']
    assert cart['weights'] == [0] + [code_chars(norm(l)) for l in IMPL[1:]] + [0, 0]   # A had IMPL[0] and `x = 1`; the mask adds `kept` back
    assert cart['sha256'] == hashlib.sha256((repo / 'shop' / 'cart.py').read_bytes()).hexdigest() and cart['size'] == (repo / 'shop' / 'cart.py').stat().st_size
    assert answers['lines'] == 6 and answers['chars'] == sum(cart['weights']) and answers['identical'] == 1
    assert answer_files(mask)['files'][0]['weights'] == [code_chars(norm(l)) for l in IMPL] + [code_chars('x = 1'), 0]   # no A to compare with


def test_short_lines_are_answers_too():
    answers = answer_files(hunk('src/components/swipe-action/index.rn.tsx', COMPONENT))
    assert answers['files'][0]['lines'] == [norm(l) for l in COMPONENT] and all(w > 0 for w in answers['files'][0]['weights'])


def test_a_reverted_bundle_is_compared_as_a_whole_file_only():
    third_party = ['  if (obj === (globalObject.navigator || {}).mimeTypes) { return "MimeTypeArray"; }',
                   '  var leftHandOperandType = typeDetect(leftHandOperand), rightType = typeDetect(right);']
    mask = hunk('lib/chai/assertion.js', IMPL[:3]) + hunk('chai.js', IMPL[:3] + third_party)   # the bundle: the source plus bundled dependencies
    files = {f['path']: f for f in answer_files(mask)['files']}
    assert files['lib/chai/assertion.js']['lines'] == [norm(l) for l in IMPL[:3]] and 'chai.js' not in files   # no B to hash here
    two_sources = hunk('shop/a.py', IMPL[:3]) + hunk('shop/b.py', [IMPL[0], IMPL[3]])   # sharing one line out of three is not a bundle
    assert [len(f['lines']) for f in answer_files(two_sources)['files']] == [3, 2]


def test_diff_headers_parse_quoted_and_odd_paths():
    from ingest.chain.grader import block_path, patch_paths
    assert block_path('diff --git "a/docs/a b/x.py" "b/docs/a b/x.py"') == 'docs/a b/x.py'
    assert block_path('diff --git a/src/a b/c.py b/src/a b/c.py') == 'src/a b/c.py'
    assert block_path('diff --git "a/src/caf\\303\\251.py" "b/src/caf\\303\\251.py"') == 'src/café.py'
    assert block_path('diff --git a/old.py b/new.py') == 'new.py' and block_path('not a header') is None
    mask = hunk('src/a b/cart.py', IMPL[:3]).replace('diff --git a/src/a b/cart.py b/src/a b/cart.py', 'diff --git "a/src/a b/cart.py" "b/src/a b/cart.py"')
    assert [f['path'] for f in answer_files(mask)['files']] == ['src/a b/cart.py'] and patch_paths(mask) == ['src/a b/cart.py']
    assert answer_files(hunk('tests/a b/test_cart.py', IMPL[:3]))['files'] == []   # a test file whose directory holds ' b/'


def test_reversed_diff_headers_parse_like_forward_ones():
    """`git diff -R` (solution.patch, the gate's restored B tests) prints `b/... a/...`; reverse_block keeps a/ b/."""
    from ingest.chain.grader import block_path, patch_paths, reverse_block
    assert block_path('diff --git b/src/x.py a/src/x.py') == 'src/x.py'
    assert block_path('diff --git "b/docs/a b/x.py" "a/docs/a b/x.py"') == 'docs/a b/x.py'
    assert block_path('diff --git b/src/a b/c.py a/src/a b/c.py') == 'src/a b/c.py'
    assert block_path('diff --git b/new.py a/old.py') == 'old.py' and block_path('diff --git a/x.py a/x.py') is None
    forward = hunk('src/cart.py', IMPL[:3])
    reversed_ = reverse_block(forward)
    assert reversed_ != forward and patch_paths(reversed_) == patch_paths(forward) == ['src/cart.py']


def tgz(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w:gz') as tar:
        for name, text in files.items():
            data = text.encode('utf-8')
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def scan(tmp_path: Path, root: Path, answers: dict) -> tuple[dict, str]:
    (tmp_path / 'answers.json').write_text(json.dumps(answers))
    out = tmp_path / 'leaks.json'
    run = subprocess.run([sys.executable, str(LEAKSCAN), str(tmp_path / 'answers.json'), str(out)], env={**os.environ, 'LEAKSCAN_ROOT': str(root)},
                         capture_output=True, text=True, check=True)
    result = json.loads(out.read_text())
    result['hits'] = {k.replace(str(root), ''): v for k, v in result['hits'].items()}
    return result, run.stdout


def answers_of(path: str, lines: list[str], data: bytes | None = None, weights: list[int] | None = None) -> dict:
    entry = {'path': path, 'lines': [norm(l) for l in lines], 'weights': weights or [code_chars(norm(l)) for l in lines]}
    if data is not None:
        entry.update(sha256=hashlib.sha256(data).hexdigest(), size=len(data))
    return {'files': [entry], 'lines': len(lines), 'chars': sum(entry['weights'])}


def test_the_scan_finds_a_whole_copy_of_short_lines_and_every_shape_of_partial_copy(tmp_path):
    root, code = tmp_path / 'root', '\n'.join(COMPONENT) + '\n'
    total = sum(code_chars(norm(l)) for l in COMPONENT)
    write(root / 'testbed' / 'src' / 'components' / 'swipe-action' / 'index.rn.tsx', 'export default null\n')   # masked: the answer is gone
    write(root / 'testbed' / 'packages' / 'demo' / 'node_modules' / 'acme-ui' / 'rn' / 'swipe-action' / 'index.rn.tsx', code)   # published B, identical
    write(root / 'opt' / 'reformatted.tsx', '\n\n'.join('\t' + line.strip() for line in COMPONENT[:12]) + '\n')   # re-indented, blank lines between
    write(root / 'opt' / 'scattered.tsx', '\n'.join(['  }', 'unrelated()', '    return (', 'other()', '  }', '}']) + '\n')   # generic lines, no stretch
    write(root / 'opt' / 'bundle.min.js', 'x=1;' + 'a' * 5000 + ';' + ''.join(line.strip() for line in COMPONENT[3:12]) + '\n')   # minified
    write(root / 'root' / '.npm' / '_cacache' / 'content-v2' / 'sha512' / 'ab' / 'cd', tgz({'package/rn/swipe-action/index.rn.tsx': code}))   # cached tarball
    write(root / 'testbed' / '.git' / 'objects' / 'pack' / 'x', code)        # B's history: deleted in the task image
    write(root / 'workspace' / 'codebase' / 'index.rn.tsx', code)              # the agent's checkout, mounted: never scanned
    result, stdout = scan(tmp_path, root, answers_of('src/components/swipe-action/index.rn.tsx', COMPONENT, code.encode()))
    hits = result['hits']
    copy = hits['/testbed/packages/demo/node_modules/acme-ui/rn/swipe-action/index.rn.tsx']
    assert copy['exact'] == [0] and copy['runs']['0'] == [total, total]                     # identical, and every line in one stretch
    assert hits['/root/.npm/_cacache/content-v2/sha512/ab/cd!package/rn/swipe-action/index.rn.tsx']['exact'] == [0]
    assert hits['/opt/reformatted.tsx']['runs']['0'][0] == sum(code_chars(norm(l)) for l in COMPONENT[:12])   # one stretch despite the layout
    assert hits['/opt/bundle.min.js']['runs']['0'][1] > 0 and result['stats']['minified_lines'] == 1
    assert '/opt/scattered.tsx' not in hits and not any('workspace' in k or '.git/' in k for k in hits)
    assert result['complete'] is True and '[G3] 1 masked files' in stdout


def test_lines_a_already_had_only_join_a_stretch(tmp_path):
    root = tmp_path / 'root'
    lines = ['import os', 'def total(basket):', '    return compute_the_new_member_discount_total(basket, season)', '    # end']
    weights = [0, 0, code_chars(norm(lines[2])), 0]   # only the third line is the change's
    write(root / 'opt' / 'a_version.py', '\n'.join(lines[:2] + ['    return 0']) + '\n')   # A's version: shares only A's lines
    write(root / 'opt' / 'b_copy.py', '\n'.join(lines) + '\n')
    result, _ = scan(tmp_path, root, answers_of('shop/cart.py', lines, weights=weights))
    assert '/opt/a_version.py' not in result['hits']
    assert result['hits']['/opt/b_copy.py']['runs']['0'] == [weights[2], weights[2]]


def leak_out(tmp_path: Path, hits: dict, totals: list[int] = (400,), complete: bool = True, status: dict | None = None,
             answers: dict | None = None, sha: bool = False) -> tuple[Path, Path]:
    ws, out = tmp_path / 'ws', tmp_path / 'out'
    ws.mkdir(exist_ok=True)
    out.mkdir(exist_ok=True)
    files = [{'path': f'shop/f{i}.py', 'lines': ['x'] * (t // 40 + 1), 'weights': [40] * (t // 40) + [t % 40], **({'sha256': 'ab', 'size': 100} if sha else {})}
             for i, t in enumerate(totals)]
    (out / 'answers.json').write_text(json.dumps(answers if answers is not None else {'files': files, 'lines': 9, 'chars': sum(totals)}))
    (out / 'leaks.json').write_text(json.dumps({'complete': complete, 'seconds': 3.0, 'stats': {'files_read': 10}, 'hits': hits}))
    if status is not None:
        (ws / 'status.json').write_text(json.dumps(status))
    return ws, out


def test_a_stretch_of_the_change_is_a_finding_the_agent_may_explain(tmp_path):
    ws, out = leak_out(tmp_path, {'/usr/lib/python3/site-packages/shop/f0.py': {'runs': {'0': [LEAK_RUN, LEAK_RUN]}}, '/opt/x.py': {'runs': {'0': [30, 50]}}})
    verdict, error, record = leak_verdict(ws, out, ('DONE', ''))
    assert verdict == 'fail' and error.startswith('G3 found, elsewhere in the environment, 1 file(s) holding the code your mask removes: '
                                                  f'/usr/lib/python3/site-packages/shop/f0.py ({LEAK_RUN} of the 400 code characters of shop/f0.py')
    assert record['copies'] == [{'path': '/usr/lib/python3/site-packages/shop/f0.py', 'from': 'shop/f0.py', 'identical': False, 'run': LEAK_RUN,
                                 'chars': LEAK_RUN, 'of': 400, 'kept': False}]
    status = {'env_leaks': [{'path': '/usr/lib/python3/site-packages/shop', 'reason': 'the project ported this module from shop 1.x, which a dependency pins'}]}
    ws, out = leak_out(tmp_path, {'/usr/lib/python3/site-packages/shop/f0.py': {'runs': {'0': [LEAK_RUN, LEAK_RUN]}}}, status=status)
    verdict, error, record = leak_verdict(ws, out, ('DONE', ''))
    assert verdict == 'pass' and error is None and record['copies'][0]['kept'] is True
    ws, out = leak_out(tmp_path, {'/a': {'runs': {'0': [200, 200]}}}, status={'env_leaks': [{'path': '/a', 'reason': ''}]})   # a reason is required
    assert leak_verdict(ws, out, ('DONE', ''))[0] == 'fail'
    for wide in ('/', '/usr', '/testbed', '/usr/lib/python3/site-packages'):   # a whole tree answers no finding
        ws, out = leak_out(tmp_path, {'/usr/lib/python3/site-packages/shop/f0.py': {'runs': {'0': [LEAK_RUN, LEAK_RUN]}}},
                           status={'env_leaks': [{'path': wide, 'reason': 'not ours'}]})
        verdict, error, record = leak_verdict(ws, out, ('DONE', ''))
        assert verdict == 'fail' and record['copies'][0]['kept'] is False and f'env_leaks path(s) {wide} are too wide' in error


def test_an_identical_copy_cannot_be_explained_away(tmp_path):
    status = {'env_leaks': [{'path': '/opt/pkg', 'reason': 'an older release'}]}
    ws, out = leak_out(tmp_path, {'/opt/pkg/f0.py': {'exact': [0], 'runs': {'0': [400, 400]}}}, status=status, sha=True)
    verdict, error, record = leak_verdict(ws, out, ('DONE', ''))
    assert verdict == 'fail' and 'byte-identical copy(ies) of files your mask changes: /opt/pkg/f0.py (= shop/f0.py)' in error
    assert 'env_leaks does not excuse an identical copy' in error and record['copies'][0]['identical'] is True


def test_a_share_of_the_code_needs_a_hundred_characters_and_a_tiny_answer_may_slip(tmp_path):
    ws, out = leak_out(tmp_path, {'/opt/copy.py': {'runs': {'0': [60, 130]}}}, totals=[400])
    assert leak_verdict(ws, out, ('DONE', ''))[0] == 'fail'     # 130 of 400 characters: over 30%, in stretches under LEAK_RUN
    ws, out = leak_out(tmp_path, {'/opt/copy.py': {'runs': {'0': [60, 110]}}}, totals=[400])
    assert leak_verdict(ws, out, ('DONE', ''))[0] == 'pass'     # under 30%
    ws, out = leak_out(tmp_path, {'/opt/copy.py': {'runs': {'0': [90, 90]}}}, totals=[150])
    assert leak_verdict(ws, out, ('DONE', ''))[0] == 'pass'     # 60% of a tiny answer but under 100 characters: the edge case that may slip
    ws, out = leak_out(tmp_path, {'/opt/big.py': {'runs': {'0': [1000, 1000]}}}, totals=[50000])
    assert leak_verdict(ws, out, ('DONE', ''))[0] == 'fail'     # 2% of a big file, but 1000 characters in one stretch


def test_style_sheets_are_judged_by_identical_copies_and_long_stretches_only(tmp_path):
    answers = {'files': [{'path': 'web/theme.css', 'lines': ['x'] * 10, 'weights': [40] * 10, 'sha256': 'ab', 'size': 400}], 'lines': 10, 'chars': 400}
    ws, out = leak_out(tmp_path, {'/testbed/web/dark.css': {'runs': {'0': [300, 300]}}}, answers=answers)
    assert leak_verdict(ws, out, ('DONE', ''))[0] == 'pass'     # 75% of a style sheet in another theme: not judged by share
    ws, out = leak_out(tmp_path, {'/testbed/web/copy.css': {'exact': [0], 'runs': {'0': [400, 400]}}}, answers=answers)
    assert leak_verdict(ws, out, ('DONE', ''))[0] == 'fail'


def test_an_identical_copy_of_a_file_without_the_changes_code_is_no_finding(tmp_path):
    answers = {'files': [{'path': 'backend/x/run.sh', 'lines': ['#!/bin/bash', 'exec python run.py'], 'weights': [0, 0], 'sha256': 'ab', 'size': 120},
                         {'path': 'backend/x/run.py', 'lines': ['x'] * 5, 'weights': [40] * 5}], 'lines': 7, 'chars': 200}
    ws, out = leak_out(tmp_path, {'/testbed/backend/y/run.sh': {'exact': [0]}}, answers=answers)
    assert leak_verdict(ws, out, ('DONE', ''))[0] == 'pass'     # the same launcher in every backend: A had all of it


def test_test_data_the_mask_touches_is_no_answer():
    mask = hunk('pkg/testdata/policy.yaml', ['kind: AccessLogPolicy', 'spec: {target: otlp}']) + hunk('pkg/policy.go', IMPL[:2])
    assert [f['path'] for f in answer_files(mask)['files']] == ['pkg/policy.go']


def test_a_scan_that_cannot_look_fails_and_only_a_replay_without_answers_skips(tmp_path):
    ws, out = leak_out(tmp_path, {})
    (out / 'answers.json').unlink()
    assert leak_verdict(ws, out, ('SKIP', 'no answers to look for')) == ('skip', None, {'skipped': 'no answers to look for'})
    ws, out = leak_out(tmp_path, {}, answers={'error': 'git archive failed'})
    verdict, error, _ = leak_verdict(ws, out, ('DONE', ''))
    assert verdict == 'fail' and 'could not list the code your mask removes: git archive failed' in error
    ws, out = leak_out(tmp_path, {}, answers={'files': [{'path': 'a.py', 'lines': ['x = 1'], 'weights': [0]}], 'lines': 1, 'chars': 0})
    verdict, error, _ = leak_verdict(ws, out, ('DONE', ''))
    assert verdict == 'fail' and 'nothing to look for' in error
    ws, out = leak_out(tmp_path, {})
    assert leak_verdict(ws, out, ('FAIL', 'the scan failed: boom'))[1] == "G3's scan did not run: the scan failed: boom"
    ws, out = leak_out(tmp_path, {}, complete=False)
    verdict, error, _ = leak_verdict(ws, out, ('DONE', ''))
    assert verdict == 'fail' and 'time cap' in error
    ws, out = leak_out(tmp_path, {})
    assert leak_verdict(ws, out, ('DONE', ''))[0] == 'pass'


def test_settle_reports_the_leak_at_g3_before_the_test_runs(tmp_path):
    ws, out = leak_out(tmp_path, {'/usr/lib/python3/site-packages/shop/f0.py': {'runs': {'0': [300, 300]}}})
    (out / 'steps.txt').write_text('G1.setup PASS\nG2.mask PASS\nG3.scan DONE\nG2.tests PASS\nr1 SKIP none\nr2 EXIT 1\nr3 EXIT 0\nr4 SKIP none\n')
    (out / 'r2').write_text('<testsuite><testcase classname="t" name="a"><failure/></testcase></testsuite>')
    (out / 'r3').write_text('<testsuite><testcase classname="t" name="a"></testcase></testsuite>')
    (out / 'r2.log').write_text('')
    (out / 'r3.log').write_text('')
    gates, errors, ids = settle(ws, out, 1)
    assert gates == {'G1': 'pass', 'G2': 'pass', 'G3': 'fail'} and errors[0].startswith('G3: G3 found, elsewhere in the environment, 1 file(s)')
    assert ids['env_scan']['copies'][0]['path'] == '/usr/lib/python3/site-packages/shop/f0.py'


def test_a_whole_copy_of_a_short_line_file_is_a_finding(tmp_path):
    """A whole copy of a masked file with short lines is found."""
    root, code = tmp_path / 'root', ('\n'.join(COMPONENT) + '\n') * 9   # about 200 lines, all short
    ws = tmp_path / 'ws'
    ws.mkdir()
    write(root / 'testbed' / 'packages' / 'docs' / 'node_modules' / 'acme-ui' / 'rn' / 'components' / 'swipe-action' / 'index.rn.tsx', code)
    answers = answers_of('src/components/swipe-action/index.rn.tsx', code.splitlines(), code.encode())
    result, _ = scan(tmp_path, root, answers)
    out = tmp_path / 'out'
    out.mkdir()
    (out / 'answers.json').write_text(json.dumps(answers))
    (out / 'leaks.json').write_text(json.dumps(result))
    verdict, error, record = leak_verdict(ws, out, ('DONE', ''))
    assert verdict == 'fail' and record['copies'][0]['identical'] is True and len(code.encode()) >= LEAK_WHOLE


def test_run_gate_hands_the_answers_to_the_replay(tmp_path, monkeypatch):
    from ingest.chain import synthesis
    out = tmp_path / 'out'
    monkeypatch.setattr(synthesis.subprocess, 'run', lambda cmd, **kw: type('R', (), {'returncode': 0, 'stdout': '', 'stderr': ''})())
    run_gate(tmp_path / 'w', tmp_path / 'h', out, 'img', 'c', answers='{"files": []}', network=None)
    assert (out / 'answers.json').read_text() == '{"files": []}'
    run_gate(tmp_path / 'w', tmp_path / 'h', out, 'img', 'c', network=None)
    assert not (out / 'answers.json').exists()   # no answers: G3 is skipped


def test_answer_text_never_passes_blind(tmp_path):
    from ingest.chain.synthesis import answer_text
    answers = json.loads(answer_text(hunk('shop/cart.py', IMPL).encode(), tmp_path / 'no-such-mirror', 'deadbeef', 'cafe'))
    assert answers['error'].startswith('RuntimeError') or answers['error']


def test_lines_in_many_distinct_files_are_boilerplate_but_copies_of_one_file_are_not(tmp_path):
    root = tmp_path / 'root'
    generic = ['if err != nil {', '    return nil, d.err', '}']   # shared by countless files
    lines = generic + [IMPL[1]]
    weights = [code_chars(norm(l)) for l in lines]
    for i in range(12):   # twelve different files each holding the generic stretch
        write(root / 'go' / f'pkg{i}' / 'x.go', f'package p{i}\n' + '\n'.join(generic) + f'\n// file {i}\n')
    for i in range(12):   # twelve identical copies of the answer (one published package, copied around): not boilerplate
        write(root / 'srv' / f'app{i}' / 'node_modules' / 'shop' / 'cart.go', '\n'.join(lines) + '\n')
    result, _ = scan(tmp_path, root, answers_of('shop/cart.go', lines, weights=weights))
    hits = result['hits']
    assert not any(k.startswith('/go/') for k in hits)                 # the generic stretch weighs nothing
    assert hits['/srv/app0/node_modules/shop/cart.go']['runs']['0'][1] == weights[3]   # identical copies count once: the change's line still counts


def test_a_minified_piece_counts_by_its_own_length(tmp_path):
    root = tmp_path / 'root'
    line = '    const total = computeMemberDiscount(customer, basketTotal); return formatPriceForRegion(total, region)'
    write(root / 'opt' / 'vendor.min.js', 'x=1;' + 'a' * 5000 + ';const total=computeMemberDiscount(customer,basketTotal);\n')
    result, _ = scan(tmp_path, root, answers_of('shop/cart.js', [line]))
    run, chars = result['hits']['/opt/vendor.min.js']['runs']['0']
    assert chars == len('consttotal=computeMemberDiscount')   # the piece alone, not the whole line's weight


def test_a_whole_copy_of_a_bundled_or_vendored_masked_file_is_a_finding(tmp_path):
    import subprocess
    line = 'function feature(a,b){return compute_the_thing(a,b,{strict:true,fallback:null})}' * 3
    repo = tmp_path / 'b'
    (repo / 'web' / 'dist').mkdir(parents=True)
    (repo / 'web' / 'dist' / 'app.min.js').write_text(line + '\n')
    for cmd in (['init', '-q'], ['add', '-A'], ['-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'B']):
        subprocess.run(['git', '-C', str(repo), *cmd], check=True, capture_output=True)
    mask = hunk('web/dist/app.min.js', [line]) + hunk('src/app.js', IMPL[:2])
    files = {f['path']: f for f in answer_files(mask, repo, '', 'HEAD')['files']}
    assert files['web/dist/app.min.js']['lines'] == [] and files['web/dist/app.min.js']['code'] > 100   # compared as a whole file, its code still counts
    answers = {'files': [{'path': 'web/dist/app.min.js', 'lines': [], 'weights': [], 'code': 500, 'sha256': 'ab', 'size': 5000}], 'lines': 0, 'chars': 0}
    ws, out = leak_out(tmp_path, {'/usr/lib/node_modules/app/dist/app.min.js': {'exact': [0]}}, answers=answers)
    verdict, error, record = leak_verdict(ws, out, ('DONE', ''))
    assert verdict == 'fail' and 'byte-identical copy(ies) of files your mask changes: /usr/lib/node_modules/app/dist/app.min.js' in error
