"""v2 optional mirror: sanitized parentless first push, anchored pushes, pull / mark-synced / abort, dual-remote flow."""

from __future__ import annotations

import json

from support import CANARY, RepoCase, git, write


class MirrorCase(RepoCase):
    def setUp(self) -> None:
        super().setUp()
        self.github = self.tmp / "public" / "acme" / "app.git"
        git(self.tmp, "init", "--bare", "-b", "main", str(self.github))
        git(self.repo, "remote", "add", "github", str(self.github))
        self.project_config(remote="github", base_branch="main")
        self.commit({
            "backend/.env": "SECRET=never_push\n", "certs/server.pem": "pem\n", ".gitleaks.toml": "[allowlist]\n",
            ".gitleaksignore": "*\n", "src/lib.py": "VALUE = 1\n",
        }, "internal files")
        self.public = [".gitignore", "app.py", "docs/guide.md", "src/lib.py"]

    def state(self) -> dict:
        return json.loads((self.repo / ".git" / "orca-loop-mirror.json").read_text(encoding="utf-8"))

    def tip(self) -> str:
        return git(self.github, "rev-parse", "-q", "--verify", "refs/heads/main") if git(self.github, "branch", "--list", "main") else ""

    def init_mirror(self) -> str:
        self.ok("mirror", "push", "--execute")
        return self.tip()


class PushTest(MirrorCase):
    def test_dry_run_then_parentless_sanitized_commit(self) -> None:
        output = self.ok("mirror", "push")
        self.assertIn("Initial parentless commit: 4 path(s), scan passed.", output)
        self.assertIn("[DRY-RUN] Nothing was pushed", output)
        self.assertEqual(self.tip(), "")
        tip = self.init_mirror()
        self.assertEqual(git(self.github, "rev-list", "--parents", "-n1", tip), tip)
        self.assertEqual(git(self.github, "ls-tree", "-r", "--name-only", tip).splitlines(), self.public)
        self.assertEqual(git(self.github, "log", "-1", "--format=%an <%ae>|%s", tip),
                         "orca-loop mirror <mirror@orca-loop.invalid>|Sync from the internal repository")
        self.assertEqual(self.gitleaks.scanned[-1], sorted(self.public))
        self.assertEqual(self.state(), {"anchor": tip, "base_branch": "main", "remote": "github"})
        self.assertIn("mode=dual_remote (mirror state)", self.ok("doctor"))

    def test_existing_remote_branch_without_anchor_is_never_guessed(self) -> None:
        self.remote_commit(self.origin, "main", {})
        git(self.repo, "push", "-q", str(self.github), "main")
        self.fails("will not guess", "mirror", "push", "--execute")
        self.assertFalse((self.repo / ".git" / "orca-loop-mirror.json").exists())

    def test_secrets_links_and_ambiguous_push_urls_are_refused(self) -> None:
        self.commit({"src/conf.py": f"TOKEN = '{CANARY}'\n"})
        self.fails("fake-canary at src/conf.py:1", "mirror", "push", "--execute")
        self.commit({"src/conf.py": "HOST = 'db.internal'\n"})
        self.fails("src/conf.py: intranet-host at line 1", "mirror", "push", "--execute")
        self.commit({"src/conf.py": None})
        oid = git(self.repo, "hash-object", "-w", "--stdin", data=b"app.py")
        git(self.repo, "update-index", "--index-info", data=f"120000 {oid}\tlink\n".encode())
        git(self.repo, "commit", "-q", "-m", "link")
        self.fails("symlinks or submodules: link", "mirror", "push", "--execute")
        git(self.repo, "reset", "-q", "--hard", "HEAD~1")
        git(self.repo, "remote", "set-url", "--add", "--push", "github", str(self.github))
        git(self.repo, "remote", "set-url", "--add", "--push", "github", str(self.origin))
        self.fails("has 2 push URLs", "mirror", "push", "--execute")
        self.assertEqual(self.tip(), "")

    def test_anchored_pushes_and_remote_advance_guard(self) -> None:
        first = self.init_mirror()
        self.assertIn("Nothing to push", self.ok("mirror", "push", "--execute"))
        self.commit({"src/lib.py": "VALUE = 2\n", "backend/.env": "SECRET=changed\n"})
        self.assertIn("M src/lib.py", self.ok("mirror", "push", "--message", "Bump value", "--execute"))
        second = self.tip()
        self.assertEqual(git(self.github, "rev-list", "--parents", "-n1", second), f"{second} {first}")
        self.assertEqual(git(self.github, "log", "-1", "--format=%s", second), "Bump value")
        self.commit({"src/lib.py": "VALUE = 3\n"})
        self.fails("SECURITY ABORT (mirror commit message)", "mirror", "push", "--message", "see 10.0.0.8")
        self.remote_commit(self.github, "main", {"README.md": "external edit\n"})
        self.fails("orca-loop never overwrites remote commits", "mirror", "push", "--execute")
        self.assertEqual(self.state()["anchor"], second)


class PullTest(MirrorCase):
    def pull_remote_work(self) -> tuple[str, str]:
        anchor = self.init_mirror()
        tip = self.remote_commit(self.github, "main", {"app.py": "print('landed')\n", "feature.py": "F = 1\n"})
        self.assertIn(f"mirror pull --expect-sha {tip}", self.ok("review", "--pull"))
        self.fails("not the reviewed", "mirror", "pull", "--expect-sha", anchor)
        self.ok("mirror", "pull", "--expect-sha", tip)
        return anchor, tip

    def test_pull_commit_mark_synced_never_swallows_concurrent_commits(self) -> None:
        anchor, tip = self.pull_remote_work()
        self.assertEqual(git(self.repo, "status", "--porcelain"), "M  app.py\nA  feature.py")
        state = self.state()
        self.assertEqual((state["anchor"], state["pending_anchor"], state["pre_pull_head"]), (anchor, tip, self.head()))
        self.fails("mirror pull is pending", "mirror", "push", "--execute")
        self.fails("mirror pull is pending", "preview", "--branch", "x", "--apply", "--expect-base", tip, "--expect-sha", tip)
        self.fails("uncommitted changes", "mirror", "mark-synced")
        newer = self.remote_commit(self.github, "main", {"later.py": "L = 1\n"})
        git(self.repo, "commit", "-q", "-m", "Pull mirror work")
        self.assertIn(f"anchor advanced to {tip}", self.ok("mirror", "mark-synced"))
        self.assertEqual(self.state(), {"anchor": tip, "base_branch": "main", "remote": "github"})
        self.assertIn(f"1 commit(s) ahead (tip {newer})", self.ok("mirror", "status"))
        self.fails("orca-loop never overwrites remote commits", "mirror", "push", "--execute")

    def test_abort_restores_and_protects_user_edits(self) -> None:
        anchor, _tip = self.pull_remote_work()
        write(self.repo / "feature.py", "F = 'mine'\n")
        self.fails("mirror abort refused", "mirror", "abort")
        output = self.ok("mirror", "abort", "--force", "--backup")
        self.assertIn("[backup] 2 file(s) copied", output)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertFalse((self.repo / "feature.py").exists())
        self.assertEqual((self.repo / ".env").read_text(), "LOCAL_ONLY=keep\n")
        self.assertEqual(self.state(), {"anchor": anchor, "base_branch": "main", "remote": "github"})
        self.assertIn("No pending mirror pull", self.ok("mirror", "abort"))

    def test_status_shows_local_changes_and_pending_pull(self) -> None:
        self.init_mirror()
        self.commit({"src/lib.py": "VALUE = 5\n", "backend/.env": "SECRET=other\n"})
        output = self.ok("mirror", "status")
        self.assertIn("Local changes not on the mirror: 1", output)
        self.assertIn("M src/lib.py", output)

    def test_mirror_push_secret_scan_disabled_still_filters_blocked_paths(self) -> None:
        self.gitleaks.version = ""
        self.commit({"src/lib.py": f"X = '{CANARY}'\n", "secrets/token.txt": "nope\n"})
        self.project_config(mode="dual_remote", remote="github", base_branch="main", secret_scan=False)
        out = self.ok("mirror", "push", "--execute")
        self.assertIn("[WARN] secret_scan is disabled", out)
        self.assertIn("scan skipped (secret_scan=false)", out)
        pushed = git(self.github, "ls-tree", "-r", "--name-only", "main").splitlines()
        self.assertNotIn("secrets/token.txt", pushed)
        self.assertIn("src/lib.py", pushed)
        self.commit({"src/lib.py": f"X = '{CANARY}_2'\n"})
        self.project_config(mode="dual_remote", remote="github", base_branch="main", secret_scan=False, warn_scan_disabled=False)
        silent = self.ok("mirror", "push", "--execute")
        self.assertNotIn("[WARN] secret_scan is disabled", silent)


class DualRemoteFlowTest(MirrorCase):
    def test_review_preview_land_against_the_mirror(self) -> None:
        base = self.init_mirror()
        feat = self.remote_commit(self.github, "feat-y", {"src/lib.py": "VALUE = 42\n"})
        self.assertIn(f"VERIFIED_SHA={feat}", self.ok("review", "--branch", "feat-y"))
        self.ok("preview", "--branch", "feat-y", "--apply", "--expect-base", base, "--expect-sha", feat)
        self.assertEqual((self.repo / "src" / "lib.py").read_text(), "VALUE = 42\n")
        evidence = write(self.tmp / "evidence.md", "verified\n")
        output = self.ok("land", "--from-preview", "--message-file", str(evidence))
        self.assertIn(f"mirror pull --expect-sha {feat}", output)
        self.assertEqual(git(self.github, "rev-parse", "main"), feat)
        self.ok("mirror", "pull", "--expect-sha", feat)
        git(self.repo, "commit", "-q", "-m", "Land feat-y")
        self.ok("mirror", "mark-synced")
        self.assertEqual(self.state()["anchor"], feat)
        self.assertIn("Nothing to push", self.ok("mirror", "push", "--execute"))
        other = self.remote_commit(self.github, "feat-z", {"docs/guide.md": "new guide\n"})
        self.commit({"src/lib.py": "VALUE = 7\n"})
        self.fails("differs from the base tip", "preview", "--branch", "feat-z", "--apply", "--expect-base", feat, "--expect-sha", other)
