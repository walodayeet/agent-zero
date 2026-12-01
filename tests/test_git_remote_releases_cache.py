"""Remote tag lookups hit GitHub and dominate the self-update panel's load time.

The panel is mounted by the WebUI, so an uncached lookup blocked the first paint:
`get_update_info()` measured 5.6s on this host because it called
`get_remote_releases` three times, each shelling out to `git ls-remote`.
"""

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _git_module():
    import sys

    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))
    from helpers import git

    return git


def test_repeated_lookup_is_served_from_cache(monkeypatch) -> None:
    git = _git_module()
    git._REMOTE_RELEASES_CACHE.clear()
    calls = []
    original = git._fetch_remote_releases

    def counting(author, repo):
        calls.append((author, repo))
        return original(author, repo)

    monkeypatch.setattr(git, "_fetch_remote_releases", counting)
    try:
        first = git.get_remote_releases("agent0ai", "agent-zero")
        second = git.get_remote_releases("agent0ai", "agent-zero")
    finally:
        git._REMOTE_RELEASES_CACHE.clear()

    assert len(calls) == 1, "second lookup must not shell out again"
    assert first.error == second.error
    assert [r.tag for r in first.releases] == [r.tag for r in second.releases]


def test_failed_lookup_is_not_cached(monkeypatch) -> None:
    git = _git_module()
    git._REMOTE_RELEASES_CACHE.clear()
    calls = []

    def failing(author, repo):
        calls.append((author, repo))
        return git.GitRemoteReleasesResult(
            is_remote=True, is_git_repo=False, author=author, repo=repo,
            releases=[], error="network down",
        )

    monkeypatch.setattr(git, "_fetch_remote_releases", failing)
    try:
        git.get_remote_releases("agent0ai", "agent-zero")
        git.get_remote_releases("agent0ai", "agent-zero")
    finally:
        git._REMOTE_RELEASES_CACHE.clear()

    # A transient failure must be retried, never pinned for the whole TTL.
    assert len(calls) == 2


def test_cache_key_is_case_insensitive() -> None:
    import time

    git = _git_module()
    git._REMOTE_RELEASES_CACHE.clear()
    # Fresh timestamp: an expired entry would be refetched and the assertion
    # would test the TTL instead of the key normalisation.
    git._REMOTE_RELEASES_CACHE[("agent0ai", "agent-zero")] = (time.monotonic(), "sentinel")
    try:
        # Same repo requested with different casing must reuse the entry.
        assert git.get_remote_releases("Agent0AI", "Agent-Zero") == "sentinel"
    finally:
        git._REMOTE_RELEASES_CACHE.clear()
