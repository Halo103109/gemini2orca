"""End-to-end real Git repository tests for sync_mirror.py."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

# `fixtures` is imported first: it points HOME (and with it ~/.gitconfig and ~/.gemini/config) at a private
# temporary directory, so this module is hermetic on its own too (`python -B -m unittest tests.test_sync_mirror`
# or `python -I -B -m unittest discover -s tests -p test_sync_mirror.py`).
_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

from fixtures import SYNC_SCRIPT  # noqa: E402


def _git(cwd: Path, *args: str, check: bool = True, input_bytes: bytes | None = None) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        input=input_bytes,
        stdin=subprocess.DEVNULL if input_bytes is None else None,
        capture_output=True,
        shell=False,
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed in {cwd}: {proc.stderr.decode('utf-8', errors='replace')}"
        )
    return proc


def _run_sync(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-I", "-B", str(SYNC_SCRIPT), *args, "--repo-path", str(repo)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
    )


def _init_repo_with_user(path: Path, branch: str = "main") -> None:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", branch)
    _git(path, "config", "user.name", "Test User")
    _git(path, "config", "user.email", "test@example.com")


def _init_bare(path: Path, branch: str = "main") -> None:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "--bare", "-b", branch)


def _apply_args(bare: Path, branch: str) -> list[str]:
    """`preview --apply` bound to the full SHA of the reviewed branch tip."""
    sha = _git(bare, "rev-parse", f"refs/heads/{branch}").stdout.decode().strip()
    return ["preview", "--branch", branch, "--apply", "--expect-sha", sha]


class TestSyncMirrorDualRemote(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.origin_bare = self.root / "origin.git"
        self.github_bare = self.root / "github.git"
        self.local = self.root / "local_repo"
        self.remote_clone = self.root / "remote_orca_clone"

        _init_bare(self.origin_bare)
        _init_bare(self.github_bare)
        _init_repo_with_user(self.local, "main")

        _git(self.local, "remote", "add", "origin", str(self.origin_bare))
        _git(self.local, "remote", "add", "github", str(self.github_bare))

        # Populate initial local repo with normal code, executable script, blocked secrets, and gitignored tracked file
        (self.local / ".gitignore").write_text(".env\n*.ignored_local\nignored_tracked.txt\n", encoding="utf-8")
        (self.local / "app.py").write_text("print('hello v1')\n", encoding="utf-8")
        (self.local / "to_delete.txt").write_text("remove me later\n", encoding="utf-8")
        (self.local / "backend").mkdir()
        (self.local / "backend" / ".env").write_text("SECRET=never_push_this\n", encoding="utf-8")
        (self.local / "keys").mkdir()
        (self.local / "keys" / "cert.PEM").write_text("fake cert\n", encoding="utf-8")
        (self.local / "scripts").mkdir()
        (self.local / "scripts" / "run.sh").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
        (self.local / "scripts" / "run.sh").chmod(0o755)
        (self.local / "ignored_tracked.txt").write_text("tracked despite gitignore\n", encoding="utf-8")

        _git(self.local, "add", ".gitignore", "app.py", "to_delete.txt", "scripts/run.sh", "keys/cert.PEM")
        _git(self.local, "add", "-f", "backend/.env", "ignored_tracked.txt")
        _git(self.local, "update-index", "--chmod=+x", "scripts/run.sh")
        _git(self.local, "commit", "-m", "initial internal commit")
        _git(self.local, "push", "-u", "origin", "main")

        # Also create local gitignored .env on disk
        (self.local / ".env").write_text("LOCAL_ONLY=keep_me_safe\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _clone_mirror_for_orca(self) -> Path:
        if self.remote_clone.exists():
            return self.remote_clone
        subprocess.run(
            ["git", "clone", str(self.github_bare), str(self.remote_clone)],
            check=True,
            capture_output=True,
        )
        _git(self.remote_clone, "config", "user.name", "Remote Orca")
        _git(self.remote_clone, "config", "user.email", "orca@example.com")
        return self.remote_clone

    def test_init_mirror_filters_paths_preserves_exec_mode_and_hides_history(self) -> None:
        res = _run_sync(self.local, "init-mirror", "--execute")
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)

        # Inspect bare mirror tree
        ls_out = _git(self.github_bare, "ls-tree", "-r", "main").stdout.decode("utf-8")
        self.assertIn("app.py", ls_out)
        self.assertIn("ignored_tracked.txt", ls_out)
        self.assertIn("100755 blob", ls_out)
        self.assertIn("scripts/run.sh", ls_out)
        self.assertNotIn(".env", ls_out)
        self.assertNotIn("cert.PEM", ls_out)

        # Mirror has exactly 1 orphan commit (no internal history leaked)
        count = _git(self.github_bare, "rev-list", "--count", "main").stdout.decode().strip()
        self.assertEqual(count, "1")

    def test_push_detached_ignores_stray_gh_branch_and_blocks_secrets_and_bad_symlinks(self) -> None:
        self.assertEqual(_run_sync(self.local, "init-mirror", "--execute").returncode, 0)

        # Create a rogue local gh-main branch with a junk commit that must NEVER be pushed!
        _git(self.local, "branch", "gh-main", "github/main")
        _git(self.local, "checkout", "gh-main")
        (self.local / "stray_junk.txt").write_text("DO NOT LEAK THIS\n", encoding="utf-8")
        _git(self.local, "add", "stray_junk.txt")
        _git(self.local, "commit", "-m", "stray unpushed commit on gh-main")
        _git(self.local, "checkout", "main")

        # 1. Legitimate local commit -> push must exclude stray_junk.txt
        (self.local / "app.py").write_text("print('hello v2')\n", encoding="utf-8")
        _git(self.local, "add", "app.py")
        _git(self.local, "commit", "-m", "update app v2")

        res = _run_sync(self.local, "push", "--execute")
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        ls_out = _git(self.github_bare, "ls-tree", "-r", "main").stdout.decode("utf-8")
        self.assertNotIn("stray_junk.txt", ls_out)
        mirror_app = _git(self.github_bare, "show", "main:app.py").stdout.decode("utf-8")
        self.assertIn("hello v2", mirror_app)

        # 2. Commit with real hardcoded secret in added line -> push dry-run MUST abort without echoing secret
        secret_val = "ProdLiveSecret998877"
        (self.local / "app.py").write_text(f'print("v3")\nAPI_KEY = "{secret_val}"\n', encoding="utf-8")
        _git(self.local, "add", "app.py")
        _git(self.local, "commit", "-m", "oops secret")
        bad_res = _run_sync(self.local, "push")
        self.assertNotEqual(bad_res.returncode, 0)
        self.assertNotIn(secret_val, bad_res.stderr + bad_res.stdout)
        self.assertIn("SANITIZATION ABORT", bad_res.stderr)

        # Reset secret commit, test unsafe escaping symlink
        _git(self.local, "reset", "--hard", "HEAD~1")
        oid = _git(self.local, "hash-object", "-w", "--stdin", input_bytes=b"../../etc/passwd").stdout.decode().strip()
        _git(self.local, "update-index", "--add", "--cacheinfo", f"120000,{oid},bad_link")
        _git(self.local, "commit", "-m", "add escaping symlink")
        _git(self.local, "checkout", "--", "bad_link")
        sym_res = _run_sync(self.local, "push", "--execute")
        self.assertNotEqual(sym_res.returncode, 0)
        self.assertIn("SYMLINK ABORT", sym_res.stderr)

    def test_preview_and_discard_main_workspace_and_conflict_rollback(self) -> None:
        self.assertEqual(_run_sync(self.local, "init-mirror", "--execute").returncode, 0)
        orca = self._clone_mirror_for_orca()

        # Remote Orca creates feature branch with M + A (nested) + D + skipped .env
        _git(orca, "checkout", "-b", "feat/fix-1")
        (orca / "app.py").write_text("print('fixed by orca')\n", encoding="utf-8")
        (orca / "nested" / "sub").mkdir(parents=True)
        (orca / "nested" / "sub" / "new_mod.py").write_text("X = 1\n", encoding="utf-8")
        (orca / "to_delete.txt").unlink()
        (orca / ".env").write_text("REMOTE_ENV=should_be_skipped\n", encoding="utf-8")
        _git(orca, "add", "-A")
        _git(orca, "add", "-f", ".env")
        _git(orca, "commit", "-m", "orca feature changes")
        _git(orca, "push", "origin", "feat/fix-1")
        feat_sha = _git(orca, "rev-parse", "HEAD").stdout.decode().strip()

        # Create a pre-existing untracked file locally
        (self.local / "my_notes.txt").write_text("do not delete my notes\n", encoding="utf-8")
        # Commit my_notes? Wait: preview requires clean working tree! So test with gitignored file + clean tree.
        (self.local / "my_notes.txt").unlink()
        (self.local / "keep.ignored_local").write_text("keep ignored local\n", encoding="utf-8")

        # Apply transactional preview
        prev = _run_sync(self.local, *_apply_args(self.github_bare, "feat/fix-1"))
        self.assertEqual(prev.returncode, 0, prev.stderr + prev.stdout)
        self.assertIn(f"VERIFIED_SHA={feat_sha}", prev.stdout)
        self.assertIn("fixed by orca", (self.local / "app.py").read_text(encoding="utf-8"))
        self.assertTrue((self.local / "nested" / "sub" / "new_mod.py").is_file())
        self.assertFalse((self.local / "to_delete.txt").exists())
        # Local .env MUST NOT be overwritten!
        self.assertEqual((self.local / ".env").read_text(encoding="utf-8"), "LOCAL_ONLY=keep_me_safe\n")

        # Push must refuse while preview is active
        blocked_push = _run_sync(self.local, "push")
        self.assertNotEqual(blocked_push.returncode, 0)
        self.assertIn("Active preview transaction", blocked_push.stderr)

        # Discard MUST restore index + M/A/D + prune empty nested dir while keeping .env & ignored files!
        disc = _run_sync(self.local, "discard")
        self.assertEqual(disc.returncode, 0, disc.stderr + disc.stdout)
        self.assertEqual(_git(self.local, "status", "--porcelain").stdout.decode(), "")
        self.assertIn("hello v1", (self.local / "app.py").read_text(encoding="utf-8"))
        self.assertTrue((self.local / "to_delete.txt").is_file())
        self.assertFalse((self.local / "nested").exists())
        self.assertEqual((self.local / ".env").read_text(encoding="utf-8"), "LOCAL_ONLY=keep_me_safe\n")
        self.assertEqual((self.local / "keep.ignored_local").read_text(encoding="utf-8"), "keep ignored local\n")

        # Test isolated-worktree mode as well
        iso = _run_sync(self.local, *_apply_args(self.github_bare, "feat/fix-1"), "--isolated-worktree")
        self.assertEqual(iso.returncode, 0, iso.stderr + iso.stdout)
        tx = json.loads((self.local / ".git" / "gemini2orca-preview.json").read_text(encoding="utf-8"))
        wt_path = Path(tx["worktree_path"])
        self.assertTrue((wt_path / "nested" / "sub" / "new_mod.py").is_file())
        self.assertIn("hello v1", (self.local / "app.py").read_text(encoding="utf-8"))  # main workspace untouched!
        self.assertEqual(_run_sync(self.local, "discard").returncode, 0)
        self.assertFalse(wt_path.exists())

        # Test conflict rollback: modify app.py locally, then preview conflicting branch -> MUST fail & rollback cleanly!
        (self.local / "app.py").write_text("print('local conflicting change')\n", encoding="utf-8")
        _git(self.local, "add", "app.py")
        _git(self.local, "commit", "-m", "local conflict")

        conf = _run_sync(self.local, *_apply_args(self.github_bare, "feat/fix-1"))
        self.assertNotEqual(conf.returncode, 0)
        self.assertEqual(_git(self.local, "status", "--porcelain").stdout.decode(), "")
        self.assertFalse((self.local / ".git" / "gemini2orca-preview.json").exists())
        self.assertEqual((self.local / ".env").read_text(encoding="utf-8"), "LOCAL_ONLY=keep_me_safe\n")

    def test_pull_and_mark_synced_never_swallows_concurrent_remote_commits(self) -> None:
        self.assertEqual(_run_sync(self.local, "init-mirror", "--execute").returncode, 0)
        orca = self._clone_mirror_for_orca()

        # Remote commits C1
        (orca / "app.py").write_text("print('remote C1')\n", encoding="utf-8")
        _git(orca, "add", "app.py")
        _git(orca, "commit", "-m", "remote C1")
        _git(orca, "push", "origin", "main")
        c1 = _git(orca, "rev-parse", "HEAD").stdout.decode().strip()

        # Local runs pull --apply (gets C1, sets pending_github_commit = C1)
        p1 = _run_sync(self.local, "pull", "--apply")
        self.assertEqual(p1.returncode, 0, p1.stderr + p1.stdout)
        state_mid = json.loads((self.local / ".git" / "github-sync-state.json").read_text(encoding="utf-8"))
        self.assertEqual(state_mid["pending_github_commit"], c1)

        # CONCURRENT: another remote agent pushes C2 BEFORE local finishes committing & mark-synced!
        (orca / "other.py").write_text("Y = 2\n", encoding="utf-8")
        _git(orca, "add", "other.py")
        _git(orca, "commit", "-m", "remote concurrent C2")
        _git(orca, "push", "origin", "main")
        c2 = _git(orca, "rev-parse", "HEAD").stdout.decode().strip()
        self.assertNotEqual(c1, c2)

        # Local commits C1 and calls mark-synced -> anchor MUST lock at C1 (NOT C2)!
        _git(self.local, "add", "-A")
        _git(self.local, "commit", "-m", "apply C1 locally")
        ms = _run_sync(self.local, "mark-synced")
        self.assertEqual(ms.returncode, 0, ms.stderr + ms.stdout)
        state_after = json.loads((self.local / ".git" / "github-sync-state.json").read_text(encoding="utf-8"))
        self.assertEqual(state_after["last_github_commit"], c1)
        self.assertEqual(state_after["pending_github_commit"], "")

        # Next pull MUST still pick up C2!
        p2 = _run_sync(self.local, "pull", "--apply")
        self.assertEqual(p2.returncode, 0, p2.stderr + p2.stdout)
        self.assertTrue((self.local / "other.py").is_file())

    def test_preview_noop_and_untracked_collision_abort(self) -> None:
        self.assertEqual(_run_sync(self.local, "init-mirror", "--execute").returncode, 0)
        orca = self._clone_mirror_for_orca()

        # Branch changing ONLY a protected path (.env) -> clean no-op preview
        _git(orca, "checkout", "-b", "feat/env-only")
        (orca / ".env").write_text("ONLY_BLOCKED=1\n", encoding="utf-8")
        _git(orca, "add", "-f", ".env")
        _git(orca, "commit", "-m", "env only")
        _git(orca, "push", "origin", "feat/env-only")

        noop = _run_sync(self.local, *_apply_args(self.github_bare, "feat/env-only"))
        self.assertEqual(noop.returncode, 0, noop.stderr + noop.stdout)
        self.assertEqual((self.local / ".env").read_text(encoding="utf-8"), "LOCAL_ONLY=keep_me_safe\n")
        self.assertEqual(_run_sync(self.local, "discard").returncode, 0)

        # Branch adding a file colliding with a local gitignored file -> COLLISION ABORT
        _git(orca, "checkout", "main")
        _git(orca, "checkout", "-b", "feat/collision")
        (orca / "collide.ignored_local").write_text("from remote\n", encoding="utf-8")
        _git(orca, "add", "-f", "collide.ignored_local")
        _git(orca, "commit", "-m", "add colliding file")
        _git(orca, "push", "origin", "feat/collision")

        (self.local / "collide.ignored_local").write_text("local precious data\n", encoding="utf-8")
        col = _run_sync(self.local, *_apply_args(self.github_bare, "feat/collision"))
        self.assertNotEqual(col.returncode, 0)
        self.assertIn("COLLISION ABORT", col.stderr)
        self.assertEqual((self.local / "collide.ignored_local").read_text(encoding="utf-8"), "local precious data\n")


class TestSyncMirrorSingleGithubAndWorktree(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.bare = self.root / "repo.git"
        self.local = self.root / "local"
        self.orca = self.root / "orca"
        _init_bare(self.bare)
        _init_repo_with_user(self.local, "main")
        # Use explicit mirror_remote="origin" config to simulate single-remote GitHub repo
        _git(self.local, "remote", "add", "origin", str(self.bare))
        (self.local / ".git" / "gemini2orca.local.json").write_text(
            json.dumps({"mirror_remote": "origin"}),
            encoding="utf-8",
        )
        (self.local / "main.py").write_text("v = 1\n", encoding="utf-8")
        _git(self.local, "add", "main.py")
        _git(self.local, "commit", "-m", "init")
        _git(self.local, "push", "-u", "origin", "main")

        subprocess.run(["git", "clone", str(self.bare), str(self.orca)], check=True, capture_output=True)
        _git(self.orca, "config", "user.name", "Orca")
        _git(self.orca, "config", "user.email", "orca@example.com")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_single_remote_preview_discard_and_linked_worktree(self) -> None:
        _git(self.orca, "checkout", "-b", "feat/single")
        (self.orca / "main.py").write_text("v = 2\n", encoding="utf-8")
        _git(self.orca, "add", "main.py")
        _git(self.orca, "commit", "-m", "single repo change")
        _git(self.orca, "push", "origin", "feat/single")

        # Preview works in single-remote GitHub mode!
        prev = _run_sync(self.local, *_apply_args(self.bare, "feat/single"))
        self.assertEqual(prev.returncode, 0, prev.stderr + prev.stdout)
        self.assertIn("v = 2", (self.local / "main.py").read_text(encoding="utf-8"))
        self.assertEqual(_run_sync(self.local, "discard").returncode, 0)
        self.assertIn("v = 1", (self.local / "main.py").read_text(encoding="utf-8"))

        # Linked worktree resolves git_dir != git_common_dir cleanly!
        wt = self.root / "linked_wt"
        _git(self.local, "worktree", "add", "-b", "wt-branch", str(wt), "main")
        prev_wt = _run_sync(wt, *_apply_args(self.bare, "feat/single"))
        self.assertEqual(prev_wt.returncode, 0, prev_wt.stderr + prev_wt.stdout)
        self.assertIn("v = 2", (wt / "main.py").read_text(encoding="utf-8"))
        self.assertEqual(_run_sync(wt, "discard").returncode, 0)
        self.assertIn("v = 1", (wt / "main.py").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
