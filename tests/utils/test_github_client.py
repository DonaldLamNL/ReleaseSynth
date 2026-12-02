import time

import pytest

from ingest.utils import github
from ingest.utils.github import GitHubClient, GitHubError, GitHubTokenRejected


class Response:
    def __init__(self, status, payload=None, headers=None):
        self.status_code, self._payload, self.headers, self.text = status, payload, headers or {}, ''

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise AssertionError(f'HTTP {self.status_code}')


class Session:
    """Answers per token, in order; records the token of every request."""

    def __init__(self, answers):
        self.answers, self.headers, self.calls = answers, {}, []

    def request(self, method, url, headers=None, timeout=None, **kwargs):
        token = self.headers['Authorization'].split()[-1]
        self.calls.append(token)
        queue = self.answers[token]
        return queue.pop(0) if len(queue) > 1 else queue[0]


def test_the_token_is_read_from_the_environment(monkeypatch):
    monkeypatch.delenv('GITHUB_TOKEN', raising=False)
    with pytest.raises(GitHubError, match='GITHUB_TOKEN'):
        GitHubClient(session=Session({}))
    monkeypatch.setenv('GITHUB_TOKEN', '  plain  ')
    session = Session({'plain': [Response(200, {'ok': True})]})
    assert GitHubClient(session=session).rest_json('/x') == {'ok': True} and session.calls == ['plain']


def test_a_rejected_token_fails_at_once():
    session = Session({'dead': [Response(401)]})
    with pytest.raises(GitHubTokenRejected, match='401') as raised:
        GitHubClient('dead', session=session).rest_json('/x')
    assert isinstance(raised.value, GitHubError) and session.calls == ['dead']   # a 401 is not asked again


def test_a_rate_limited_token_waits_for_the_reset_and_asks_again(monkeypatch):
    naps = []
    monkeypatch.setattr(github.time, 'sleep', naps.append)
    limited = [Response(403, headers={'Retry-After': '30'}),
               Response(403, headers={'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': str(time.time() + 100)}),
               Response(200, {'ok': True})]
    session = Session({'t': limited})
    assert GitHubClient('t', session=session).rest_json('/x') == {'ok': True}
    assert session.calls == ['t', 't', 't']
    assert 31 < naps[0] <= 32 and 102 < naps[1] <= 103   # the reset plus slack


def test_a_rate_limit_wait_is_one_window_at_most(monkeypatch):
    naps = []
    monkeypatch.setattr(github.time, 'sleep', naps.append)
    session = Session({'t': [Response(429, headers={'Retry-After': '86400'})]})
    with pytest.raises(GitHubError, match='failed after 5 retries'):
        GitHubClient('t', session=session).rest_json('/x')
    assert naps == [3900] * 5
