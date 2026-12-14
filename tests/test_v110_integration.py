"""v1.1.0 Wave 2: sync_mirror.py and orca_handoff.py resolve the same mirror targets (V11-06).

orca_handoff.py tells the remote agent which base branch to start from; sync_mirror.py later previews the
feature branch against a base branch, pulls it and anchors the sync. If the two ever disagreed (for example
when the mirror's default branch is named differently from the local branch), the reviewed diff would be
computed against a different base than the one the agent branched from.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fixtures import call_main, commit_local, git, git_out, init_bare, init_repo, push_remote

import common
import orca_handoff
import sync_mirror
from common import ConfigError

# Explicit Orca selectors keep HandoffContext from asking a real Orca installation anything.
ORCA_ARGS = ["--orca-env", "test-env", "--orca-repo", "name:app"]


class TestResolverParity(unittest.TestCase):
    """Dual-remote repository whose mirror default branch (`trunk`) differs from the local branch."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "app"
        self.github_bare = self.root / "github.git"
        init_bare(self.github_bare, branch="trunk")
        init_repo(self.repo, branch="dev-local")
        git(self.repo, "commit", "--allow-empty", "-m", "root")
        self.base_tip = commit_local(self.repo, {"app.py": "print('v1')\n"}, "initial")
        git(self.repo, "remote", "add", "origin", str(self.root / "origin.git"))
        git(self.repo, "remote", "add", "github", str(self.github_bare))
        git(self.repo, "push", "github", "HEAD:refs/heads/trunk", "HEAD:refs/heads/release", "HEAD:refs/heads/stable")
        # What `git clone` / `git remote set-head github --auto` records; read offline by both scripts.
        git(self.repo, "fetch", "github")
        git(self.repo, "remote", "set-head", "github", "trunk")
        self.git_common_dir = Path(git_out(self.repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        for patcher in (
            mock.patch.object(orca_handoff, "resolve_orca_exe", return_value=None),
            mock.patch.object(orca_handoff, "resolve_gh_exe", return_value=None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    # -- helpers --------------------------------------------------------------

    def contexts(self, sync_extra: list[str] = (), handoff_extra: list[str] = ()):
        repo_args = ["--repo-path", str(self.repo)]
        sync_args = sync_mirror.build_parser().parse_args(["status", *repo_args, *sync_extra])
        handoff_args = orca_handoff.build_parser().parse_args(["status", *repo_args, *ORCA_ARGS, *handoff_extra])
        return sync_mirror.SyncContext(sync_args), orca_handoff.HandoffContext(handoff_args)

    @staticmethod
    def resolved(ctx) -> tuple[str, str, str, str]:
        return (ctx.mirror.get("remote"), ctx.mirror.get("mode"), ctx.local_branch, ctx.mirror_base_branch)

    def assert_parity(self, expected_base: str, *, sync_extra: list[str] = (), handoff_extra: list[str] = ()) -> None:
        sync_ctx, handoff_ctx = self.contexts(sync_extra, handoff_extra)
        self.assertEqual(self.resolved(sync_ctx), self.resolved(handoff_ctx))
        self.assertEqual(sync_ctx.mirror_base_branch, expected_base)
        # Both report the same provenance, not just the same value.
        self.assertEqual(sync_ctx.targets, handoff_ctx.targets)

    def write_config(self, **values) -> None:
        (self.git_common_dir / common.PROJECT_CONFIG_NAME).write_text(json.dumps(values), encoding="utf-8")

    def write_state(self, **values) -> None:
        (self.git_common_dir / common.SYNC_STATE_FILE_NAME).write_text(json.dumps(values), encoding="utf-8")

    # -- tests ----------------------------------------------------------------

    def test_default_follows_the_mirror_remote_head_in_both_scripts(self) -> None:
        sync_ctx, _ = self.contexts()
        self.assertEqual(self.resolved(sync_ctx), ("github", "dual_remote", "dev-local", "trunk"))
        self.assertEqual(sync_ctx.targets.mirror_base_branch_source, common.SOURCE_DEFAULT)
        self.assertIn("remote HEAD", sync_ctx.targets.mirror_base_branch_detail)
        self.assert_parity("trunk")

    def test_every_priority_level_resolves_identically(self) -> None:
        self.write_state(github_remote="github", github_branch="stable", gitlab_branch="dev-local")
        self.assert_parity("stable")
        self.write_config(mirror_base_branch="release")
        self.assert_parity("release")
        self.assert_parity("feature-base", sync_extra=["--mirror-base-branch", "feature-base"],
                           handoff_extra=["--mirror-base-branch", "feature-base"])  # fmt: skip
        # Backward-compatible aliases of each script land on the same value.
        self.assert_parity("legacy", sync_extra=["--github-branch", "legacy"], handoff_extra=["--base-branch", "legacy"])
        self.assert_parity("release", sync_extra=["--github-remote", "github"], handoff_extra=["--mirror-remote", "github"])

    def test_state_recorded_for_another_remote_is_ignored_by_both(self) -> None:
        self.write_state(github_remote="origin", github_branch="stable")
        self.assert_parity("trunk", sync_extra=["--mirror-remote", "github"], handoff_extra=["--mirror-remote", "github"])

    def test_sync_refuses_a_vanished_state_remote_instead_of_guessing(self) -> None:
        # The anchors in the state belong to the recorded remote; sync must not apply them to another one.
        self.write_state(github_remote="renamed", github_branch="stable")
        with self.assertRaisesRegex(ConfigError, "renamed"):
            self.contexts()
        sync_args = sync_mirror.build_parser().parse_args(["status", "--repo-path", str(self.repo), "--mirror-remote", "github"])
        self.assertEqual(sync_mirror.SyncContext(sync_args).mirror_base_branch, "trunk")

    def test_offline_commands_still_work_without_a_resolvable_remote(self) -> None:
        self.write_state(github_remote="renamed", github_branch="stable")
        git(self.repo, "remote", "remove", "github")
        rc, out, err = call_main(sync_mirror, ["discard", "--repo-path", str(self.repo)])
        self.assertEqual(rc, 0, out + err)
        self.assertIn("No active preview", out)
        rc, out, err = call_main(sync_mirror, ["pull", "--abort", "--repo-path", str(self.repo)])
        self.assertEqual(rc, 0, out + err)
        self.assertIn("No pending pull", out)

    def test_preview_diff_base_is_the_branch_the_agent_was_told_to_start_from(self) -> None:
        _, handoff_ctx = self.contexts()
        told = handoff_ctx.mirror_base_branch
        # The mirror base moved on after the agent branched; review must diff against the merge-base with it.
        feature = push_remote(self.github_bare, "feat/x", {"feature.py": "x = 1\n"}, base=told)
        push_remote(self.github_bare, told, {"other.py": "y = 2\n"}, base=told)
        rc, out, err = call_main(sync_mirror, ["review", "--branch", "feat/x", "--stat", "--repo-path", str(self.repo)])
        self.assertEqual(rc, 0, out + err)
        self.assertIn(f"Fetching github/{told}", out)
        self.assertIn(f"VERIFIED_SHA        : {feature}", out)
        self.assertIn(f"BASE_SHA            : {self.base_tip}", out)
        self.assertIn(f"--expect-sha {feature} --expect-base {self.base_tip}", out)
        self.assertNotIn("other.py", out)

    def test_ambiguous_remote_error_names_every_config_location(self) -> None:
        git(self.repo, "remote", "rename", "github", "mirror")
        git(self.repo, "remote", "add", "upstream", str(self.root / "upstream.git"))
        rc, out, err = call_main(sync_mirror, ["status", "--repo-path", str(self.repo)])
        self.assertEqual(rc, 1)
        for hint in ("--mirror-remote", common.PROJECT_CONFIG_NAME, "GEMINI2ORCA_CONFIG",
                     "config.local.json", "gemini2orca.local.json (legacy)"):  # fmt: skip
            self.assertIn(hint, err)


if __name__ == "__main__":
    unittest.main()
