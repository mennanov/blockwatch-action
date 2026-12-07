"""Targeted git history fetching with ephemeral credentials for shallow checkouts."""

from __future__ import annotations

import base64
import os
import re
import subprocess
import urllib.parse
from typing import Callable

from action.config import Failure, JsonObject, env, push_before_sha

# GitHub truncates `payload["commits"]` on push webhooks at 20 entries, so 20
# items may represent a much larger push and skips the shallow deepen fast path.
MAX_LINEAR_PUSH_DEEPEN: int = 20
# Full SHA-1 (40) or SHA-256 (64) git object IDs accepted as raw fetch refspecs.
_HEX_SHA: re.Pattern[str] = re.compile(r"^[0-9a-fA-F]{40,64}$")
_FILTER_UNSUPPORTED_MARKERS: tuple[str, ...] = (
    "invalid filter-spec",
    "filter-spec",
    "filtering not recognized",
    "does not support --filter",
    "filter is not supported",
    "unknown option `filter",
    "unknown option 'filter",
    "partial clone",
)


def git_local_env() -> dict[str, str]:
    """Return a subprocess env for read-only local git checks without lazy fetches.

    `GIT_NO_LAZY_FETCH=1` (git 2.38+, ignored on older git) and
    `GIT_TERMINAL_PROMPT=0` ensure existence/ancestry probes never trigger an
    unauthenticated promisor network fetch or hang waiting for credentials.
    """
    local_env = dict(os.environ)
    local_env["GIT_TERMINAL_PROMPT"] = "0"
    local_env["GIT_NO_LAZY_FETCH"] = "1"
    return local_env


def _git_local(*args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args],
        env=git_local_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )


def _has_newline(value: str) -> bool:
    return "\r" in value or "\n" in value


def _is_safe_rev(rev: str) -> bool:
    return bool(rev) and not rev.startswith("-")


def _is_safe_sha(value: str) -> bool:
    return bool(value and _HEX_SHA.match(value))


def _remote_url(remote: str = "origin") -> str | None:
    result = _git_local("remote", "get-url", remote)
    if result.returncode != 0:
        return None
    return result.stdout.decode("utf-8", "replace").strip() or None


def _matching_server_prefix(origin_url: str, server_url: str) -> str | None:
    """Return normalized `scheme://host[:port]/` when `origin_url` targets the same host."""
    if not origin_url or not server_url or _has_newline(origin_url) or _has_newline(server_url):
        return None
    origin = urllib.parse.urlparse(origin_url)
    server = urllib.parse.urlparse(server_url)
    if server.username is not None or server.password is not None:
        return None

    scheme = server.scheme.lower()
    host = (server.hostname or "").lower()
    if scheme not in ("http", "https") or origin.scheme.lower() != scheme:
        return None
    if not host or (origin.hostname or "").lower() != host:
        return None

    try:
        origin_port = origin.port
        server_port = server.port
    except ValueError:
        return None
    if origin_port != server_port:
        return None

    host_display = "[%s]" % host if ":" in host else host
    port_suffix = ":%d" % server_port if server_port is not None else ""
    return "%s://%s%s/" % (scheme, host_display, port_suffix)


def _quote_config_param(entry: str) -> str:
    """Encode one `key=value` entry for git's `GIT_CONFIG_PARAMETERS` env var."""
    return "'%s'" % entry.replace("'", "'\\''")


def git_auth_env(remote: str = "origin") -> dict[str, str]:
    """Return a subprocess env carrying ephemeral GitHub HTTP credentials for `remote`.

    The token is passed via `GIT_CONFIG_PARAMETERS` rather than written to
    `.git/config` or command-line arguments: `persist-credentials: false` stays
    intact, no credential file ever touches disk, and child promisor fetches
    spawned by `git diff` inherit the auth automatically.
    """
    git_env = dict(os.environ)
    git_env["GIT_TERMINAL_PROMPT"] = "0"

    token = env("GH_TOKEN")
    if not token or _has_newline(token):
        return git_env

    origin_url = _remote_url(remote)
    if not origin_url:
        return git_env

    server_url = env("GITHUB_SERVER_URL", "https://github.com").strip().rstrip("/")
    prefix = _matching_server_prefix(origin_url, server_url)
    if not prefix:
        return git_env

    encoded = base64.b64encode(("x-access-token:%s" % token).encode("utf-8")).decode("ascii")
    entry = _quote_config_param("http.%s.extraheader=AUTHORIZATION: basic %s" % (prefix, encoded))
    existing = git_env.get("GIT_CONFIG_PARAMETERS", "").strip()
    git_env["GIT_CONFIG_PARAMETERS"] = ("%s %s" % (existing, entry)).strip()
    return git_env


def _is_shallow() -> bool:
    result = _git_local("rev-parse", "--is-shallow-repository")
    return result.returncode == 0 and result.stdout.decode("utf-8", "replace").strip() == "true"


def _has_commit(rev: str) -> bool:
    return _is_safe_rev(rev) and _git_local("cat-file", "-e", "%s^{commit}" % rev).returncode == 0


def _is_ancestor(ancestor: str, descendant: str) -> bool:
    if not _is_safe_rev(ancestor) or not _is_safe_rev(descendant):
        return False
    return _git_local("merge-base", "--is-ancestor", ancestor, descendant).returncode == 0


def _has_commit_range(base: str, head: str) -> bool:
    """True when `base..head` walks completely offline without missing commits."""
    if not _is_safe_rev(base) or not _is_safe_rev(head):
        return False
    return _git_local("rev-list", "--count", "%s..%s" % (base, head)).returncode == 0


def _is_linear_push_range(before: str, current_sha: str) -> bool:
    """True when `before..current_sha` is a complete, merge-free ancestor chain.

    On a shallow clone, a linear ancestor chain with no merge commits cannot
    contain any shallow boundary between `before` and `current_sha`: every
    commit in the range has its sole parent present until `before`, so both
    `git diff before...current_sha` and `git log before..current_sha` are
    provably identical to a full clone.
    """
    if not _has_commit(before) or not _has_commit(current_sha):
        return False
    if not _is_ancestor(before, current_sha):
        return False
    merges = _git_local("rev-list", "--merges", "-n", "1", "%s..%s" % (before, current_sha))
    return merges.returncode == 0 and not merges.stdout.strip()


def _run_git_fetch(args: list[str], git_env: dict[str, str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "fetch", "--no-tags"] + args,
        env=git_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def _fetch_failed(args: list[str], result: subprocess.CompletedProcess[bytes]) -> Failure:
    detail = result.stderr.decode("utf-8", "replace").strip()
    suffix = ": %s" % detail if detail else ""
    return Failure(
        "`git fetch --no-tags %s` failed with exit code %d%s"
        % (" ".join(args), result.returncode, suffix)
    )


def _is_filter_unsupported(result: subprocess.CompletedProcess[bytes]) -> bool:
    detail = result.stderr.decode("utf-8", "replace").lower()
    return result.returncode == 129 or any(
        marker in detail for marker in _FILTER_UNSUPPORTED_MARKERS
    )


def _fetch_deepen(deepen: int, refspec: str, git_env: dict[str, str]) -> None:
    args = ["--deepen=%d" % deepen, "origin", refspec]
    result = _run_git_fetch(args, git_env)
    if result.returncode != 0:
        raise _fetch_failed(args, result)


def _fetch_treeless(refspecs: list[str], git_env: dict[str, str]) -> None:
    """Unshallow and fetch `refspecs` with `--filter=tree:0`, falling back if unsupported.

    Unshallowing the commit graph avoids shallow-boundary leaks in `git log A..B`
    while `--filter=tree:0` skips historical trees and blobs. Older git clients
    (2.18-2.19) that reject `--filter=tree:0` fall back to the same targeted
    refspecs without a filter, still skipping unrelated branches and tags.
    """
    unshallow = ["--unshallow"] if _is_shallow() else []
    filtered_args = ["--filter=tree:0"] + unshallow + ["origin"] + refspecs
    result = _run_git_fetch(filtered_args, git_env)
    if result.returncode == 0:
        return
    if not _is_filter_unsupported(result):
        raise _fetch_failed(filtered_args, result)

    print(
        "Note: git client rejected `--filter=tree:0`; "
        "falling back to a targeted non-filtered fetch."
    )
    fallback_args = (["--unshallow"] if _is_shallow() else []) + ["origin"] + refspecs
    fallback = _run_git_fetch(fallback_args, git_env)
    if fallback.returncode != 0:
        raise _fetch_failed(fallback_args, fallback)


def _fetch_first_matching(candidates: list[str], fetch: Callable[[str], None]) -> None:
    last_error: Failure | None = None
    for refspec in candidates:
        try:
            fetch(refspec)
            return
        except Failure as error:
            last_error = error
    if last_error is not None:
        raise last_error


def _ensure_pull_request_history(current_sha: str, git_env: dict[str, str]) -> None:
    base_ref = env("GITHUB_BASE_REF")
    if not _is_safe_rev(base_ref):
        return
    base_remote_ref = "refs/remotes/origin/%s" % base_ref
    if (
        not _is_shallow()
        and _has_commit(base_remote_ref)
        and (not current_sha or _has_commit(current_sha))
    ):
        return
    if not _remote_url("origin"):
        return

    refspecs = ["+refs/heads/%s:%s" % (base_ref, base_remote_ref)]
    github_ref = env("GITHUB_REF")
    fetched_via_github_ref = github_ref.startswith("refs/")
    if fetched_via_github_ref:
        refspecs.append(github_ref)
    elif _is_safe_sha(current_sha):
        refspecs.append(current_sha)

    _fetch_treeless(refspecs, git_env)

    # On a re-run where GitHub rebuilt refs/pull/<N>/merge after `current_sha`
    # was checked out, ensure `base..current_sha` is complete locally.
    if fetched_via_github_ref and _is_safe_sha(current_sha):
        if _is_shallow() or not _has_commit_range(base_remote_ref, current_sha):
            _fetch_treeless([current_sha], git_env)


def _push_refspecs(current_sha: str) -> list[str]:
    """Prefer `current_sha` over `GITHUB_REF` so moved/force-pushed branches stay accurate."""
    candidates: list[str] = []
    if _is_safe_sha(current_sha):
        candidates.append(current_sha)
    github_ref = env("GITHUB_REF")
    if github_ref.startswith("refs/") and github_ref not in candidates:
        candidates.append(github_ref)
    return candidates


def _push_deepen_count(payload: JsonObject) -> int | None:
    commits = payload.get("commits")
    if not isinstance(commits, list) or not commits:
        return 1
    # Strictly `< 20`: GitHub caps push webhook `commits` at 20 entries, so
    # 20 items may be a truncated larger push better served by treeless fetch.
    return len(commits) if len(commits) < MAX_LINEAR_PUSH_DEEPEN else None


def _ensure_push_history(payload: JsonObject, current_sha: str, git_env: dict[str, str]) -> None:
    target = current_sha or "HEAD"
    # On a force-push, ignore `before` so an orphaned replaced tip is never
    # fetched by SHA; treat it like a new-branch push (head commit only).
    before = None if payload.get("forced") else push_before_sha(payload)

    if before is None:
        # Only `head_commit_diff` (`HEAD^1..HEAD`) runs; ensure at least depth 2
        # so `HEAD^1` is not misclassified as the repository root.
        if not _is_shallow() or _has_commit("%s^1" % target):
            return
    elif (not _is_shallow() and _has_commit(before)) or _is_linear_push_range(before, target):
        return

    if not _remote_url("origin"):
        return
    candidates = _push_refspecs(current_sha)
    if not candidates:
        return

    if before is None:
        _fetch_first_matching(candidates, lambda ref: _fetch_deepen(1, ref, git_env))
        return

    # Fast path for linear pushes: deepen by the pushed commit count and avoid
    # unshallowing or configuring a partial clone when the range is merge-free.
    # Skip deepening if `before` is already present (non-linearity means merges).
    deepen = _push_deepen_count(payload)
    if _is_shallow() and deepen is not None and not _has_commit(before):
        _fetch_first_matching(candidates, lambda ref: _fetch_deepen(deepen, ref, git_env))
        if _is_linear_push_range(before, target):
            return

    _fetch_first_matching(candidates, lambda ref: _fetch_treeless([ref], git_env))


def ensure_git_history(
    event_name: str, payload: JsonObject, current_sha: str, git_env: dict[str, str]
) -> None:
    """Fetch only the refs and commit history this event needs for diff and log."""
    if event_name == "pull_request":
        _ensure_pull_request_history(current_sha, git_env)
    elif event_name == "push":
        _ensure_push_history(payload, current_sha, git_env)
