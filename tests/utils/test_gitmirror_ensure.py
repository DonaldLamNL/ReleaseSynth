from ingest.utils import gitmirror


def test_a_missing_mirror_is_cloned_from_github(tmp_path, monkeypatch):
    clones = []
    monkeypatch.setattr(gitmirror, '_clone_mirror', lambda root, repo, path, timeout: clones.append(repo) or path.mkdir())
    gitmirror.ensure_mirror(tmp_path / 'p1', 'acme/lib')
    assert clones == ['acme/lib']


def test_ensure_mirror_serializes_callers_per_repo(tmp_path, monkeypatch):
    import threading, time
    root = tmp_path / 'pool'
    active, peak, calls = [0], [0], []
    lock = threading.Lock()

    def slow_clone(root_, repo, path, timeout):   # a "clone" that takes a moment; two at once would be the bug
        with lock:
            active[0] += 1; peak[0] = max(peak[0], active[0]); calls.append(repo)
        time.sleep(0.2)
        path.mkdir()
        (path / 'HEAD').write_text('ref: refs/heads/main\n')
        with lock:
            active[0] -= 1

    monkeypatch.setattr(gitmirror, '_clone_mirror', slow_clone)
    monkeypatch.setattr(gitmirror, 'healthy', lambda p: (p / 'HEAD').is_file())
    threads = [threading.Thread(target=gitmirror.ensure_mirror, args=(root, 'acme/lib')) for _ in range(4)]
    for th in threads: th.start()
    for th in threads: th.join()
    assert peak[0] == 1 and calls == ['acme/lib']   # one clone, the other callers waited and found it
    assert (root / '.acme_lib.ensure.lock').exists()
