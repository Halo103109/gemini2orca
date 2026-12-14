"""Regression tests for P1/P2 findings in sync_mirror.py: state machine, recovery, isolation, review."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from fixtures import (
    SECRET,
    DualRemoteCase,
    call_main,
    commit_local,
    git,
    git_out,
    init_bare,
    plumb_commit,
    push_remote,
    tree_map,
)

import sync_mirror
from common import Gemini2OrcaError, RepoLock, RunResult


def preview_apply(case, branch: str) -> list[str]:
    """`preview --apply` bound to the reviewed tip, as required since v1.1.0."""
    return ["preview", "--branch", branch, "--apply", "--expect-sha", git_out(case.github_bare, "rev-parse", f"refs/heads/{branch}")]


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-I", "-c", "pass"])
    proc.wait()
    return proc.pid


class TestGitIsolation(DualRemoteCase):
    """P1-2: repository hooks, signing and drivers never run or interfere."""

    HOOK = "#!/bin/sh\necho ran >> \"$(git rev-parse --git-common-dir)/hook-ran\"\nexit 1\n"

    def hook_ran(self) -> bool:
        return (self.local / ".git" / "hook-ran").exists()

    def test_rejected_branch_hook_does_not_run_on_discard(self) -> None:
        git(self.local, "config", "core.hooksPath", ".husky")
        push_remote(self.github_bare, "feat/hook", {".husky/post-checkout": ("100755", self.HOOK), "app.py": "x = 1\n"})
        out = self.ok(*preview_apply(self, "feat/hook"))
        self.assertIn("[HIGH-RISK] .husky/post-checkout", out)
        self.ok("discard")
        self.assertFalse(self.hook_ran())
        self.assertEqual(self.porcelain(), "")

    def test_failing_hooks_and_signing_do_not_affect_push(self) -> None:
        hooks = {f".husky/{h}": ("100755", self.HOOK) for h in ("pre-commit", "commit-msg", "pre-push", "reference-transaction")}
        commit_local(self.local, {**hooks, "app.py": "print('v2')\n"})
        for key, value in (("core.hooksPath", ".husky"), ("commit.gpgsign", "true"), ("gpg.program", "false"), ("push.gpgSign", "if-asked")):
            git(self.local, "config", key, value)
        self.ok("push", "--execute")
        self.assertFalse(self.hook_ran())
        self.assertEqual(self.mirror_text("app.py"), "print('v2')\n")

    def test_inherited_git_environment_is_ignored(self) -> None:
        commit_local(self.local, {"app.py": "print('v2')\n"})
        elsewhere = str(self.root / "elsewhere")
        res = self.sync("push", "--execute", env={"GIT_DIR": elsewhere, "GIT_INDEX_FILE": elsewhere, "GIT_GLOB_PATHSPECS": "1"})
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.mirror_text("app.py"), "print('v2')\n")

    def test_internal_tags_are_not_pushed(self) -> None:
        git(self.local, "config", "push.followTags", "true")
        commit_local(self.local, {"app.py": "print('v2')\n"})
        git(self.local, "tag", "-a", "internal-1", "-m", "internal", self.mirror_tip())
        self.ok("push", "--execute")
        self.assertEqual(git_out(self.github_bare, "tag"), "")

    def test_lfs_is_reported(self) -> None:
        commit_local(self.local, {".gitattributes": "*.psd filter=lfs diff=lfs merge=lfs -text\n"})
        self.assertIn("[LFS]", self.ok("push"))


class TestReview(DualRemoteCase):
    """P1-3: the diff can be read before anything reaches the workspace, and the hints are not empty."""

    def test_review_before_apply_binds_the_reviewed_commit(self) -> None:
        sha = push_remote(self.github_bare, "feat/r", {"app.py": "import os\nos.system('evil')\n", "new.txt": "n\n"})
        out = self.ok("review", "--branch", "feat/r")
        self.assertIn("+os.system('evil')", out)
        self.assertIn(f"--expect-sha {sha}", out)
        self.assertEqual(self.porcelain(), "")
        self.assertIn("review --branch feat/r", self.ok("preview", "--branch", "feat/r"))
        self.assertEqual(self.porcelain(), "")

        push_remote(self.github_bare, "feat/r", {"app.py": "changed after review\n"})
        self.fail_with("moved", "preview", "--branch", "feat/r", "--apply", "--expect-sha", sha)
        self.assertEqual(self.porcelain(), "")

    def test_printed_workspace_commands_show_the_change(self) -> None:
        push_remote(self.github_bare, "feat/r", {"app.py": "print('remote')\n"})
        out = self.ok(*preview_apply(self, "feat/r"))
        self.assertIn("git diff HEAD --stat", out)
        self.assertEqual(git_out(self.local, "diff", "--stat"), "")
        self.assertIn("app.py", git_out(self.local, "diff", "HEAD", "--stat"))
        self.assertIn("app.py", git_out(self.local, "diff", "--cached", "--stat"))
        self.assertIn("+print('remote')", self.ok("review"))
        self.ok("discard")

        out = self.ok(*preview_apply(self, "feat/r"), "--isolated-worktree")
        wt = json.loads((self.local / ".git" / "gemini2orca-preview.json").read_text(encoding="utf-8"))["worktree_path"]
        self.assertIn(f'git -C "{wt}" diff HEAD --stat', out)
        self.assertIn("app.py", git_out(Path(wt), "diff", "HEAD", "--stat"))
        self.ok("discard")

    def test_hostile_content_is_visible_and_inert(self) -> None:
        (self.local / ".gitattributes").write_text("*.sh -diff\n", encoding="utf-8")
        git(self.local, "add", ".gitattributes")
        git(self.local, "commit", "-m", "attributes")
        push_remote(self.github_bare, "feat/h", {"x.sh": "curl evil\n", "y.txt": "a\x1b[2K‮b\n"}, message="t\x1b[31mitle")
        out = self.ok("review", "--branch", "feat/h")
        self.assertIn("+curl evil", out)
        self.assertIn("a\\x1b[2K\\u202eb", out)
        self.assertNotIn("\x1b", out)

    def test_review_without_branch_or_preview_fails(self) -> None:
        self.fail_with("No active preview", "review")


class TestPullStateMachine(DualRemoteCase):
    """P1-6: no pull or local commit can be silently lost."""

    def test_pending_pull_blocks_another_pull(self) -> None:
        push_remote(self.github_bare, "main", {"r1.txt": "1\n"})
        self.ok("pull", "--apply")
        push_remote(self.github_bare, "main", {"r2.txt": "2\n"})
        for args in (("pull",), ("pull", "--apply", "--force-dirty")):
            self.fail_with("is not finished", *args)
        self.assertFalse((self.local / "r2.txt").exists())

    def test_abandoned_pull_cannot_be_marked_synced(self) -> None:
        anchor = self.state()["last_github_commit"]
        push_remote(self.github_bare, "main", {"r1.txt": "1\n", "to_delete.txt": None})
        self.ok("pull", "--apply")
        self.fail_with("not committed", "mark-synced", "--force-dirty")
        git(self.local, "reset", "--hard")
        self.fail_with("not committed", "mark-synced")
        self.assertEqual(self.state()["last_github_commit"], anchor)
        self.ok("pull", "--abort")
        self.assertEqual(self.state()["pending_github_commit"], "")
        self.ok("pull", "--apply")
        self.assertTrue((self.local / "r1.txt").exists())

    def test_partially_committed_pull_is_refused(self) -> None:
        push_remote(self.github_bare, "main", {"r1.txt": "1\n", "r2.txt": "2\n"})
        self.ok("pull", "--apply")
        git(self.local, "reset", "-q", "--", "r2.txt")
        git(self.local, "commit", "-m", "only r1")
        (self.local / "r2.txt").unlink()
        self.assertIn("r2.txt", self.fail_with("1 path(s) are unchanged", "mark-synced"))

    def test_abort_restores_workspace_exactly(self) -> None:
        push_remote(self.github_bare, "main", {"app.py": "remote\n", "n/new.txt": "1\n", "to_delete.txt": None})
        self.ok("pull", "--apply")
        self.ok("pull", "--abort")
        self.assertEqual(self.porcelain(), "")
        self.assertFalse((self.local / "n").exists())
        self.assertIn("No pending pull", self.ok("pull", "--abort"))
        self.assert_env_intact()

    def test_conflict_can_be_resolved_or_aborted(self) -> None:
        commit_local(self.local, {"app.py": "print('local')\n"})
        tip = push_remote(self.github_bare, "main", {"app.py": "print('remote')\n", "extra.txt": "e\n"})
        self.fail_with("conflicts in: app.py", "pull", "--apply")
        self.assertEqual(self.state()["pending_github_commit"], tip)
        self.fail_with("Unresolved merge conflicts", "mark-synced", "--force-dirty")
        self.ok("pull", "--abort")
        self.assertEqual(self.porcelain(), "")
        self.assertEqual((self.local / "app.py").read_text(encoding="utf-8"), "print('local')\n")

        self.fail_with("conflicts in: app.py", "pull", "--apply")
        (self.local / "app.py").write_text("print('merged')\n", encoding="utf-8", newline="\n")
        git(self.local, "add", "-A")
        git(self.local, "commit", "-m", "resolve")
        self.ok("mark-synced")
        self.assertEqual(self.state()["last_github_commit"], tip)
        self.ok("push", "--execute")
        self.assertEqual(self.mirror_text("app.py"), "print('merged')\n")

    def test_keeping_the_local_version_needs_explicit_confirmation(self) -> None:
        commit_local(self.local, {"app.py": "print('local')\n"})
        push_remote(self.github_bare, "main", {"app.py": "print('remote')\n", "extra.txt": "e\n"})
        self.fail_with("conflicts in", "pull", "--apply")
        git(self.local, "checkout", "HEAD", "--", "app.py")
        git(self.local, "add", "-A")
        git(self.local, "commit", "-m", "ours")
        self.fail_with("--confirm-landed", "mark-synced")
        self.ok("mark-synced", "--confirm-landed")
        self.ok("push", "--execute")
        self.assertEqual(self.mirror_text("app.py"), "print('local')\n")

    def test_change_already_present_locally_counts_as_landed(self) -> None:
        commit_local(self.local, {"app.py": "same\n"})
        push_remote(self.github_bare, "main", {"app.py": "same\n"})
        self.ok("pull", "--apply")
        self.ok("mark-synced")

    def test_unpushed_commit_survives_mark_synced(self) -> None:
        commit_local(self.local, {"unpushed.txt": "U\n"})
        push_remote(self.github_bare, "main", {"r.txt": "R\n"})
        self.ok("pull", "--apply")
        git(self.local, "commit", "-m", "apply")
        self.ok("mark-synced")
        self.ok("push", "--execute")
        self.assertEqual(self.mirror_text("unpushed.txt"), "U\n")
        self.assertEqual(self.mirror_text("r.txt"), "R\n")
        self.assertIn("up-to-date", self.ok("push", "--execute"))

    def test_dirty_overlap_is_refused_and_unrelated_edits_survive_abort(self) -> None:
        push_remote(self.github_bare, "main", {"app.py": "remote\n"})
        (self.local / "app.py").write_text("my edit\n", encoding="utf-8")
        self.fail_with("overlap", "pull", "--apply", "--force-dirty")
        git(self.local, "checkout", "--", "app.py")
        (self.local / "conf.py").write_text("my other edit\n", encoding="utf-8")
        (self.local / "note.txt").write_text("mine\n", encoding="utf-8")
        self.ok("pull", "--apply", "--force-dirty")
        self.ok("pull", "--abort")
        self.assertEqual((self.local / "conf.py").read_text(encoding="utf-8"), "my other edit\n")
        self.assertEqual((self.local / "note.txt").read_text(encoding="utf-8"), "mine\n")

    def test_mirror_only_files_are_not_deleted_silently(self) -> None:
        push_remote(self.github_bare, "main", {"remote_only.txt": "R\n"})
        self.ok("mark-synced", "--force-reanchor")  # user claims alignment without pulling
        commit_local(self.local, {"app.py": "print('v2')\n"})
        self.assertIn("remote_only.txt", self.fail_with("--prune-mirror-only", "push", "--execute"))
        self.assertIn("remote_only.txt", tree_map(self.github_bare, "main"))

    def test_interrupted_push_is_adopted(self) -> None:
        commit_local(self.local, {"app.py": "print('v2')\n"})
        with mock.patch.object(sync_mirror, "_advance_anchors", side_effect=KeyboardInterrupt):
            rc, _, _ = call_main(sync_mirror, ["push", "--execute", "--repo-path", str(self.local)])
        self.assertEqual(rc, 130)
        self.assertNotEqual(self.state()["last_github_commit"], self.mirror_tip())
        self.ok("push", "--execute")
        self.assertEqual(self.state()["last_github_commit"], self.mirror_tip())

    def test_state_file_fields_stay_compatible(self) -> None:
        path = self.local / ".git" / "github-sync-state.json"
        state = self.state()
        self.assertLessEqual(
            {"github_remote", "github_branch", "mirror_branch", "gitlab_branch", "last_github_commit",
             "last_gitlab_commit", "pending_github_commit", "updated_at"},
            set(state),
        )  # fmt: skip
        path.write_text(json.dumps({**state, "future_field": 1}), encoding="utf-8")
        self.ok("mark-synced")
        self.assertEqual(self.state()["future_field"], 1)


class TestPreviewRecovery(DualRemoteCase):
    """P1-7 / P2-3: interruption, shared refs, locked worktrees and user files."""

    def setUp(self) -> None:
        super().setUp()
        self.tip = push_remote(
            self.github_bare, "feat/p", {"app.py": "remote\n", "n/new.txt": "1\n", "to_delete.txt": None}
        )
        self.preview_file = self.local / ".git" / "gemini2orca-preview.json"

    def _interrupt_after_apply(self):
        real = sync_mirror._apply_filtered_patch

        def apply_then_interrupt(*args):
            real(*args)
            raise KeyboardInterrupt

        return mock.patch.object(sync_mirror, "_apply_filtered_patch", side_effect=apply_then_interrupt)

    def test_interrupt_rolls_back_in_both_modes(self) -> None:
        for extra in ([], ["--isolated-worktree"]):
            with self.subTest(extra=extra), self._interrupt_after_apply():
                rc, _, _ = call_main(
                    sync_mirror, [*preview_apply(self, "feat/p"), *extra, "--repo-path", str(self.local)]
                )
                self.assertEqual(rc, 130)
                self.assertEqual(self.porcelain(), "")
                self.assertFalse((self.local / "n").exists())
                self.assertFalse(self.preview_file.exists())
                self.assertEqual(len(git_out(self.local, "worktree", "list").splitlines()), 1)

    def test_discard_recovers_a_hard_crash(self) -> None:
        """The process dies between applying the patch and marking it active."""
        with self._interrupt_after_apply(), mock.patch.object(sync_mirror, "_undo_preview", side_effect=GitErrorStub):
            call_main(sync_mirror, [*preview_apply(self, "feat/p"), "--repo-path", str(self.local)])
        self.assertEqual(json.loads(self.preview_file.read_text(encoding="utf-8"))["state"], "applying")
        self.assertNotEqual(self.porcelain(), "")
        self.fail_with("state=applying", "push")
        self.ok("discard")
        self.assertEqual(self.porcelain(), "")
        self.assertFalse(self.preview_file.exists())

    def test_tag_with_same_name_and_fetch_head_are_irrelevant(self) -> None:
        git(self.github_bare, "tag", "feat/p", "refs/heads/main")
        out = self.ok("preview", "--branch", "feat/p")
        self.assertIn(f"VERIFIED_SHA        : {self.tip}", out)
        self.assertEqual(git_out(self.local, "for-each-ref", "refs/gemini2orca"), "")

    def test_locked_isolated_worktree_is_not_reported_as_discarded(self) -> None:
        self.ok(*preview_apply(self, "feat/p"), "--isolated-worktree")
        wt = json.loads(self.preview_file.read_text(encoding="utf-8"))["worktree_path"]
        git(self.local, "worktree", "lock", wt)
        self.fail_with("still registered", "discard")
        self.assertTrue(self.preview_file.exists())
        self.assertTrue(Path(wt).exists())
        git(self.local, "worktree", "unlock", wt)
        self.ok("discard")
        self.assertFalse(Path(wt).parent.exists())

    def test_tampered_worktree_path_is_refused(self) -> None:
        self.ok(*preview_apply(self, "feat/p"), "--isolated-worktree")
        record = json.loads(self.preview_file.read_text(encoding="utf-8"))
        victim = self.root / "victim" / "wt"
        victim.mkdir(parents=True)
        self.preview_file.write_text(json.dumps({**record, "worktree_path": str(victim)}), encoding="utf-8")
        self.fail_with("Refusing to delete", "discard")
        self.assertTrue(victim.exists())
        self.preview_file.write_text(json.dumps(record), encoding="utf-8")
        self.ok("discard")

    def test_discard_keeps_files_created_during_the_trial(self) -> None:
        self.ok(*preview_apply(self, "feat/p"))
        (self.local / "evidence.md").write_text("notes\n", encoding="utf-8")
        (self.local / "n" / "mine.txt").write_text("mine\n", encoding="utf-8")
        (self.local / "conf.py").write_text("my edit\n", encoding="utf-8")
        out = self.ok("discard")
        self.assertIn("evidence.md", out)
        self.assertEqual((self.local / "evidence.md").read_text(encoding="utf-8"), "notes\n")
        self.assertEqual((self.local / "n" / "mine.txt").read_text(encoding="utf-8"), "mine\n")
        self.assertEqual((self.local / "conf.py").read_text(encoding="utf-8"), "my edit\n")
        self.assertFalse((self.local / "n" / "new.txt").exists())
        self.assertEqual((self.local / "app.py").read_text(encoding="utf-8"), "print('v1')\n")

    def test_force_discard_never_resets_another_branch(self) -> None:
        self.ok(*preview_apply(self, "feat/p"))
        git(self.local, "stash")
        git(self.local, "checkout", "-b", "other")
        other = commit_local(self.local, {"o.txt": "o\n"})
        self.fail_with("never resets a different branch", "discard", "--force")
        self.assertEqual(git_out(self.local, "rev-parse", "other"), other)
        git(self.local, "checkout", "main")
        self.ok("discard")

    def test_moved_head_needs_force(self) -> None:
        self.ok(*preview_apply(self, "feat/p"))
        git(self.local, "commit", "-m", "accidental")
        self.fail_with("HEAD moved", "discard")
        self.ok("discard", "--force")
        self.assertEqual(self.porcelain(), "")

    def test_type_changes_apply_and_discard(self) -> None:
        commit_local(self.local, {"dir/a.txt": "a\n", "dir/b.txt": "b\n", "plain": "p\n", "lnk": ("120000", "plain")})
        self.ok("push", "--execute")
        push_remote(
            self.github_bare,
            "feat/types",
            {"dir/a.txt": None, "dir/b.txt": None, "dir": "now a file\n", "plain": None, "plain/x.txt": "x\n", "lnk": "file now\n"},
        )
        before = {p: (self.local / p).read_bytes() for p in ("dir/a.txt", "plain", "lnk")}
        for extra in ((), ("--isolated-worktree",)):
            self.ok(*preview_apply(self, "feat/types"), *extra)
            self.ok("discard")
            self.assertEqual(self.porcelain(), "")
            self.assertEqual({p: (self.local / p).read_bytes() for p in before}, before)

    def test_autocrlf_checkout_round_trips(self) -> None:
        git(self.local, "config", "core.autocrlf", "true")
        git(self.local, "rm", "-q", "--cached", "-r", ".")
        git(self.local, "reset", "--hard")
        self.assertIn(b"\r\n", (self.local / "app.py").read_bytes())
        self.ok(*preview_apply(self, "feat/p"))
        self.ok("discard")
        self.assertEqual(self.porcelain(), "")

    def test_submodule_pointer_is_skipped_and_recorded(self) -> None:
        tip = git_out(self.github_bare, "rev-parse", "refs/heads/main")
        git(self.github_bare, "update-ref", "refs/heads/feat/sub", tip)
        clone = self.root / "clone"
        git(self.root, "clone", "-q", "-b", "feat/sub", str(self.github_bare), str(clone))
        git(clone, "update-index", "--add", "--cacheinfo", f"160000,{tip},vendor/sub")
        git(clone, "commit", "-m", "submodule")
        git(clone, "push", "origin", "feat/sub")
        self.assertIn("submodule pointer", self.ok(*preview_apply(self, "feat/sub")))
        self.assertEqual(json.loads(self.preview_file.read_text(encoding="utf-8"))["skipped_paths"], ["vendor/sub"])
        self.ok("discard")


class GitErrorStub(Exception):
    pass


class TestTreeAssembly(DualRemoteCase):
    """P1-12: the mirror index is built from (mode, oid), independent of the filesystem."""

    def test_mode_and_type_transitions_reach_the_mirror(self) -> None:
        commit_local(
            self.local,
            {"lnk": ("120000", "app.py"), "dir/a.txt": "a\n", "dir/b.txt": "b\n", "plain": "p\n", "tofile": "t\n"},
        )
        self.ok("push", "--execute")
        commit_local(
            self.local,
            {
                "tool.sh": ("100644", "#!/bin/sh\necho hi\n"),
                "lnk": "regular now\n",
                "dir/a.txt": None,
                "dir/b.txt": None,
                "dir": "file now\n",
                "plain": None,
                "plain/x.txt": "x\n",
                "tofile": ("120000", "app.py"),
            },
        )
        self.ok("push", "--execute")
        mirror = tree_map(self.github_bare, "main")
        self.assertEqual(mirror, {p: e for p, e in tree_map(self.local, "HEAD").items() if p != "backend/.env"})
        self.assertEqual(mirror["tool.sh"][0], "100644")
        self.assertEqual(mirror["lnk"][0], "100644")
        self.assertEqual(self.mirror_text("app.py"), "print('v1')\n")

    def test_push_uses_no_branches_or_worktrees(self) -> None:
        commit_local(self.local, {"app.py": "v2\n"})
        self.ok("push", "--execute")
        self.assertEqual(git_out(self.local, "for-each-ref", "--format=%(refname)", "refs/heads"), "refs/heads/main")
        self.assertEqual(len(git_out(self.local, "worktree", "list").splitlines()), 1)

    def test_newly_protected_path_is_removed_from_the_mirror(self) -> None:
        commit_local(self.local, {"internal/x.txt": "x\n"})
        self.ok("push", "--execute")
        self.write_config(extra_blocked_paths=["(^|/)internal/"])
        self.assertIn("remain in the mirror's history", self.ok("push", "--execute"))
        self.assertNotIn("internal/x.txt", tree_map(self.github_bare, "main"))

    def test_remote_only_tool_state_is_preserved(self) -> None:
        push_remote(self.github_bare, "main", {".stitch/state.json": "{}\n"})
        self.assertIn("[SKIP] .stitch/state.json", self.ok("pull", "--apply"))
        commit_local(self.local, {"app.py": "v2\n"})
        self.ok("push", "--execute")
        self.assertIn(".stitch/state.json", tree_map(self.github_bare, "main"))

    def test_gitleaks_scans_the_candidate_tree(self) -> None:
        commit_local(self.local, {"lnk": ("120000", "app.py"), "app.py": "v2\n"})
        self.write_config(enable_gitleaks=True)
        seen: dict[str, bytes] = {}

        def fake_gitleaks(directory: Path) -> None:
            seen.update({p.relative_to(directory).as_posix(): p.read_bytes() for p in directory.rglob("*") if p.is_file()})

        with mock.patch.object(sync_mirror, "run_required_gitleaks", side_effect=fake_gitleaks):
            rc, _, err = call_main(sync_mirror, ["push", "--repo-path", str(self.local)])
        self.assertEqual(rc, 0, err)
        self.assertEqual(seen["app.py"], b"v2\n")
        self.assertEqual(seen["lnk"], b"app.py")
        self.assertNotIn("backend/.env", seen)

    def test_enabled_but_missing_gitleaks_aborts(self) -> None:
        commit_local(self.local, {"app.py": "v2\n"})
        self.write_config(enable_gitleaks=True)
        before = self.mirror_tip()
        with mock.patch("sanitize.shutil.which", return_value=None):
            rc, _, err = call_main(sync_mirror, ["push", "--execute", "--repo-path", str(self.local)])
        self.assertEqual(rc, 1)
        self.assertIn("not installed", err)
        self.assertEqual(self.mirror_tip(), before)

    def test_mirror_identity(self) -> None:
        commit_local(self.local, {"app.py": "v2\n"})
        self.assertIn("[HINT]", self.ok("push"))
        self.write_config(mirror_git_name="Mirror Bot", mirror_git_email="bot@example.com")
        self.assertNotIn("[HINT]", self.ok("push", "--execute"))
        self.assertEqual(
            git_out(self.github_bare, "log", "-1", "--format=%an <%ae>|%cn <%ce>", "main"),
            "Mirror Bot <bot@example.com>|Mirror Bot <bot@example.com>",
        )


class TestInitMirror(DualRemoteCase):
    init_mirror = False

    def test_existing_branches_are_never_touched(self) -> None:
        names = {f"g2o-init-{os.getpid()}", "gh-main"}
        for name in names:
            git(self.local, "branch", name)
        rc, out, err = call_main(sync_mirror, ["init-mirror", "--execute", "--repo-path", str(self.local)])
        self.assertEqual(rc, 0, out + err)
        branches = set(git_out(self.local, "for-each-ref", "--format=%(refname:short)", "refs/heads").splitlines())
        self.assertEqual(branches, names | {"main"})
        self.assertEqual(git_out(self.github_bare, "rev-list", "--count", "main"), "1")

    def test_branch_created_concurrently_is_not_overwritten(self) -> None:
        real = sync_mirror._scan_candidate

        def scan_then_create(*args, **kwargs):
            real(*args, **kwargs)
            git(self.local, "push", "github", "HEAD:refs/heads/main")

        with mock.patch.object(sync_mirror, "_scan_candidate", side_effect=scan_then_create):
            rc, _, _ = call_main(sync_mirror, ["init-mirror", "--execute", "--repo-path", str(self.local)])
        self.assertEqual(rc, 1)
        self.assertEqual(self.mirror_tip(), git_out(self.local, "rev-parse", "HEAD"))

    def test_status_distinguishes_missing_branch_from_unreachable_remote(self) -> None:
        self.assertIn("[INIT REQUIRED]", self.ok("status"))
        git(self.local, "remote", "set-url", "github", str(self.root / "gone.git"))
        res = self.sync("status")
        self.assertEqual(res.returncode, 1)
        self.assertIn("[REMOTE UNREACHABLE]", res.stdout)
        self.assertNotIn("[INIT REQUIRED]", res.stdout)


class TestRemoteTargets(DualRemoteCase):
    """P1-13: the push destination is exactly the one that is verified afterwards."""

    def test_split_or_multiple_push_urls_are_refused(self) -> None:
        other = self.root / "other.git"
        init_bare(other)
        commit_local(self.local, {"app.py": "v2\n"})
        git(self.local, "remote", "set-url", "--push", "github", str(other))
        self.fail_with("must be the same repository", "push", "--execute")
        git(self.local, "remote", "set-url", "--push", "github", str(self.github_bare))
        git(self.local, "remote", "set-url", "--add", "--push", "github", str(other))
        self.fail_with("exactly one push URL", "push", "--execute")
        self.assertEqual(git_out(other, "for-each-ref"), "")

    def test_paths_with_spaces_and_partial_clone_filter(self) -> None:
        spaced = self.root / "mirror with space.git"
        self.github_bare.rename(spaced)
        git(self.local, "remote", "set-url", "github", str(spaced))
        git(self.local, "config", "remote.github.promisor", "true")
        git(self.local, "config", "remote.github.partialclonefilter", "blob:none")
        self.assertIn("mirror with space.git", self.ok("status"))


class TestMisc(DualRemoteCase):
    def test_internal_commit_titles_are_redacted(self) -> None:
        commit_local(self.local, {"app.py": "v2\n"}, f"fix PASSWORD={SECRET} on 10.1.2.3")
        for args in (("push",), ("push", "--execute")):
            out = self.ok(*args)
            self.assertNotIn(SECRET, out)
            self.assertNotIn("10.1.2.3", out)
            self.assertIn("title redacted", out)

    def test_unsupported_names_are_rejected(self) -> None:
        for raw in (b"a\\b.txt", b"bad\xff.txt"):
            with self.assertRaisesRegex(Gemini2OrcaError, "UNSUPPORTED PATH"):
                sync_mirror._decode_git_path(raw)

    def test_non_utf8_remote_name_is_never_swallowed(self) -> None:
        before = self.state()["last_github_commit"]
        with mock.patch.object(sync_mirror, "run_git", side_effect=self._with_raw_name):
            rc, _, err = call_main(sync_mirror, ["pull", "--apply", "--repo-path", str(self.local)])
        self.assertEqual(rc, 1)
        self.assertIn("UNSUPPORTED PATH", err)
        self.assertEqual(self.state()["last_github_commit"], before)

    def _with_raw_name(self, repo, args, **kwargs):
        """Windows and macOS cannot store such names, so the raw diff record is injected."""
        if args[0] == "diff-tree":
            oid = "1" * 40
            raw = f":000000 100644 {'0' * 40} {oid} A".encode() + b"\x00bad\xff.txt\x00"
            return subprocess.CompletedProcess(args, 0, raw, b"")
        if args[0] == "rev-parse" and "refs/gemini2orca/" in args[-1]:
            return RunResult(0, plumb_commit(self.local, "HEAD", {"z": "z\n"}) + "\n", "")
        return REAL_RUN_GIT(repo, args, **kwargs)

    def test_pull_branch_shortcut_passes_base_branch(self) -> None:
        git(self.github_bare, "update-ref", "refs/heads/release", self.mirror_tip())
        push_remote(self.github_bare, "release", {"rel.txt": "r\n"})
        push_remote(self.github_bare, "feat/rel", {"f.txt": "f\n"}, base="release")
        out = self.ok("pull", "--branch", "feat/rel", "--github-branch", "release")
        self.assertIn("Files to apply      : 1 ", out)
        # A misspelled explicit base must fail instead of silently falling back to the default branch.
        self.fail_with("does not exist", "pull", "--branch", "feat/rel", "--mirror-base-branch", "relaese")

    def test_bom_config_and_watch_paths(self) -> None:
        cfg = self.local / ".git" / "gemini2orca.local.json"
        cfg.write_bytes(b"\xef\xbb\xbf" + json.dumps({"watch_paths": {"auth": "^auth/"}}).encode())
        push_remote(self.github_bare, "feat/w", {"auth/a.py": "a\n"})
        self.assertIn("[WATCH: auth]", self.ok("preview", "--branch", "feat/w"))
        for bad in ({"watch_paths": {"x": "["}}, {"watch_paths": ["x"]}, {"enable_gitleaks": "false"}):
            self.write_config(**bad)
            self.fail_with("FAIL-CLOSED", "status")

    def test_discard_works_without_a_usable_remote(self) -> None:
        push_remote(self.github_bare, "feat/w", {"a.py": "a\n"})
        self.ok(*preview_apply(self, "feat/w"))
        git(self.local, "remote", "remove", "github")
        self.ok("discard")
        self.assertEqual(self.porcelain(), "")


class TestRepoLock(DualRemoteCase):
    init_mirror = False

    def setUp(self) -> None:
        super().setUp()
        self.git_dir = self.local / ".git"
        self.lock_file = self.git_dir / "gemini2orca.lock"

    def _write_lock(self, **fields) -> None:
        self.lock_file.write_text(json.dumps(fields), encoding="utf-8")

    def test_live_owner_is_respected_even_when_old(self) -> None:
        self._write_lock(pid=os.getppid(), token="t")
        os.utime(self.lock_file, (time.time() - 99999,) * 2)
        with self.assertRaisesRegex(Gemini2OrcaError, f"pid={os.getppid()}"), RepoLock(self.git_dir):
            pass
        self.assertTrue(self.lock_file.exists())

    def test_dead_owner_and_reused_pid_are_recovered_immediately(self) -> None:
        for pid in (_dead_pid(), os.getpid()):
            self._write_lock(pid=pid, token="left over")
            with RepoLock(self.git_dir):
                self.assertNotIn("left over", self.lock_file.read_text(encoding="utf-8"))
            self.assertFalse(self.lock_file.exists())

    def test_foreign_host_falls_back_to_age(self) -> None:
        self._write_lock(pid=1, host="another-machine", token="t")
        with self.assertRaises(Gemini2OrcaError), RepoLock(self.git_dir):
            pass
        os.utime(self.lock_file, (time.time() - 99999,) * 2)
        with RepoLock(self.git_dir):
            pass

    def test_release_checks_ownership_and_nesting_is_refused(self) -> None:
        with RepoLock(self.git_dir):
            with self.assertRaises(Gemini2OrcaError), RepoLock(self.git_dir):
                pass
            self._write_lock(pid=os.getppid(), token="someone else")
        self.assertTrue(self.lock_file.exists(), "must not delete a lock owned by another process")


REAL_RUN_GIT = sync_mirror.run_git


if __name__ == "__main__":
    unittest.main()
