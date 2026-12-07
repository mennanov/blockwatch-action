#!/usr/bin/env python3
"""Compute the cache-key path hash for the resolved cargo bin directory.

`actions/cache` archives paths outside `$GITHUB_WORKSPACE` as lexical relative
paths from `$GITHUB_WORKSPACE` (via `path.relative` and `tar -P -C`), while
keying its internal version hash only on the raw `path:` inputs. Two runners
with the same `$CARGO_BIN` string (e.g. `/home/runner/.cargo/bin`) but
different workspace depths or prefixes therefore collide on one cache entry
whose archived `../` traversal either fails to extract or extracts into the
wrong directory.

Hashing the archived relative path into the cache key keeps incompatible
runner layouts isolated while still sharing cache entries across runners with
the same layout.
"""

from __future__ import annotations

import hashlib
import ntpath
import os
import posixpath
import sys

PATH_HASH_LENGTH: int = 12


def cache_relative_path(cargo_bin: str, workspace: str, *, is_windows: bool) -> str:
    """Return the workspace-relative path `actions/cache` stores in its archive."""
    path_mod = ntpath if is_windows else posixpath
    normalized_target = path_mod.normpath(path_mod.join(workspace, cargo_bin))
    normalized_workspace = path_mod.normpath(workspace)
    try:
        relative = path_mod.relpath(normalized_target, normalized_workspace)
    except ValueError:
        # Cross-drive Windows paths (e.g. C:/Users/... from D:\a\...) have no
        # relative path; Node's path.win32.relative falls back to the resolved target.
        relative = normalized_target
    return relative.replace("\\", "/") if is_windows else relative


def main() -> int:
    cargo_bin = os.environ.get("CARGO_BIN", "")
    if not cargo_bin:
        print("Error: CARGO_BIN must be set and non-empty.", file=sys.stderr)
        return 1

    workspace = os.environ.get("GITHUB_WORKSPACE") or os.getcwd()
    runner_os = os.environ.get("RUNNER_OS", "")
    is_windows = runner_os == "Windows" or (not runner_os and os.name == "nt")
    relative = cache_relative_path(cargo_bin, workspace, is_windows=is_windows)
    digest = hashlib.sha256(relative.encode("utf-8")).hexdigest()[:PATH_HASH_LENGTH]
    # Emit LF-only bytes so Git Bash command substitution on Windows does not
    # capture a trailing CR from native python.exe's CRLF text-mode newlines.
    sys.stdout.buffer.write((digest + "\n").encode("ascii"))
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
