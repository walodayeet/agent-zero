from git import Git, Repo
from giturlparse import parse
from datetime import datetime, timezone
from dataclasses import dataclass
import os
import subprocess
import base64
import re
import time
from urllib.parse import urlparse, urlunparse
from helpers import files
from helpers.localization import Localization

# Remote tag lookups shell out to `git ls-remote` against GitHub and are the
# dominant cost of the self-update panel, which the WebUI mounts on load.
REMOTE_RELEASES_TTL_SECONDS = 300.0
REMOTE_RELEASES_CACHE_LIMIT = 8
_REMOTE_RELEASES_CACHE: dict[tuple[str, str], tuple[float, "GitRemoteReleasesResult"]] = {}


def strip_auth_from_url(url: str) -> str:
    """Remove any authentication info from URL."""
    if not url:
        return url
    parsed = urlparse(url)
    if not parsed.hostname:
        return url
    clean_netloc = parsed.hostname
    if parsed.port:
        clean_netloc += f":{parsed.port}"
    return urlunparse((parsed.scheme, clean_netloc, parsed.path, '', '', ''))


def extract_author_repo(url: str) -> tuple[str, str]:
    parsed = parse(strip_auth_from_url(url.strip()))
    author = (parsed.owner or "").strip()
    repo = (parsed.repo or parsed.name or "").strip()
    if not parsed.valid or not author or not repo:
        raise ValueError("Could not derive plugin name from URL")
    if repo.endswith(".git"):
        repo = repo[:-4]
    if not author or not repo:
        raise ValueError("Could not derive plugin name from URL")
    return author, repo


@dataclass
class GitHeadInfo:
    hash: str
    short_hash: str
    message: str
    author: str
    committed_at: str
    authored_at: str


@dataclass
class GitReleaseInfo:
    tag: str
    short_tag: str
    version: str
    released_at: str


@dataclass
class GitRemoteReleaseInfo:
    tag: str
    commit_hash: str
    short_commit_hash: str
    released_at: str


@dataclass
class GitRemoteReleasesResult:
    is_git_repo: bool
    is_remote: bool
    author: str
    repo: str
    releases: list[GitRemoteReleaseInfo]
    error: str = ""


@dataclass
class GitRemoteCommitsInfo:
    is_git_repo: bool
    is_remote: bool
    path: str
    branch: str
    remote_branch: str
    commits_since_local: int
    last_remote_commit_at: str
    error: str = ""


@dataclass
class GitRepoReleaseInfo:
    is_git_repo: bool
    is_remote: bool
    path: str
    author: str
    repo: str
    branch: str
    head: GitHeadInfo | None
    release: GitReleaseInfo | None
    error: str = ""


def _format_git_timestamp(timestamp: int) -> str:
    return datetime.fromtimestamp(
        timestamp,
        tz=timezone.utc,
    ).strftime('%Y-%m-%d %H:%M:%S')


def _split_describe_version(describe: str) -> tuple[str, int]:
    normalized = describe.strip()
    match = re.fullmatch(r"(.+)-(\d+)-g[0-9a-f]+", normalized)
    if not match:
        return normalized, 0
    return match.group(1), int(match.group(2))


def _format_release_version(
    branch: str,
    short_tag: str,
    commits_since_tag: int,
    commit_hash: str,
) -> str:
    version_prefix = branch[0].upper() if branch else "D"
    version_core = short_tag or commit_hash[:7]

    if (
        short_tag
        and commits_since_tag > 0
        and branch.strip().lower() != "main"
    ):
        version_core = f"{short_tag}+{commits_since_tag}"

    return f"{version_prefix} {version_core}"


def get_remote_releases(author: str, repo: str) -> GitRemoteReleasesResult:
    # This shells out to `git ls-remote` against GitHub. The self-update panel
    # calls it 3x per WebUI load and it is the single biggest startup blocker
    # (5.6s of a page load measured on this host). The tag list changes at most
    # once per release, so a short TTL keeps the panel correct while making a
    # reload cost nothing.
    cache_key = (str(author or "").strip().lower(), str(repo or "").strip().lower())
    cached = _REMOTE_RELEASES_CACHE.get(cache_key)
    if cached is not None and (time.monotonic() - cached[0]) < REMOTE_RELEASES_TTL_SECONDS:
        return cached[1]

    result = _fetch_remote_releases(author, repo)
    # Cache successes only: a transient network failure must be retried rather
    # than pinned for the whole TTL.
    if result.error == "":
        if len(_REMOTE_RELEASES_CACHE) >= REMOTE_RELEASES_CACHE_LIMIT:
            _REMOTE_RELEASES_CACHE.clear()
        _REMOTE_RELEASES_CACHE[cache_key] = (time.monotonic(), result)
    return result


def _fetch_remote_releases(author: str, repo: str) -> GitRemoteReleasesResult:
    try:
        author = author.strip()
        repo = repo.strip()

        if not author or not repo:
            return GitRemoteReleasesResult(
                is_remote=False,
                is_git_repo=False,
                author=author,
                repo=repo,
                releases=[],
                error="Both author and repo are required.",
            )

        remote_url = f"https://github.com/{author}/{repo}.git"

        env = os.environ.copy()
        env['GIT_TERMINAL_PROMPT'] = '0'

        try:
            output = Git().ls_remote('--tags', '--refs', '--', remote_url, with_extended_output=False, env=env)
        except Exception as e:
            return GitRemoteReleasesResult(
                is_remote=True,
                is_git_repo=False,
                author=author,
                repo=repo,
                releases=[],
                error=f"Git remote query failed: {str(e)}",
            )

        releases: list[GitRemoteReleaseInfo] = []

        for line in output.splitlines():
            line = line.strip()
            if not line:
                continue

            parts = line.split()
            if len(parts) != 2:
                continue

            commit_hash, ref_name = parts
            prefix = 'refs/tags/'
            if not ref_name.startswith(prefix):
                continue

            tag_name = ref_name[len(prefix):]
            releases.append(GitRemoteReleaseInfo(
                tag=tag_name,
                commit_hash=commit_hash,
                short_commit_hash=commit_hash[:7],
                released_at="",
            ))

        releases.sort(key=lambda release: release.tag, reverse=True)

        return GitRemoteReleasesResult(
            is_git_repo=True,
            is_remote=True,
            author=author,
            repo=repo,
            releases=releases,
        )
    except Exception as e:
        return GitRemoteReleasesResult(
            is_git_repo=False,
            is_remote=False,
            author=author,
            repo=repo,
            releases=[],
            error=str(e),
        )


def get_remote_commits_since_local(repo_path: str) -> GitRemoteCommitsInfo:
    try:
        repo = Repo(repo_path)
        if repo.bare:
            return GitRemoteCommitsInfo(
                is_git_repo=False,
                is_remote=False,
                path=repo_path,
                branch="",
                remote_branch="",
                commits_since_local=0,
                last_remote_commit_at="",
                error=f"Repository at {repo_path} is bare and cannot be used.",
            )

        if repo.head.is_detached:
            return GitRemoteCommitsInfo(
                is_git_repo=True,
                is_remote=False,
                path=repo_path,
                branch="",
                remote_branch="",
                commits_since_local=0,
                last_remote_commit_at="",
                error="Repository HEAD is detached.",
            )

        branch = repo.active_branch.name

        tracking_branch = repo.active_branch.tracking_branch()
        if tracking_branch is None:
            return GitRemoteCommitsInfo(
                is_git_repo=True,
                is_remote=False,
                path=repo_path,
                branch=branch,
                remote_branch="",
                commits_since_local=0,
                last_remote_commit_at="",
                error="Current branch has no tracking remote branch.",
            )

        remote_name = tracking_branch.remote_name
        remote = repo.remotes[remote_name]
        env = os.environ.copy()
        env['GIT_TERMINAL_PROMPT'] = '0'
        with repo.git.custom_environment(**env):
            remote.fetch(repo.active_branch.name)

        remote_commit = tracking_branch.commit
        commits = list(repo.iter_commits(f"{repo.head.commit.hexsha}..{tracking_branch.path}"))

        return GitRemoteCommitsInfo(
            is_git_repo=True,
            is_remote=True,
            path=repo_path,
            branch=branch,
            remote_branch=tracking_branch.path,
            commits_since_local=len(commits),
            last_remote_commit_at=_format_git_timestamp(remote_commit.committed_date) if commits else "",
        )
    except Exception as e:
        return GitRemoteCommitsInfo(
            is_git_repo=False,
            is_remote=False,
            path=repo_path,
            branch="",
            remote_branch="",
            commits_since_local=0,
            last_remote_commit_at="",
            error=str(e),
        )


def get_repo_release_info(repo_path: str) -> GitRepoReleaseInfo:
    try:
        repo = Repo(repo_path)
        if repo.bare:
            return GitRepoReleaseInfo(
                is_git_repo=False,
                is_remote=False,
                path=repo_path,
                author="",
                repo="",
                branch="",
                head=None,
                release=None,
                error=f"Repository at {repo_path} is bare and cannot be used.",
            )

        commit = repo.head.commit
        author = ""
        repo_name = ""
        is_remote = False

        try:
            if repo.remotes:
                author, repo_name = extract_author_repo(repo.remotes.origin.url)
                is_remote = bool(author and repo_name)
        except Exception:
            author = ""
            repo_name = ""
            is_remote = False

        branch = ""
        try:
            branch = repo.active_branch.name if repo.head.is_detached is False else ""
        except Exception:
            branch = ""

        tag = ""
        short_tag = ""
        release_time = ""
        commits_since_tag = 0
        try:
            tag = repo.git.describe(tags=True, always=True)
            short_tag, commits_since_tag = _split_describe_version(tag)

            tag_ref = next((t for t in repo.tags if t.name == short_tag), None)
            if tag_ref:
                release_commit = tag_ref.commit
                release_time = _format_git_timestamp(release_commit.committed_date)
        except Exception:
            tag = ""
            short_tag = ""
            release_time = ""
            commits_since_tag = 0

        version = _format_release_version(
            branch,
            short_tag,
            commits_since_tag,
            commit.hexsha,
        )

        return GitRepoReleaseInfo(
            is_git_repo=True,
            is_remote=is_remote,
            path=repo_path,
            author=author,
            repo=repo_name,
            branch=branch,
            head=GitHeadInfo(
                hash=commit.hexsha,
                short_hash=commit.hexsha[:7],
                message=str(commit.message).split("\n")[0][:200],
                author=str(commit.author),
                committed_at=_format_git_timestamp(commit.committed_date),
                authored_at=_format_git_timestamp(commit.authored_date),
            ),
            release=GitReleaseInfo(
                tag=tag,
                short_tag=short_tag,
                version=version,
                released_at=release_time,
            ),
        )
    except Exception as e:
        return GitRepoReleaseInfo(
            is_git_repo=False,
            is_remote=False,
            path=repo_path,
            author="",
            repo="",
            branch="",
            head=None,
            release=None,
            error=str(e),
        )


_git_info_cache: tuple[tuple, dict] | None = None


def _resolve_git_dirs(repo_path: str) -> tuple[str, str]:
    """Return (git_dir, common_dir), handling worktrees where `.git` is a file."""
    marker = os.path.join(repo_path, ".git")
    if os.path.isdir(marker):
        git_dir = marker
    else:
        git_dir = marker
        try:
            with open(marker, "r", encoding="utf-8", errors="replace") as handle:
                content = handle.read().strip()
            if content.lower().startswith("gitdir:"):
                git_dir = content.split(":", 1)[1].strip()
                if not os.path.isabs(git_dir):
                    git_dir = os.path.join(repo_path, git_dir)
        except OSError:
            pass
    common_dir = git_dir
    try:
        with open(os.path.join(git_dir, "commondir"), "r", encoding="utf-8", errors="replace") as handle:
            common = handle.read().strip()
        if common:
            common_dir = common if os.path.isabs(common) else os.path.join(git_dir, common)
    except OSError:
        pass
    return os.path.normpath(git_dir), os.path.normpath(common_dir)


def _tree_stamp(root: str, limit: int = 512) -> tuple:
    """(relative path, mtime_ns, size) for the files under a ref directory."""
    stamps: list[tuple] = []
    if not os.path.isdir(root):
        return ()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames):
            if len(stamps) >= limit:
                return tuple(stamps)
            path = os.path.join(dirpath, name)
            try:
                stat = os.stat(path)
            except OSError:
                continue
            stamps.append((os.path.relpath(path, root), stat.st_mtime_ns, stat.st_size))
    return tuple(stamps)


def _git_state_signature(repo_path: str) -> tuple:
    """Signature of the refs that drive version/describe: HEAD's target, refs and packed refs.

    Watching only the `refs/heads` / `refs/tags` directory mtimes is not enough: a
    new commit updates `.git/refs/heads/<branch>`, which leaves the parent directory
    untouched. Linked worktrees additionally keep refs in the common git dir.
    """
    git_dir, common_dir = _resolve_git_dirs(repo_path)
    head_path = os.path.join(git_dir, "HEAD")
    head_content = ""
    head_stamp: tuple = ("HEAD", -1, -1)
    try:
        stat = os.stat(head_path)
        head_stamp = ("HEAD", stat.st_mtime_ns, stat.st_size)
        with open(head_path, "r", encoding="utf-8", errors="replace") as handle:
            head_content = handle.read().strip()
    except OSError:
        pass

    target_stamp: tuple = ("target", -1, -1)
    if head_content.startswith("ref:"):
        target = head_content.split(":", 1)[1].strip()
        target_path = os.path.join(common_dir, target)
        try:
            stat = os.stat(target_path)
            target_stamp = (target, stat.st_mtime_ns, stat.st_size)
        except OSError:
            target_stamp = (target, -1, -1)

    packed_path = os.path.join(common_dir, "packed-refs")
    try:
        stat = os.stat(packed_path)
        packed_stamp: tuple = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        packed_stamp = (-1, -1)

    return (
        repo_path,
        git_dir,
        common_dir,
        head_content,
        head_stamp,
        target_stamp,
        packed_stamp,
        _tree_stamp(os.path.join(common_dir, "refs", "heads")),
        _tree_stamp(os.path.join(common_dir, "refs", "tags")),
    )


def get_git_info():
    global _git_info_cache

    # Get the current working directory (assuming the repo is in the same folder as the script)
    repo_path = files.get_base_dir()

    signature = _git_state_signature(repo_path)
    if _git_info_cache is not None and _git_info_cache[0] == signature:
        return dict(_git_info_cache[1])

    state = get_repo_release_info(repo_path)
    if not state.is_git_repo:
        raise ValueError(state.error or f"Repository at {repo_path} is not usable.")

    info = {
        "branch": state.branch,
        "commit_hash": state.head.hash if state.head else "",
        "commit_time": state.head.committed_at if state.head else "",
        "tag": state.release.tag if state.release else "",
        "short_tag": state.release.short_tag if state.release else "",
        "version": state.release.version if state.release else "",
    }
    _git_info_cache = (signature, info)
    return dict(info)

def get_version():
    try:
        git_info = get_git_info()
        return str(git_info.get("short_tag", "")).strip() or "unknown"
    except Exception:
        return "unknown"


def is_official_agent_zero_repo() -> bool:
    """Return True when origin points to agent0ai/agent-zero."""
    try:
        repo = Repo(files.get_base_dir())
        if not repo.remotes:
            return False

        remote_url = strip_auth_from_url(repo.remotes.origin.url).lower().rstrip("/")

        if remote_url.endswith(".git"):
            remote_url = remote_url[:-4]

        allowed_repos = [
            "agent0ai/agent-zero",
            "frdel/agent-zero",
        ]
        return any(
            remote_url.endswith(f"github.com/{repo_name}")
            or remote_url.endswith(f"github.com:{repo_name}")
            for repo_name in allowed_repos
        )
    except Exception:
        return False


def clone_repo(url: str, dest: str, token: str | None = None):
    """Clone a git repository. Uses http.extraHeader for token auth (never stored in URL/config)."""
    cmd = ['git']
    
    if token:
        # GitHub Git HTTP requires Basic Auth, not Bearer
        auth_string = f"x-access-token:{token}"
        auth_base64 = base64.b64encode(auth_string.encode()).decode()
        cmd.extend(['-c', f'http.extraHeader=Authorization: Basic {auth_base64}'])
    
    cmd.extend(['clone', '--progress', '--', url, dest])
    
    env = os.environ.copy()
    env['GIT_TERMINAL_PROMPT'] = '0'
    
    result = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env
    )
    
    if result.returncode != 0:
        error_msg = result.stderr.strip() or result.stdout.strip() or 'Unknown error'
        raise Exception(f"Git clone failed: {error_msg}")
    
    return Repo(dest)


class DirtyTreeConflictError(Exception):
    """Raised when a plugin update conflicts with local commits or edits."""

    def __init__(self, conflicting_files: list[str]):
        super().__init__(
            "Local changes conflict with the update. "
            "Your plugin was restored without applying the update."
        )
        self.conflicting_files = conflicting_files


def _list_dirty_tracked_files(repo: "Repo") -> list[str]:
    """Return tracked files with uncommitted modifications."""
    changed = {d.a_path for d in repo.index.diff(None)}
    changed.update(d.a_path for d in repo.index.diff("HEAD"))
    return sorted(p for p in changed if p)


def update_repo(repo_path: str, auto_stash: bool = True) -> Repo:
    """Update from the tracking branch, rebasing local commits onto upstream.

    When `auto_stash` is True (default) and the working tree has uncommitted
    changes to tracked files, those changes are stashed before the rebase and
    reapplied afterwards. If they conflict with the update, the repo and local
    edits are restored to their original state before `DirtyTreeConflictError`
    is raised.
    """
    repo = Repo(repo_path)
    if repo.bare:
        raise ValueError(f"Repository at {repo_path} is bare and cannot be updated.")

    if repo.head.is_detached:
        raise ValueError("Repository HEAD is detached.")

    if any(os.path.exists(os.path.join(repo.git_dir, name)) for name in (
        "rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD",
    )):
        raise ValueError("A Git operation is already in progress. Finish or abort it before updating.")

    tracking_branch = repo.active_branch.tracking_branch()
    if tracking_branch is None:
        raise ValueError("Current branch has no tracking remote branch.")

    env = os.environ.copy()
    env['GIT_TERMINAL_PROMPT'] = '0'

    dirty_files = _list_dirty_tracked_files(repo) if auto_stash else []
    original_head = repo.head.commit.hexsha
    if dirty_files:
        stash_msg = f"a0-auto-stash-{int(time.time())}"
        repo.git.stash("push", "-m", stash_msg, "--", *dirty_files)

    def restore_original_state():
        repo.git.reset("--hard", original_head)
        if dirty_files:
            repo.git.stash("pop", "--index")

    try:
        with repo.git.custom_environment(**env):
            repo.remotes[tracking_branch.remote_name].fetch(tracking_branch.remote_head)
            repo.git.rebase("--no-autostash", "--no-update-refs", tracking_branch.path)
    except Exception as error:
        conflicting_files = sorted(repo.index.unmerged_blobs())
        if any(os.path.exists(os.path.join(repo.git_dir, name)) for name in (
            "rebase-merge", "rebase-apply",
        )):
            repo.git.rebase("--abort")
        if dirty_files:
            restore_original_state()
        if conflicting_files:
            raise DirtyTreeConflictError(conflicting_files) from error
        raise

    if dirty_files:
        try:
            repo.git.stash("pop")
        except Exception as error:
            conflicting_files = sorted(repo.index.unmerged_blobs()) or dirty_files
            restore_original_state()
            raise DirtyTreeConflictError(conflicting_files) from error

    return repo


# Files to ignore when checking dirty status (A0 project metadata)
A0_IGNORE_PATTERNS = {".a0proj", ".a0proj/"}


def get_repo_status(repo_path: str) -> dict:
    """Get Git repository status, ignoring A0 project metadata files."""
    try:
        repo = Repo(repo_path)
        if repo.bare:
            return {"is_git_repo": False, "error": "Repository is bare"}
        
        # Remote URL (always strip auth info for security)
        remote_url = ""
        try:
            if repo.remotes:
                remote_url = strip_auth_from_url(repo.remotes.origin.url)
        except Exception:
            pass
        
        # Current branch
        try:
            current_branch = repo.active_branch.name if not repo.head.is_detached else f"HEAD@{repo.head.commit.hexsha[:7]}"
        except Exception:
            current_branch = "unknown"
        
        # Check dirty status, excluding A0 metadata
        def is_a0_file(path: str) -> bool:
            return path.startswith(".a0proj") or path == ".a0proj"
        
        # Filter out A0 files from diff and untracked
        changed_files = [d.a_path for d in repo.index.diff(None)] + [d.a_path for d in repo.index.diff("HEAD")]
        untracked = repo.untracked_files
        
        real_changes = [f for f in changed_files if not is_a0_file(f)]
        real_untracked = [f for f in untracked if not is_a0_file(f)]
        
        is_dirty = len(real_changes) > 0 or len(real_untracked) > 0
        untracked_count = len(real_untracked)
        
        last_commit = None
        try:
            commit = repo.head.commit
            last_commit = {
                "hash": commit.hexsha[:7],
                "message": str(commit.message).split("\n")[0][:80],
                "author": str(commit.author),
                "date": datetime.fromtimestamp(
                    commit.committed_date,
                    tz=Localization.get().get_tzinfo(),
                ).strftime('%Y-%m-%d %H:%M %Z')
            }
        except Exception:
            pass
        
        return {
            "is_git_repo": True,
            "remote_url": remote_url,
            "current_branch": current_branch,
            "is_dirty": is_dirty,
            "untracked_count": untracked_count,
            "last_commit": last_commit
        }
    except Exception as e:
        return {"is_git_repo": False, "error": str(e)}
