"""git_env(): our own global config (user's configs included, safe.directory=*) for every git call on the mirror pool."""
import subprocess
from pathlib import Path

from ingest.utils import gitmirror


def test_git_env_includes_user_configs_and_safe_directory(monkeypatch, tmp_path):
    monkeypatch.setattr(gitmirror, '_GIT_CONFIG', None)
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.delenv('GIT_CONFIG_GLOBAL', raising=False)
    monkeypatch.delenv('XDG_CONFIG_HOME', raising=False)
    env = gitmirror.git_env()
    text = Path(env['GIT_CONFIG_GLOBAL']).read_text()
    assert f'path = {tmp_path / ".gitconfig"}' in text
    assert f'path = {tmp_path / ".config" / "git" / "config"}' in text
    assert 'directory = *' in text
    assert env['PATH']  # the rest of the environment is carried over


def test_git_env_keeps_user_settings_and_reads_a_bare_repo(monkeypatch, tmp_path):
    monkeypatch.setattr(gitmirror, '_GIT_CONFIG', None)
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.delenv('GIT_CONFIG_GLOBAL', raising=False)
    (tmp_path / '.gitconfig').write_text('[user]\n\tname = Mirror Test\n')
    bare = tmp_path / 'x.git'
    subprocess.run(['git', 'init', '--bare', '-q', str(bare)], check=True)
    env = gitmirror.git_env()
    name = subprocess.run(['git', 'config', '--get', 'user.name'], capture_output=True, text=True, env=env).stdout.strip()
    assert name == 'Mirror Test'
    safe = subprocess.run(['git', 'config', '--get', 'safe.directory'], capture_output=True, text=True, env=env).stdout.strip()
    assert safe == '*'
    assert subprocess.run(['git', '-C', str(bare), 'rev-parse', '--is-bare-repository'], capture_output=True, text=True,
                          env=env).stdout.strip() == 'true'


def test_git_env_disables_lfs_filters(monkeypatch, tmp_path):
    from ingest.utils import gitmirror
    monkeypatch.setattr(gitmirror, '_GIT_CONFIG', None)
    monkeypatch.setattr(gitmirror.tempfile, 'gettempdir', lambda: str(tmp_path))
    env = gitmirror.git_env()
    assert env['GIT_LFS_SKIP_SMUDGE'] == '1'
    text = open(env['GIT_CONFIG_GLOBAL']).read()
    assert '[filter "lfs"]' in text and 'required = false' in text and 'directory = *' in text
