"""Black-box tests for targeted shallow/treeless git fetching and ephemeral auth."""

from __future__ import annotations

import base64
import http.server
import os
import pathlib
import shutil
import subprocess
import tempfile
import threading

from .harness import (
    SORTED_FRUIT,
    UNSORTED_FRUIT,
    UNSORTED_VEG,
    ActionTestCase,
    ensure_pinned_blockwatch,
)


def setUpModule() -> None:
    ensure_pinned_blockwatch()


class _AuthCaptureServer:
    """Minimal HTTP server that records Authorization headers on git smart-HTTP probes."""

    def __init__(self) -> None:
        self.auth_headers: list[str | None] = []
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                parent.auth_headers.append(self.headers.get("Authorization"))
                self.send_response(401)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                pass

        self._server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return "http://%s:%s" % (host, port)

    def __enter__(self) -> _AuthCaptureServer:
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)


class TargetedGitFetchTest(ActionTestCase):
    """Verify shallow depth-1 checkouts fetch only required refs/history without leaking."""

    def setUp(self) -> None:
        super().setUp()
        self.remote = os.path.join(self.workspace, "remote.git")
        self.remote_uri = pathlib.Path(self.remote).as_uri()
        self._git_in(self.workspace, "init", "--bare", "-q", self.remote)
        self._git_in(self.remote, "config", "uploadpack.allowFilter", "true")
        self._git_in(self.remote, "config", "uploadpack.allowAnySHA1InWant", "true")
        self.git("remote", "add", "origin", self.remote_uri)
        self.default_branch = self.git("rev-parse", "--abbrev-ref", "HEAD")

        # Add an unrelated branch and tag to verify targeted fetches ignore both.
        self.git("checkout", "-q", "-b", "assets")
        self.write("assets/banner.txt", "unrelated asset branch\n")
        self.commit("add unrelated asset")
        self.git("push", "-q", "origin", "assets")
        self.git("tag", "v0.1.0")
        self.git("push", "-q", "origin", "v0.1.0")
        self.git("checkout", "-q", self.default_branch)

    def _git_in(self, cwd: str, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git"] + list(args),
            cwd=cwd,
            env=self.git_env,
            capture_output=True,
            text=True,
            check=check,
        )

    def _create_shallow_clone(self, ref: str, sha: str, remote_uri: str | None = None) -> str:
        """Create a depth-1 clone of `ref` checked out at `sha`, matching actions/checkout."""
        clone = tempfile.mkdtemp(prefix="shallow-", dir=self.workspace)
        self._git_in(clone, "init", "-q")
        self._git_in(clone, "remote", "add", "origin", remote_uri or self.remote_uri)
        self._git_in(clone, "fetch", "-q", "--no-tags", "--depth=1", "origin", ref)
        self._git_in(clone, "checkout", "-q", "--detach", sha)
        return clone

    def _swap_repo(self, clone: str) -> None:
        shutil.rmtree(self.repo)
        os.rename(clone, self.repo)

    def _simulate_shallow_checkout(self, ref: str, sha: str, remote_uri: str | None = None) -> None:
        """Replace `self.repo` with a fresh depth-1 clone of `ref` matching actions/checkout."""
        self._swap_repo(self._create_shallow_clone(ref, sha, remote_uri))

    def _push_pr_merge_ref(
        self,
        number: int,
        base_sha: str,
        head_sha: str,
        message: str = "Merge PR",
        *,
        force: bool = False,
    ) -> str:
        """Synthesize and push GitHub's `refs/pull/<number>/merge` commit."""
        self.git("checkout", "-q", "--detach", base_sha)
        self.git("merge", "-q", "--no-ff", "-m", message, head_sha)
        merge_sha = self.git("rev-parse", "HEAD")
        force_flag = ["--force"] if force else []
        self.git("push", "-q", *force_flag, "origin", "%s:refs/pull/%d/merge" % (merge_sha, number))
        return merge_sha

    def test_pull_request_shallow_checkout_fetches_treeless_and_prevents_base_suppression_leak(
        self,
    ) -> None:
        """PR checkout unshallows treelessly without leaking base suppressions or fetching extras."""
        # Build history on main, including an old suppression commit before the fork point.
        self.commit_notes("base commit with suppression\n\nblockwatch-suppress: docs/a.md\n")
        fork_sha = self.commit_notes("fork point", "Fork notes.\n")

        # Advance main past the fork point with an unrelated broken block.
        self.write("docs/b.md", UNSORTED_VEG)
        main_tip = self.commit("main advances with broken veg")
        self.git("push", "-q", "origin", "%s:refs/heads/main" % main_tip)

        # Create PR branch from fork_sha breaking docs/a.md without suppressing it.
        self.git("checkout", "-q", "-b", "pr-branch", fork_sha)
        pr_head = self.break_fruit("pr breaks fruit")
        merge_sha = self._push_pr_merge_ref(7, main_tip, pr_head, "Merge pr-branch into main")

        self._simulate_shallow_checkout("refs/pull/7/merge", merge_sha)

        result = self.run_pull_request(
            "",
            number=7,
            base_ref="main",
            sync_base=False,
            GITHUB_REF="refs/pull/7/merge",
            INPUT_ONLY_CHANGED="true",
            INPUT_COMMENT="false",
        )

        self.assertEqual(result.exit_code, 1, result.stderr)
        self.assertEqual(list(result.diagnostics), ["docs/a.md"])
        self.assertEqual(result.json_output("commit_suppressions"), [])
        self.assertEqual(self.git("rev-parse", "--is-shallow-repository"), "false")
        self.assertEqual(
            self.git("config", "--local", "remote.origin.partialclonefilter"), "tree:0"
        )
        # Neither unrelated branches nor tags were fetched.
        self.assertEqual(self.git("tag", "-l"), "")
        self.assertNotIn("origin/assets", self.git("branch", "-r"))

    def test_pull_request_rerun_after_merge_ref_rebuilt_still_checks_checked_out_sha(self) -> None:
        """A PR re-run still fetches the original merge commit's history if refs/pull/N/merge moved."""
        self.commit_notes("old base suppression\n\nblockwatch-suppress: docs/a.md\n")
        fork_sha = self.commit_notes("fork point", "Fork.\n")
        self.git("push", "-q", "origin", "%s:refs/heads/main" % fork_sha)

        # First PR revision -> M1; check it out at depth 1 before refs/pull/9/merge moves.
        self.git("checkout", "-q", "-b", "pr-v1", fork_sha)
        pr_v1 = self.break_fruit("v1 breaks fruit\n\nblockwatch-suppress: docs/a.md:fruit\n")
        m1 = self._push_pr_merge_ref(9, fork_sha, pr_v1, "Merge v1")
        clone = self._create_shallow_clone("refs/pull/9/merge", m1)

        # Force-push a completely different PR head -> rebuild refs/pull/9/merge to M2.
        self.git("checkout", "-q", "-b", "pr-v2", fork_sha)
        pr_v2 = self.commit_notes("v2 notes only", "V2 notes.\n")
        self._push_pr_merge_ref(9, fork_sha, pr_v2, "Merge v2", force=True)
        self._swap_repo(clone)

        result = self.run_pull_request(
            "",
            number=9,
            base_ref="main",
            sync_base=False,
            GITHUB_REF="refs/pull/9/merge",
            INPUT_ONLY_CHANGED="true",
            INPUT_COMMENT="false",
        )

        # M1's PR suppression on docs/a.md:fruit must apply, not the older base suppression.
        self.assertEqual(result.exit_code, 0, result.stderr)
        suppressions = result.json_output("commit_suppressions")
        self.assertEqual([item["address"] for item in suppressions], ["docs/a.md:fruit"])

    def test_pull_request_succeeds_when_remote_disables_partial_clone_filter(self) -> None:
        """When the server disables uploadpack.allowFilter, PR fetch still works cleanly."""
        self._git_in(self.remote, "config", "uploadpack.allowFilter", "false")
        main_tip = self.commit_notes("base tip", "Main notes.\n")
        self.git("push", "-q", "origin", "%s:refs/heads/main" % main_tip)

        self.git("checkout", "-q", "-b", "pr-branch", self.base_sha)
        pr_head = self.break_fruit("pr breaks fruit\n\nblockwatch-suppress: docs/a.md\n")
        merge_sha = self._push_pr_merge_ref(8, main_tip, pr_head, "Merge pr-branch into main")

        self._simulate_shallow_checkout("refs/pull/8/merge", merge_sha)

        result = self.run_pull_request(
            "",
            number=8,
            base_ref="main",
            sync_base=False,
            GITHUB_REF="refs/pull/8/merge",
            INPUT_COMMENT="false",
        )

        self.assertEqual(result.exit_code, 0, result.stderr)
        self.assertEqual(len(result.json_output("commit_suppressions")), 1)
        self.assertEqual(self.git("tag", "-l"), "")
        self.assertNotIn("origin/assets", self.git("branch", "-r"))

    def test_linear_push_uses_shallow_deepen_fast_path_without_unshallowing(self) -> None:
        """A linear multi-commit push deepens only the pushed commits and stays shallow."""
        self.commit_notes("older commit", "Old.\n")
        before = self.commit_notes("before push", "Before.\n")
        self.break_fruit("first pushed commit breaks fruit")
        head = self.commit_notes("second pushed commit\n\nblockwatch-suppress: docs/a.md\n")
        self.git("push", "-q", "origin", "%s:refs/heads/main" % head)

        self._simulate_shallow_checkout("refs/heads/main", head)

        result = self.run_action(
            event={"before": before, "forced": False, "commits": [{}, {}]},
            event_name="push",
            GITHUB_REF="refs/heads/main",
        )

        self.assertEqual(result.exit_code, 0, result.stderr)
        self.assertEqual(len(result.json_output("commit_suppressions")), 1)
        # Linear fast path stayed shallow and never configured partial clone.
        self.assertEqual(self.git("rev-parse", "--is-shallow-repository"), "true")
        self.assertEqual(self.git("tag", "-l"), "")
        self.assertNotIn("origin/assets", self.git("branch", "-r"))

    def test_truncated_twenty_commit_push_skips_deepen_and_fetches_treelessly(self) -> None:
        """A 20-entry `commits` webhook payload (GitHub's cap) goes straight to treeless unshallow."""
        before = self.commit_notes("before push", "Before.\n")
        head = self.break_fruit("break fruit")
        self.git("push", "-q", "origin", "%s:refs/heads/main" % head)

        self._simulate_shallow_checkout("refs/heads/main", head)

        result = self.run_action(
            event={"before": before, "forced": False, "commits": [{} for _ in range(20)]},
            event_name="push",
            GITHUB_REF="refs/heads/main",
            INPUT_ONLY_CHANGED="true",
        )

        self.assertEqual(result.exit_code, 1, result.stderr)
        self.assertEqual(list(result.diagnostics), ["docs/a.md"])
        self.assertEqual(self.git("rev-parse", "--is-shallow-repository"), "false")
        self.assertEqual(
            self.git("config", "--local", "remote.origin.partialclonefilter"), "tree:0"
        )

    def test_push_falls_back_to_github_ref_when_remote_rejects_raw_sha_wants(self) -> None:
        """When the server disallows raw SHA wants, push fetch falls back cleanly to GITHUB_REF."""
        self._git_in(self.remote, "config", "uploadpack.allowAnySHA1InWant", "false")
        self._git_in(self.remote, "config", "uploadpack.allowReachableSHA1InWant", "false")
        before = self.commit_notes("before push", "Before.\n")
        head = self.break_fruit("break fruit")
        self.git("push", "-q", "origin", "%s:refs/heads/main" % head)

        self._simulate_shallow_checkout("refs/heads/main", head)

        result = self.run_action(
            event={"before": before, "forced": False, "commits": [{}]},
            event_name="push",
            GITHUB_REF="refs/heads/main",
            INPUT_ONLY_CHANGED="true",
        )

        self.assertEqual(result.exit_code, 1, result.stderr)
        self.assertEqual(list(result.diagnostics), ["docs/a.md"])

    def test_push_fetches_checked_out_sha_even_after_branch_was_force_pushed_elsewhere(
        self,
    ) -> None:
        """If GITHUB_REF was later force-pushed away, deepening still targets GITHUB_SHA."""
        self.commit_notes("earlier history", "Earlier.\n")
        self.write("docs/b.md", UNSORTED_VEG)
        parent = self.commit("pre-existing broken veg")
        checked_out = self.commit_notes("notes only on checked_out", "Checked out.\n")
        self.git("push", "-q", "origin", "%s:refs/heads/topic" % checked_out)

        # Checkout `checked_out` at depth 1 before `topic` is force-pushed elsewhere.
        clone = self._create_shallow_clone("refs/heads/topic", checked_out)

        # Force-push `refs/heads/topic` to an unrelated branch tip.
        self.git("checkout", "-q", "--orphan", "unrelated")
        self.write("docs/notes.md", "Unrelated history.\n")
        unrelated = self.commit("unrelated tip")
        self.git("push", "-q", "--force", "origin", "%s:refs/heads/topic" % unrelated)
        self._swap_repo(clone)

        # New-branch push must deepen `checked_out` -> `parent`, not treat `checked_out` as root.
        result = self.run_action(
            event={"before": "0" * 40, "forced": False},
            event_name="push",
            GITHUB_REF="refs/heads/topic",
            INPUT_ONLY_CHANGED="true",
        )

        self.assertEqual(result.exit_code, 0, result.stderr)
        self.assertEqual(self.git("rev-parse", "%s^1" % checked_out), parent)

    def test_merge_push_unshallows_treelessly_to_prevent_base_suppression_leak(self) -> None:
        """A push containing a merge commit falls back to treeless unshallow and avoids leaks."""
        fork_sha = self.commit_notes("old main commit\n\nblockwatch-suppress: docs/a.md\n")
        self.commit_notes("main step 1", "Step 1.\n")
        before = self.commit_notes("main step 2", "Step 2.\n")

        self.git("checkout", "-q", "-b", "feature", fork_sha)
        feature_sha = self.break_fruit("feature breaks fruit")

        self.git("checkout", "-q", self.default_branch)
        self.git("merge", "-q", "--no-ff", "-m", "Merge feature", feature_sha)
        merge_sha = self.git("rev-parse", "HEAD")
        self.git("push", "-q", "origin", "%s:refs/heads/main" % merge_sha)

        self._simulate_shallow_checkout("refs/heads/main", merge_sha)

        result = self.run_action(
            event={"before": before, "forced": False, "commits": [{}]},
            event_name="push",
            GITHUB_REF="refs/heads/main",
            INPUT_ONLY_CHANGED="true",
        )

        self.assertEqual(result.exit_code, 1, result.stderr)
        self.assertEqual(list(result.diagnostics), ["docs/a.md"])
        self.assertEqual(result.json_output("commit_suppressions"), [])
        self.assertEqual(self.git("rev-parse", "--is-shallow-repository"), "false")

    def test_new_branch_push_deepens_by_one_so_head_is_not_misclassified_as_root(self) -> None:
        """A depth-1 new-branch push fetches HEAD^1 instead of diffing the whole tree as root."""
        self.commit_notes("earlier history", "Earlier.\n")
        self.write("docs/b.md", UNSORTED_VEG)
        self.commit("pre-existing broken veg")
        head = self.commit_notes("touch only notes", "Updated notes.\n")
        self.git("push", "-q", "origin", "%s:refs/heads/new-branch" % head)

        self._simulate_shallow_checkout("refs/heads/new-branch", head)

        result = self.run_action(
            event={"before": "0" * 40, "forced": False},
            event_name="push",
            GITHUB_REF="refs/heads/new-branch",
            INPUT_ONLY_CHANGED="true",
        )

        self.assertEqual(result.exit_code, 0, result.stderr)
        self.assertEqual(self.git("rev-parse", "--is-shallow-repository"), "true")

    def test_initial_root_commit_push_diffs_root_without_failing_on_missing_parent(self) -> None:
        """Pushing the single root commit of a fresh repository diffs with `--root` cleanly."""
        fresh_remote = os.path.join(self.workspace, "fresh.git")
        fresh_uri = pathlib.Path(fresh_remote).as_uri()
        self._git_in(self.workspace, "init", "--bare", "-q", fresh_remote)

        fresh_work = os.path.join(self.workspace, "fresh-work")
        os.makedirs(os.path.join(fresh_work, "docs"))
        self._git_in(fresh_work, "init", "-q")
        self._git_in(fresh_work, "config", "user.email", "test@example.com")
        self._git_in(fresh_work, "config", "user.name", "Test")
        self._git_in(fresh_work, "config", "commit.gpgsign", "false")
        with open(os.path.join(fresh_work, "docs", "a.md"), "w", encoding="utf-8") as handle:
            handle.write(UNSORTED_FRUIT)
        self._git_in(fresh_work, "add", "-A")
        self._git_in(fresh_work, "commit", "-q", "-m", "root commit")
        root_sha = self._git_in(fresh_work, "rev-parse", "HEAD").stdout.strip()
        self._git_in(fresh_work, "remote", "add", "origin", fresh_uri)
        self._git_in(fresh_work, "push", "-q", "origin", "%s:refs/heads/main" % root_sha)

        self._simulate_shallow_checkout("refs/heads/main", root_sha, remote_uri=fresh_uri)

        result = self.run_action(
            event={"before": "0" * 40, "forced": False},
            event_name="push",
            GITHUB_REF="refs/heads/main",
            INPUT_ONLY_CHANGED="true",
        )

        self.assertEqual(result.exit_code, 1, result.stderr)
        self.assertEqual(list(result.diagnostics), ["docs/a.md"])

    def test_force_push_does_not_fetch_orphaned_before_commit(self) -> None:
        """A force-push deepens only HEAD^1 and falls back to the head commit, not `before`."""
        self.commit_notes("earlier history", "Earlier.\n")
        self.write("docs/b.md", UNSORTED_VEG)
        common = self.commit("pre-existing broken veg")

        # Push the soon-to-be-replaced commit so the remote retains it in its object store.
        self.write("docs/a.md", UNSORTED_FRUIT)
        orphaned_before = self.commit("replaced commit")
        self.git("push", "-q", "origin", "%s:refs/heads/topic" % orphaned_before)

        # Force-push a clean commit on top of `common`.
        self.git("checkout", "-q", "--detach", common)
        self.write("docs/a.md", SORTED_FRUIT)
        head = self.commit_notes("force-pushed clean commit", "Clean.\n")
        self.git("push", "-q", "--force", "origin", "%s:refs/heads/topic" % head)

        self._simulate_shallow_checkout("refs/heads/topic", head)

        result = self.run_action(
            event={"before": orphaned_before, "forced": True},
            event_name="push",
            GITHUB_REF="refs/heads/topic",
            INPUT_ONLY_CHANGED="true",
        )

        self.assertEqual(result.exit_code, 0, result.stderr)
        self.assertIn("a force-push", result.stdout)
        self.assertNotEqual(
            self._git_in(
                self.repo, "cat-file", "-e", "%s^{commit}" % orphaned_before, check=False
            ).returncode,
            0,
        )

    def test_workflow_dispatch_never_contacts_origin_on_shallow_checkout(self) -> None:
        """Non-diff events skip git fetch completely even on a depth-1 clone."""
        head = self.commit_notes("clean commit", "Clean.\n")
        self.git("push", "-q", "origin", "%s:refs/heads/main" % head)
        self._simulate_shallow_checkout("refs/heads/main", head)
        self.git("remote", "set-url", "origin", "file:///nonexistent-remote-path")

        result = self.run_action(event={}, event_name="workflow_dispatch")

        self.assertEqual(result.exit_code, 0, result.stderr)
        self.assertEqual(self.git("rev-parse", "--is-shallow-repository"), "true")

    def test_ephemeral_http_auth_is_sent_only_to_matching_server_and_never_persisted(self) -> None:
        """GH_TOKEN is sent via GIT_CONFIG_PARAMETERS for matching origin and never saved."""
        head = self.commit_notes("commit", "Notes.\n")
        self.git("push", "-q", "origin", "%s:refs/heads/main" % head)
        self._simulate_shallow_checkout("refs/heads/main", head)

        token = "secret-fetch-token-123"
        expected_auth = "basic %s" % base64.b64encode(
            ("x-access-token:%s" % token).encode()
        ).decode("ascii")

        with _AuthCaptureServer() as server:
            self.git("remote", "set-url", "origin", "%s/acme/widgets.git" % server.url)

            matched = self.run_pull_request(
                "",
                base_ref="main",
                sync_base=False,
                GITHUB_REF="refs/pull/1/merge",
                GITHUB_SERVER_URL=server.url,
                GH_TOKEN=token,
                INPUT_COMMENT="false",
            )
            self.assertNotEqual(matched.exit_code, 0)
            self.assertIn(expected_auth, server.auth_headers)
            self.assertNotIn(token, matched.stdout)
            self.assertNotIn(token, matched.stderr)

            with open(os.path.join(self.repo, ".git", "config"), encoding="utf-8") as handle:
                git_config = handle.read()
            self.assertNotIn(token, git_config)
            self.assertNotIn("extraheader", git_config)

            # Mismatched host, malformed port, and userinfo URLs must not crash or leak token.
            host_port = server.url.partition("://")[2]
            for bad_server_url in (
                "https://github.com",
                "http://127.0.0.1:99999",
                "http://user=1@%s" % host_port,
            ):
                server.auth_headers.clear()
                res = self.run_pull_request(
                    "",
                    base_ref="main",
                    sync_base=False,
                    GITHUB_REF="refs/pull/1/merge",
                    GITHUB_SERVER_URL=bad_server_url,
                    GH_TOKEN=token,
                    INPUT_COMMENT="false",
                )
                self.assertNotEqual(res.exit_code, 0)
                self.assertNotIn("Traceback", res.stderr)
                self.assertTrue(server.auth_headers)
                self.assertEqual(server.auth_headers, [None] * len(server.auth_headers))
