from __future__ import annotations

import logging
import os
import re
import time
from typing import Any

import requests

logger = logging.getLogger(__name__)

API_ROOT = 'https://api.github.com'
_MAX_SLEEP_SECONDS = 3900  # one rate-limit window plus slack
_TRANSIENT_STATUS = {500, 502, 503, 504}
_LANGUAGE_SYMBOLS = (('++', 'pp'), ('#', 'sharp'), ('*', 'star'))   # 'C++', 'C#', 'F*': the symbols that carry meaning


def language_label(name: str | None) -> str | None:
    """The `language` GitHub reports for a repository, as a lower-case label: 'TypeScript' -> 'typescript',
    'C++' -> 'cpp', 'C#' -> 'csharp', 'Jupyter Notebook' -> 'jupyter_notebook'. None when GitHub reports none."""
    text = (name or '').lower()
    for symbol, word in _LANGUAGE_SYMBOLS:
        text = text.replace(symbol, word)
    return '_'.join(re.findall(r'[a-z0-9]+', text)) or None


class GitHubError(RuntimeError):
    pass


class GitHubTokenRejected(GitHubError):
    """The token answered 401: callers that degrade on API errors must stop instead."""


class GitHubClient:
    """The GitHub REST API. The token is `token`, else $GITHUB_TOKEN."""

    def __init__(self, token: str | None = None, session: requests.Session | None = None):
        self.token = token or os.environ.get('GITHUB_TOKEN', '').strip()
        if not self.token:
            raise GitHubError('GITHUB_TOKEN env var is required')
        self._limited_until = 0.0
        self.session = session or requests.Session()
        self.session.headers.update({
            'X-GitHub-Api-Version': '2022-11-28',
            'User-Agent': 'ingest',
            'Authorization': f'Bearer {self.token}',
        })

    def _wait_out_rate_limit(self, response: requests.Response) -> None:
        """Sleep until the token's rate limit resets, one window at most."""
        retry_after = response.headers.get('Retry-After')
        if retry_after is not None:
            limited_until = time.time() + int(retry_after) + 1
        else:
            limited_until = float(response.headers.get('X-RateLimit-Reset', time.time() + 60)) + 2
        self._limited_until = max(self._limited_until, limited_until)
        wait = self._limited_until - time.time()
        if wait > 0:
            delay = min(wait + 1, _MAX_SLEEP_SECONDS)
            logger.warning('GitHub token rate limited; sleeping %.0fs until reset', delay)
            time.sleep(delay)

    def _request(self, method: str, url: str, *, accept: str | None = None, retries: int = 5, **kwargs: Any) -> requests.Response:
        headers = dict(kwargs.pop('headers', {}))
        if accept:
            headers['Accept'] = accept
        for attempt in range(retries):
            response = self.session.request(method, url, headers=headers, timeout=60, **kwargs)
            if response.status_code == 401:
                raise GitHubTokenRejected(f'{method} {url} -> 401: the GitHub token is rejected')
            if response.status_code in (403, 429):
                retry_after = response.headers.get('Retry-After')
                remaining = response.headers.get('X-RateLimit-Remaining')
                if retry_after is not None or remaining == '0':
                    self._wait_out_rate_limit(response)
                    continue
                raise GitHubError(f'{method} {url} -> 403: {response.text[:300]}')
            if response.status_code in _TRANSIENT_STATUS:
                time.sleep(2**attempt)
                continue
            return response
        raise GitHubError(f'{method} {url} failed after {retries} retries')

    def rest_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        response = self._request('GET', f'{API_ROOT}{path}', params=params, accept='application/vnd.github+json')
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()
