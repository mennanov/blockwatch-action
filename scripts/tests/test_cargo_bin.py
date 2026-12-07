"""Black-box tests for scripts/action/cargo_bin.py cache path hashing."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import unittest

from .harness import ACTION_YML, SCRIPTS_DIR

CARGO_BIN_PY = os.path.join(SCRIPTS_DIR, "action", "cargo_bin.py")
HEX_HASH_RE = re.compile(r"^[0-9a-f]{12}$")


def _run_cargo_bin(
    *,
    cargo_bin: str | None,
    workspace: str | None,
    runner_os: str | None = "Linux",
    cwd: str | None = None,
) -> subprocess.CompletedProcess[bytes]:
    env: dict[str, str] = {"PATH": os.environ.get("PATH", "")}
    system_root = os.environ.get("SYSTEMROOT")
    if system_root is not None:
        env["SYSTEMROOT"] = system_root
    if runner_os is not None:
        env["RUNNER_OS"] = runner_os
    if cargo_bin is not None:
        env["CARGO_BIN"] = cargo_bin
    if workspace is not None:
        env["GITHUB_WORKSPACE"] = workspace
    return subprocess.run(
        [sys.executable, CARGO_BIN_PY],
        cwd=cwd,
        env=env,
        capture_output=True,
    )


class CargoBinPathHashTest(unittest.TestCase):
    """Verify cache key path-hash isolates incompatible runner workspace layouts."""

    def _path_hash(
        self,
        *,
        cargo_bin: str,
        workspace: str | None,
        runner_os: str | None = "Linux",
        cwd: str | None = None,
    ) -> str:
        proc = _run_cargo_bin(
            cargo_bin=cargo_bin,
            workspace=workspace,
            runner_os=runner_os,
            cwd=cwd,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        self.assertNotIn(b"\r", proc.stdout)
        value = proc.stdout.decode("ascii").rstrip("\n")
        self.assertRegex(value, HEX_HASH_RE)
        return value

    def test_different_workspace_depths_produce_different_hashes(self) -> None:
        """Runners with different workspace depths must not collide on one cache key."""
        hosted = self._path_hash(
            cargo_bin="/home/runner/.cargo/bin",
            workspace="/home/runner/work/repo/repo",
        )
        deeper_self_hosted = self._path_hash(
            cargo_bin="/home/runner/.cargo/bin",
            workspace="/home/runner/actions-runner/_work/repo/repo",
        )
        self.assertNotEqual(hosted, deeper_self_hosted)

    def test_same_relative_layout_produces_same_hash(self) -> None:
        """Runners with identical relative traversal share the same cache key."""
        repo_a = self._path_hash(
            cargo_bin="/home/runner/.cargo/bin",
            workspace="/home/runner/work/repo-a/repo-a",
        )
        repo_b = self._path_hash(
            cargo_bin="/home/runner/.cargo/bin",
            workspace="/home/runner/work/repo-b/repo-b",
        )
        self.assertEqual(repo_a, repo_b)

    def test_same_depth_different_prefix_produces_different_hash(self) -> None:
        """Same workspace depth under a different directory tree produces a distinct hash."""
        hosted = self._path_hash(
            cargo_bin="/home/runner/.cargo/bin",
            workspace="/home/runner/work/repo/repo",
        )
        other_root = self._path_hash(
            cargo_bin="/home/runner/.cargo/bin",
            workspace="/srv/runner/work/repo/repo",
        )
        container = self._path_hash(
            cargo_bin="/home/runner/.cargo/bin",
            workspace="/__w/repo/repo",
        )
        self.assertNotEqual(hosted, other_root)
        self.assertNotEqual(hosted, container)
        self.assertNotEqual(other_root, container)

    def test_path_normalization_produces_same_hash(self) -> None:
        """Trailing slashes and redundant segments normalize to the same hash."""
        canonical = self._path_hash(
            cargo_bin="/home/runner/.cargo/bin",
            workspace="/home/runner/work/repo/repo",
        )
        unnormalized = self._path_hash(
            cargo_bin="/home/runner/./.cargo//bin/",
            workspace="/home/runner/work/other/../repo/repo/",
        )
        self.assertEqual(canonical, unnormalized)

    def test_relative_cargo_bin_resolves_against_workspace(self) -> None:
        """A workspace-relative CARGO_BIN hashes identically across workspace depths."""
        shallow = self._path_hash(
            cargo_bin=".cargo/bin",
            workspace="/home/runner/work/repo/repo",
        )
        deep = self._path_hash(
            cargo_bin=".cargo/bin",
            workspace="/home/runner/actions-runner/_work/repo/repo",
        )
        explicit = self._path_hash(
            cargo_bin="/home/runner/work/repo/repo/.cargo/bin",
            workspace="/home/runner/work/repo/repo",
        )
        self.assertEqual(shallow, deep)
        self.assertEqual(shallow, explicit)

    def test_unset_workspace_falls_back_to_cwd(self) -> None:
        """When GITHUB_WORKSPACE is unset, relative path resolution uses cwd."""
        with tempfile.TemporaryDirectory() as tmp:
            workspace = os.path.realpath(tmp)
            cargo_bin = os.path.join(os.path.dirname(workspace), ".cargo", "bin")
            from_cwd = self._path_hash(
                cargo_bin=cargo_bin,
                workspace=None,
                runner_os=None,
                cwd=workspace,
            )
            from_env = self._path_hash(
                cargo_bin=cargo_bin,
                workspace=workspace,
                runner_os=None,
                cwd=workspace,
            )
            self.assertEqual(from_cwd, from_env)

    def test_windows_cross_drive_vs_same_drive(self) -> None:
        """Windows cross-drive paths share a hash while same-drive depths stay isolated."""
        cross_shallow = self._path_hash(
            cargo_bin="C:/Users/runneradmin/.cargo/bin",
            workspace=r"D:\a\repo\repo",
            runner_os="Windows",
        )
        cross_backslashes = self._path_hash(
            cargo_bin=r"C:\Users\runneradmin\.cargo\bin",
            workspace=r"D:\a\repo\repo",
            runner_os="Windows",
        )
        cross_deep = self._path_hash(
            cargo_bin="C:/Users/runneradmin/.cargo/bin",
            workspace=r"D:\a\b\c\repo\repo",
            runner_os="Windows",
        )
        same_drive_shallow = self._path_hash(
            cargo_bin="C:/Users/runneradmin/.cargo/bin",
            workspace=r"C:\work\repo\repo",
            runner_os="Windows",
        )
        same_drive_backslashes = self._path_hash(
            cargo_bin=r"C:\Users\runneradmin\.cargo\bin",
            workspace=r"C:\work\repo\repo",
            runner_os="Windows",
        )
        same_drive_deep = self._path_hash(
            cargo_bin="C:/Users/runneradmin/.cargo/bin",
            workspace=r"C:\actions-runner\_work\repo\repo",
            runner_os="Windows",
        )
        driveless_rooted = self._path_hash(
            cargo_bin=r"\cargo\bin",
            workspace=r"D:\a\repo\repo",
            runner_os="Windows",
        )
        explicit_rooted = self._path_hash(
            cargo_bin=r"D:\cargo\bin",
            workspace=r"D:\a\repo\repo",
            runner_os="Windows",
        )
        self.assertEqual(cross_shallow, cross_backslashes)
        self.assertEqual(cross_shallow, cross_deep)
        self.assertEqual(same_drive_shallow, same_drive_backslashes)
        self.assertEqual(driveless_rooted, explicit_rooted)
        self.assertNotEqual(cross_shallow, same_drive_shallow)
        self.assertNotEqual(same_drive_shallow, same_drive_deep)

    def test_missing_cargo_bin_fails(self) -> None:
        """Empty or unset CARGO_BIN exits non-zero with a clear diagnostic."""
        for value in (None, ""):
            proc = _run_cargo_bin(
                cargo_bin=value,
                workspace="/home/runner/work/repo/repo",
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn(b"CARGO_BIN", proc.stderr)

    def test_action_yml_cache_key_includes_path_hash(self) -> None:
        """action.yml keys the blockwatch binary cache on steps.cargo-bin.outputs.path-hash."""
        with open(ACTION_YML, encoding="utf-8") as handle:
            content = handle.read()
        self.assertRegex(
            content,
            r"key:\s*\$\{\{\s*runner\.os\s*\}\}-\$\{\{\s*runner\.arch\s*\}\}-blockwatch-"
            r"\$\{\{\s*steps\.blockwatch-version\.outputs\.version\s*\}\}-"
            r"\$\{\{\s*steps\.cargo-bin\.outputs\.path-hash\s*\}\}",
        )
