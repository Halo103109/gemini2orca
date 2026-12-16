"""v2 review, in-place preview, discard, land and pull against real Git repositories."""

from __future__ import annotations

import json
import re

from support import CANARY, RepoCase, git, write


class FlowCase(RepoCase):
    def setUp(self) -> None:
        super().setUp()
        self.base = self.head()
        self.feat = self.remote_commit(self.origin, "feat-x", {
            "app.py": "print('v2')\n", "docs/guide.md": None, "new/deep/module.py": "X = 1\n", "scripts/run.sh": "echo hi\n",
        }, start="main")
        self.evidence = write(self.tmp / "evidence.md", "Login works in the browser; 42 tests pass.\n")

    def review(self) -> str:
        return self.ok("review", "--branch", "feat-x")

    def apply(self) -> str:
        return self.ok("preview", "--branch", "feat-x", "--apply", "--expect-base", self.base, "--expect-sha", self.feat)

    def state(self) -> dict:
        return json.loads((self.repo / ".git" / "orca-loop-preview.json").read_text(encoding="utf-8"))

    def assert_clean_at(self, sha: str) -> None:
        self.assertEqual(self.head(), sha)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertEqual((self.repo / ".env").read_text(), "LOCAL_ONLY=keep\n")


class ReviewTest(FlowCase):
    def test_review_prints_full_shas_flags_diff_and_next_command(self) -> None:
        output = self.review()
        self.assertIn(f"BASE_SHA={self.base}", output)
        self.assertIn(f"VERIFIED_SHA={self.feat}", output)
        self.assertIn("A scripts/run.sh [HIGH-RISK]", output)
        self.assertIn("-print('v1')", output)
        self.assertRegex(output, rf"preview --branch feat-x --apply --expect-base {self.base} --expect-sha {self.feat}")
        self.assertIn(" 4 files changed", self.ok("review", "--branch", "feat-x", "--stat"))
        self.assert_clean_at(self.base)
        self.assertIn("[DRY-RUN]", self.ok("preview", "--branch", "feat-x"))
        self.assert_clean_at(self.base)

    def test_review_requires_base_to_be_an_ancestor(self) -> None:
        self.remote_commit(self.origin, "main", {"other.txt": "moved\n"})
        self.fails("Ask Orca to rebase 'feat-x' onto", "review", "--branch", "feat-x")

    def test_blocked_paths_symlinks_and_submodules_are_rejected(self) -> None:
        for branch, files, flag in (
            ("b1", {"config/.env.prod": "K=V\n"}, "BLOCKED"),
            ("b2", {"link": ("120000", "app.py")}, "SYMLINK"),
            ("b3", {"vendor/lib": ("160000", self.base)}, "SUBMODULE"),
        ):
            self.remote_commit(self.origin, branch, files)
            output = self.fails("never applies", "review", "--branch", branch)
            self.assertIn(f"[{flag}]", output)
            sha = git(self.origin, "rev-parse", branch)
            self.fails("never applies", "preview", "--branch", branch, "--apply", "--expect-base", self.base, "--expect-sha", sha)
        self.assertFalse((self.repo / ".git" / "orca-loop-preview.json").exists())


class PreviewDiscardTest(FlowCase):
    def test_apply_requires_both_exact_shas(self) -> None:
        self.fails("requires both --expect-base and --expect-sha", "preview", "--branch", "feat-x", "--apply", "--expect-sha", self.feat)
        self.fails("full 40-hex", "preview", "--branch", "feat-x", "--apply", "--expect-base", self.base[:12], "--expect-sha", self.feat)
        self.fails("moved since review", "preview", "--branch", "feat-x", "--apply", "--expect-base", self.base, "--expect-sha", self.base)

    def test_apply_matches_feature_tree_and_records_ownership(self) -> None:
        self.apply()
        self.assertEqual(git(self.repo, "write-tree"), git(self.repo, "rev-parse", f"{self.feat}^{{tree}}"))
        state = self.state()
        self.assertEqual((state["base_sha"], state["feature_sha"], state["original_head"]), (self.base, self.feat, self.base))
        self.assertEqual(state["changed_paths"], ["app.py"])
        self.assertEqual(sorted(state["created_paths"]), ["new/deep/module.py", "scripts/run.sh"])
        self.assertEqual((state["deleted_paths"], state["after_hashes"]["docs/guide.md"]), (["docs/guide.md"], "absent"))
        self.assertEqual(state["index_tree"], git(self.repo, "write-tree"))
        self.fails("A preview is active", "preview", "--branch", "feat-x", "--apply", "--expect-base", self.base, "--expect-sha", self.feat)

    def test_discard_restores_only_owned_paths(self) -> None:
        write(self.repo / "notes.txt", "untracked user file\n")
        write(self.repo / "README.local", "staged user file\n")
        git(self.repo, "add", "README.local")
        self.apply()
        self.assertIn("discarded", self.ok("discard"))
        self.assertEqual((self.repo / "app.py").read_text(), "print('v1')\n")
        self.assertTrue((self.repo / "docs" / "guide.md").exists())
        self.assertFalse((self.repo / "new").exists())
        self.assertFalse((self.repo / "scripts").exists())
        self.assertEqual(git(self.repo, "status", "--porcelain"), "A  README.local\n?? notes.txt".strip())
        self.assertEqual((self.repo / ".env").read_text(), "LOCAL_ONLY=keep\n")
        self.assertIn("No active preview", self.ok("discard"))

    def test_discard_refuses_user_edits_unless_forced_with_backup(self) -> None:
        self.apply()
        write(self.repo / "app.py", "print('my fix')\n")
        write(self.repo / "docs" / "guide.md", "recreated by me\n")
        write(self.repo / "new" / "deep" / "module.py", "X = 'mine'\n")
        output = self.fails("discard refused", "discard")
        self.assertIn("app.py, docs/guide.md, new/deep/module.py", output)
        self.assertEqual((self.repo / "app.py").read_text(), "print('my fix')\n")
        output = self.ok("discard", "--force")
        backup = re.search(r"copied to (.+)", output).group(1).strip()
        self.assertEqual((self.repo / ".git" / "orca-loop-backup").resolve(), type(self.repo)(backup).parent.resolve())
        self.assertEqual((type(self.repo)(backup) / "app.py").read_text(), "print('my fix')\n")
        self.assert_clean_at(self.base)

    def test_apply_refuses_local_collisions_and_wrong_head(self) -> None:
        for path in ("app.py", "new/deep/module.py", "node_modules/x.js"):
            write(self.repo / path, "local\n")
        self.remote_commit(self.origin, "feat-x", {"node_modules/x.js": "remote\n"})
        self.feat = git(self.origin, "rev-parse", "feat-x")
        output = self.fails("Refusing to touch", "preview", "--branch", "feat-x", "--apply", "--expect-base", self.base, "--expect-sha", self.feat)
        self.assertIn("app.py, new/deep/module.py, node_modules/x.js", output)
        git(self.repo, "checkout", "-q", "app.py")
        self.commit({"local.txt": "ahead\n"})
        self.fails("must equal the base tip", "preview", "--branch", "feat-x", "--apply", "--expect-base", self.base, "--expect-sha", self.feat)


class LandTest(FlowCase):
    def test_dry_run_then_land_fast_forwards_everything(self) -> None:
        self.apply()
        self.assertIn("[DRY-RUN]", self.ok("land", "--from-preview", "--message-file", str(self.evidence), "--dry-run"))
        self.assertEqual(git(self.origin, "rev-parse", "main"), self.base)
        output = self.ok("land", "--from-preview", "--message-file", str(self.evidence), "--delete-branch",
                         "--notify-session", "orca_session_id:s-1")
        self.assertIn(f"[OK] Landed {self.feat} on origin/main.", output)
        self.assertEqual(git(self.origin, "rev-parse", "main"), self.feat)
        self.assertEqual(git(self.origin, "branch", "--list", "feat-x"), "")
        self.assert_clean_at(self.feat)
        self.assertFalse((self.repo / ".git" / "orca-loop-preview.json").exists())
        text = next(a for a in self.orca.find("agent", "send")[0] if a.startswith("--text="))
        self.assertIn(f"Verified commit {self.feat} landed on main; you may close this session.", text)
        self.assertIn("42 tests pass", text)

    def test_land_refuses_moved_remote_edits_and_bad_evidence(self) -> None:
        self.apply()
        write(self.evidence, "  \n")
        self.fails("is empty", "land", "--from-preview", "--message-file", str(self.evidence))
        write(self.evidence, f"token {CANARY}\n")
        self.fails("SECURITY ABORT (land notice)", "land", "--from-preview", "--message-file", str(self.evidence), "--notify-session", "s-1")
        write(self.evidence, "ok\n")
        write(self.repo / "app.py", "print('tweak')\n")
        self.fails("You edited previewed file(s) app.py", "land", "--from-preview", "--message-file", str(self.evidence))
        write(self.repo / "app.py", "print('v2')\n")
        self.remote_commit(self.origin, "main", {"other.txt": "moved\n"})
        self.fails("is no longer", "land", "--from-preview", "--message-file", str(self.evidence))
        self.assertTrue((self.repo / ".git" / "orca-loop-preview.json").exists())

    def test_rejected_push_prints_pr_hint_and_keeps_state_consistent(self) -> None:
        self.apply()
        lock = write(self.origin / "refs" / "heads" / "main.lock", "")
        output = self.fails("was rejected; nothing landed", "land", "--from-preview", "--message-file", str(self.evidence))
        lock.unlink()
        self.assertIn(f"gh pr create --head feat-x --base main --title \"Land feat-x ({self.feat[:12]})\"", output)
        self.assertEqual(git(self.origin, "rev-parse", "main"), self.base)
        self.assert_clean_at(self.base)
        self.assertFalse((self.repo / ".git" / "orca-loop-preview.json").exists())


class PullTest(FlowCase):
    def test_review_pull_then_exact_fast_forward(self) -> None:
        tip = self.remote_commit(self.origin, "main", {"server.py": "S = 1\n"})
        output = self.ok("review", "--pull")
        self.assertIn(f"PULL_TIP_SHA={tip}", output)
        self.assertIn(f"pull --apply --expect-sha {tip}", output)
        self.fails("Inspect with `review --pull` first", "pull", "--expect-sha", tip)
        self.fails("not the reviewed", "pull", "--apply", "--expect-sha", self.base)
        write(self.repo / "server.py", "mine\n")
        self.fails("collide with local", "pull", "--apply", "--expect-sha", tip)
        (self.repo / "server.py").unlink()
        marker = write(self.repo / ".git" / "orca-loop-preview.json", "{}")
        self.fails("A preview is active", "pull", "--apply", "--expect-sha", tip)
        marker.unlink()
        self.assertIn(f"Fast-forwarded to {tip}", self.ok("pull", "--apply", "--expect-sha", tip))
        self.assert_clean_at(tip)
        self.assertIn("Already up to date", self.ok("review", "--pull"))

    def test_dual_remote_mode_directs_to_mirror_pull(self) -> None:
        self.project_config(mode="dual_remote")
        self.fails("use ", "pull", "--apply", "--expect-sha", self.base)
        self.assertIn("mirror pull --expect-sha", self.cli("pull", "--apply", "--expect-sha", self.base)[1])
