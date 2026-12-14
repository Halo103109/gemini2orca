"""v1.1.0 Wave 1B regression tests for sync_mirror.py.

Rollback ownership and partial staging (V11-01), symlink chains and `.git` variants (V11-02), gitleaks
config isolation (V11-03), SHA/base binding (V11-05), single-repository pull (V11-07), portable names
(V11-09), anchor lookups and the pull state machine (V11-11..13), redacted errors (V11-14) and Tier 3.

Names that Windows cannot store (`NUL.txt`, `a:b`, ...) only ever exist as Git objects here, never on disk.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fixtures import (
    SECRET,
    SECRET_LINE,
    DualRemoteCase,
    call_main,
    commit_local,
    git,
    git_out,
    init_bare,
    init_repo,
    plumb_commit,
    push_remote,
    run_sync,
)

import sync_mirror
from common import ConfigError, GitError, SecurityError


def tip_of(bare: Path, branch: str) -> str:
    return git_out(bare, "rev-parse", f"refs/heads/{branch}")


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def index_blob(repo: Path, path: str) -> str:
    return git(repo, "show", f":{path}").stdout.decode("utf-8")


class V110Case(DualRemoteCase):
    def setUp(self) -> None:
        super().setUp()
        self.preview_file = self.local / ".git" / "gemini2orca-preview.json"
        self.pull_file = self.local / ".git" / "gemini2orca-pull.json"
        self.backup_root = self.local / ".git" / "gemini2orca-backup"

    def apply(self, branch: str, *extra: str) -> str:
        return self.ok("preview", "--branch", branch, "--apply", "--expect-sha", tip_of(self.github_bare, branch), *extra)

    def backups(self) -> list[Path]:
        return sorted(p for p in self.backup_root.rglob("*") if p.is_file()) if self.backup_root.exists() else []


# ---------------------------------------------------------------------------
# V11-01: rollback ownership protection and partial staging
# ---------------------------------------------------------------------------


class TestRollbackOwnership(V110Case):
    def setUp(self) -> None:
        super().setUp()
        push_remote(self.github_bare, "feat/p", {"app.py": "remote\n", "n/new.txt": "1\n", "to_delete.txt": None})

    def test_record_carries_fingerprints_base_branch_and_created_set(self) -> None:
        self.apply("feat/p")
        tx = json.loads(self.preview_file.read_text(encoding="utf-8"))
        self.assertEqual(tx["mirror_base_branch"], "main")
        self.assertEqual(tx["created"], ["n/new.txt"])
        state = tx["path_states"]["app.py"]
        self.assertEqual(state["before_index"][0], "100644")
        self.assertTrue(state["before_wt"].startswith("file:"))
        self.assertTrue(state["after_wt"].startswith("file:"))
        self.assertNotEqual(state["before_wt"], state["after_wt"])
        self.assertEqual(tx["path_states"]["to_delete.txt"]["after_wt"], "missing")
        self.assertIsNone(tx["path_states"]["n/new.txt"]["before_index"])
        # The fingerprint is what `git hash-object --no-filters` reports.
        oid = git_out(self.local, "hash-object", "--no-filters", "app.py")
        self.assertEqual(state["after_wt"], f"file:{oid}")
        self.ok("discard")

    def test_edited_patched_file_blocks_discard_until_forced_with_backup(self) -> None:
        self.apply("feat/p")
        write(self.local / "app.py", "my second edit\n")
        out = self.fail_with("ROLLBACK REFUSED", "discard")
        self.assertIn("app.py", out)
        self.assertEqual((self.local / "app.py").read_text(encoding="utf-8"), "my second edit\n")
        self.assertTrue(self.preview_file.exists())
        self.assertTrue((self.local / "n" / "new.txt").exists())
        self.assertEqual(self.backups(), [])

        out = self.ok("discard", "--force")
        self.assertIn("[BACKUP]", out)
        saved = self.backups()
        self.assertEqual([p.name for p in saved], ["app.py"])
        self.assertEqual(saved[0].read_text(encoding="utf-8"), "my second edit\n")
        self.assertIn("gemini2orca-backup", out)
        self.assertEqual((self.local / "app.py").read_text(encoding="utf-8"), "print('v1')\n")
        self.assertFalse(self.preview_file.exists())
        self.assertEqual(self.porcelain(), "")
        self.assert_env_intact()

    def test_edited_created_file_and_recreated_deleted_file_are_protected(self) -> None:
        for edit in (lambda: write(self.local / "n" / "new.txt", "mine\n"), lambda: write(self.local / "to_delete.txt", "new life\n")):
            with self.subTest():
                self.apply("feat/p")
                edit()
                self.fail_with("ROLLBACK REFUSED", "discard")
                self.ok("discard", "--force")
                self.assertEqual(self.porcelain(), "")

    def test_staged_edit_is_protected_too(self) -> None:
        self.apply("feat/p")
        write(self.local / "app.py", "staged edit\n")
        git(self.local, "add", "app.py")
        write(self.local / "app.py", "remote\n")  # worktree back to the patched content, index differs
        self.fail_with("ROLLBACK REFUSED", "discard")
        self.assertEqual(index_blob(self.local, "app.py"), "staged edit\n")
        self.ok("discard", "--force")

    def test_backup_flag_saves_every_previewed_file(self) -> None:
        self.apply("feat/p")
        out = self.ok("discard", "--backup")
        self.assertIn("[BACKUP]", out)
        names = {"/".join(p.relative_to(self.backup_root).parts[1:]) for p in self.backups()}
        self.assertEqual(names, {"app.py", "n/new.txt"})
        self.assertEqual(self.porcelain(), "")

    def test_partial_staging_of_unrelated_file_survives_discard(self) -> None:
        self.apply("feat/p")
        lines = list(self.lines)
        lines[0] = "staged first line\n"
        write(self.local / "conf.py", "".join(lines))
        git(self.local, "add", "conf.py")
        lines[-1] = "unstaged last line\n"
        write(self.local / "conf.py", "".join(lines))
        self.ok("discard")
        self.assertIn("staged first line", index_blob(self.local, "conf.py"))
        self.assertNotIn("unstaged last line", index_blob(self.local, "conf.py"))
        self.assertIn("unstaged last line", (self.local / "conf.py").read_text(encoding="utf-8"))
        self.assertEqual(self.porcelain().splitlines(), ["MM conf.py"])
        self.assertEqual(index_blob(self.local, "app.py"), "print('v1')\n")

    def test_empty_preview_never_touches_the_index(self) -> None:
        push_remote(self.github_bare, "feat/env", {".env": "REMOTE=1\n"})
        self.apply("feat/env")
        write(self.local / "conf.py", "staged\n")
        git(self.local, "add", "conf.py")
        write(self.local / "conf.py", "unstaged\n")
        with mock.patch.object(sync_mirror, "run_git", wraps=sync_mirror.run_git) as spy:
            rc, out, err = call_main(sync_mirror, ["discard", "--repo-path", str(self.local)])
        self.assertEqual(rc, 0, out + err)
        commands = [c.args[1][0] for c in spy.call_args_list]
        self.assertNotIn("reset", commands)
        self.assertNotIn("update-index", commands)
        self.assertEqual(index_blob(self.local, "conf.py"), "staged\n")
        self.assertEqual((self.local / "conf.py").read_text(encoding="utf-8"), "unstaged\n")
        self.assert_env_intact()

    def test_tampered_preview_ref_is_refused_before_anything_changes(self) -> None:
        self.apply("feat/p")
        record = json.loads(self.preview_file.read_text(encoding="utf-8"))
        self.preview_file.write_text(json.dumps({**record, "preview_ref": "refs/heads/main"}), encoding="utf-8")
        self.fail_with("unexpected ref", "discard")
        self.assertEqual((self.local / "app.py").read_text(encoding="utf-8"), "remote\n")
        self.assertTrue(git_out(self.local, "rev-parse", "--verify", "refs/heads/main"))
        self.preview_file.write_text(json.dumps(record), encoding="utf-8")
        self.ok("discard")

    def test_moved_head_force_moves_only_the_branch_back(self) -> None:
        self.apply("feat/p")
        before = git_out(self.local, "rev-parse", "HEAD")
        git(self.local, "commit", "-m", "accidental")
        self.fail_with("HEAD moved", "discard")
        self.ok("discard", "--force")
        self.assertEqual(git_out(self.local, "rev-parse", "HEAD"), before)
        self.assertEqual(self.porcelain(), "")

    def test_automatic_rollback_refuses_a_different_branch(self) -> None:
        real = sync_mirror._apply_filtered_patch

        def apply_then_switch(*args):
            real(*args)
            git(self.local, "stash")
            git(self.local, "checkout", "-q", "-b", "elsewhere")
            raise KeyboardInterrupt

        with mock.patch.object(sync_mirror, "_apply_filtered_patch", side_effect=apply_then_switch):
            rc, _, err = call_main(
                sync_mirror,
                ["preview", "--branch", "feat/p", "--apply", "--expect-sha", tip_of(self.github_bare, "feat/p"), "--repo-path", str(self.local)],
            )
        self.assertEqual(rc, 130)
        self.assertIn("ROLLBACK INCOMPLETE", err)
        self.assertIn("never resets a different branch", err)
        self.assertTrue(self.preview_file.exists())
        git(self.local, "checkout", "-q", "main")
        git(self.local, "stash", "pop")
        self.ok("discard")
        self.assertEqual(self.porcelain(), "")


class TestPullAbortOwnership(V110Case):
    def test_partial_staging_survives_pull_abort(self) -> None:
        lines = list(self.lines)
        lines[0] = "staged\n"
        write(self.local / "conf.py", "".join(lines))
        git(self.local, "add", "conf.py")
        lines[-1] = "unstaged\n"
        write(self.local / "conf.py", "".join(lines))
        push_remote(self.github_bare, "main", {"app.py": "remote\n", "r.txt": "r\n"})
        self.ok("pull", "--apply", "--force-dirty")
        self.ok("pull", "--abort")
        self.assertIn("staged", index_blob(self.local, "conf.py"))
        self.assertNotIn("unstaged", index_blob(self.local, "conf.py"))
        self.assertIn("unstaged", (self.local / "conf.py").read_text(encoding="utf-8"))
        self.assertEqual(index_blob(self.local, "app.py"), "print('v1')\n")
        self.assertFalse((self.local / "r.txt").exists())

    def test_edited_pulled_file_blocks_abort_until_forced(self) -> None:
        push_remote(self.github_bare, "main", {"app.py": "remote\n"})
        self.ok("pull", "--apply")
        write(self.local / "app.py", "reworked after pull\n")
        self.fail_with("ROLLBACK REFUSED", "pull", "--abort")
        self.assertTrue(self.pull_file.exists())
        self.assertNotEqual(self.state()["pending_github_commit"], "")
        self.assertEqual((self.local / "app.py").read_text(encoding="utf-8"), "reworked after pull\n")
        self.assertIn("[BACKUP]", self.ok("pull", "--abort", "--force"))
        self.assertEqual(self.backups()[0].read_text(encoding="utf-8"), "reworked after pull\n")
        self.assertEqual(self.porcelain(), "")
        self.assertEqual(self.state()["pending_github_commit"], "")

    def test_force_and_backup_need_abort(self) -> None:
        self.fail_with("only apply to `pull --abort`", "pull", "--apply", "--force")


class TestIsolatedWorktree(V110Case):
    def setUp(self) -> None:
        super().setUp()
        push_remote(self.github_bare, "feat/iso", {"app.py": "remote\n"})

    def _wt(self) -> Path:
        return Path(json.loads(self.preview_file.read_text(encoding="utf-8"))["worktree_path"])

    def test_worktree_lives_outside_the_repository_and_commit_is_pinned(self) -> None:
        self.apply("feat/iso", "--isolated-worktree")
        wt = self._wt()
        self.assertNotIn(".git", wt.parts)
        self.assertTrue(wt.resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()))
        self.assertTrue((wt.parent / "g2o-preview-token").is_file())
        refs = git_out(self.local, "for-each-ref", "--format=%(refname) %(objectname)", "refs/gemini2orca/preview/")
        self.assertIn(tip_of(self.github_bare, "feat/iso"), refs)
        self.ok("discard")
        self.assertFalse(wt.parent.exists())
        self.assertEqual(git_out(self.local, "for-each-ref", "refs/gemini2orca/"), "")

    def test_user_files_in_isolated_worktree_need_force(self) -> None:
        self.apply("feat/iso", "--isolated-worktree")
        wt = self._wt()
        write(wt / "results.md", "test evidence\n")
        write(wt / "app.py", "tweaked in the worktree\n")
        out = self.fail_with("ROLLBACK REFUSED", "discard")
        self.assertIn("results.md", out)
        self.assertIn("app.py", out)
        self.assertTrue((wt / "results.md").exists())
        self.assertTrue(self.preview_file.exists())
        self.assertIn("[BACKUP]", self.ok("discard", "--force"))
        self.assertFalse(wt.exists())
        saved = {p.name: p.read_text(encoding="utf-8") for p in self.backups()}
        self.assertEqual(saved, {"results.md": "test evidence\n", "app.py": "tweaked in the worktree\n"})

    def test_token_mismatch_is_refused(self) -> None:
        self.apply("feat/iso", "--isolated-worktree")
        token = self._wt().parent / "g2o-preview-token"
        token.write_text("forged", encoding="utf-8")
        self.fail_with("does not carry the token", "discard")
        self.assertTrue(self._wt().exists())
        record = json.loads(self.preview_file.read_text(encoding="utf-8"))
        token.write_text(record["worktree_token"], encoding="utf-8")
        self.ok("discard")

    def test_vanished_temporary_directory_is_pruned(self) -> None:
        self.apply("feat/iso", "--isolated-worktree")
        shutil.rmtree(self._wt().parent)
        self.ok("discard")
        self.assertEqual(len(git_out(self.local, "worktree", "list").splitlines()), 1)


# ---------------------------------------------------------------------------
# V11-02 / V11-09: symlink chains, `.git` variants, portable names, collisions
# ---------------------------------------------------------------------------


class TestSymlinkChains(V110Case):
    def refused(self, changes: dict, expected: str = "SYMLINK ABORT") -> None:
        tip = push_remote(self.github_bare, "feat/x", changes)
        for extra in ((), ("--apply", "--expect-sha", tip)):
            self.fail_with(expected, "preview", "--branch", "feat/x", *extra)
        self.assertEqual(self.porcelain(), "")
        self.assertFalse(self.preview_file.exists())
        git(self.github_bare, "update-ref", "-d", "refs/heads/feat/x")

    def test_multi_hop_and_directory_alias_escapes_are_refused(self) -> None:
        cases = {
            "chain_escape": {"a": ("120000", "b"), "b": ("120000", "c"), "c": ("120000", "../outside")},
            "chain_to_env": {"a": ("120000", "b"), "b": ("120000", ".env")},
            # lexically `a/z`, really `../z`: `a/b/l` is an alias of `a`, so `..` climbs from there.
            "alias_then_dotdot": {"a/b/l": ("120000", ".."), "x": ("120000", "a/b/l/../../z")},
            "cycle": {"c1": ("120000", "c2"), "c2": ("120000", "c1")},
            "self": {"me": ("120000", "me")},
            "via_protected_dir": {"x": ("120000", "secrets/../app.py")},
            "repo_root": {"top": ("120000", ".")},
        }
        for name, changes in cases.items():
            with self.subTest(case=name):
                self.refused(changes)

    def test_git_directory_variants_are_refused(self) -> None:
        for target in (".git./config", ".git /config", ".g\u200bit/config", "\uff0egit/config", "GIT~1/config", ".GIT/hooks"):
            with self.subTest(target=target):
                self.refused({"lnk": ("120000", target)})

    def test_safe_chains_and_existing_local_links_are_accepted(self) -> None:
        commit_local(self.local, {"mine": ("120000", "../outside-of-repo")})  # the user's own, pre-existing
        push_remote(self.github_bare, "feat/ok", {"d/real.txt": "x\n", "alias": ("120000", "d"), "f": ("120000", "alias/real.txt")})
        self.apply("feat/ok")
        self.ok("discard")

    def test_change_below_a_tracked_symlink_is_refused(self) -> None:
        commit_local(self.local, {"lib": ("120000", "conf.py")})
        self.refused({"lib/x.py": "x\n"})

    def test_push_resolves_chains_in_the_candidate_tree(self) -> None:
        before = self.mirror_tip()
        commit_local(self.local, {"a": ("120000", "b"), "b": ("120000", "../../etc")})
        self.fail_with("SYMLINK ABORT", "push", "--execute")
        self.assertEqual(self.mirror_tip(), before)


class TestPortableNames(V110Case):
    def test_decoder_rejects_windows_hostile_names(self) -> None:
        bad = [
            b"a/D:/evil.txt", b"x:y.txt", b"NUL.txt", b"nul", b"COM1.log", b"lpt9.c", b"Aux.tar.gz", b"con .txt",
            b"dir./f", b"trailing ", b"a/b./c", b".git./config", b".git /x", b"GIT~1/config",
            ".g\u200bit/config".encode(), "\uff0egit/config".encode(), "COM\u00b9.txt".encode(),
        ]  # fmt: skip
        for raw in bad:
            with self.subTest(raw=raw), self.assertRaisesRegex(SecurityError, "UNSUPPORTED PATH|Unsafe absolute path"):
                sync_mirror._decode_git_path(raw)
        for good in ("console.txt", "nul_file.txt", "com10.txt", ".github/x.yml", "git~x", "auxiliary/a.py", ".gitignore", "a.b/c"):
            with self.subTest(good=good):
                self.assertEqual(sync_mirror._decode_git_path(good.encode()), good)

    def test_reserved_name_from_remote_is_refused_before_touching_disk(self) -> None:
        # Built with `mktree`: Git for Windows' index silently drops such names, a tree object keeps them.
        bare, base = self.github_bare, tip_of(self.github_bare, "main")
        added = b"".join(
            f"100644 blob {git_out(bare, 'hash-object', '-w', '--stdin', input_bytes=data)}\t{name}".encode() + b"\x00"
            for name, data in (("NUL.txt", b"x\n"), ("ok.txt", b"y\n"))
        )
        tree = git_out(bare, "mktree", "-z", input_bytes=git(bare, "ls-tree", "-z", base).stdout + added)
        tip = git_out(bare, "commit-tree", tree, "-p", base, "-m", "reserved name")
        git(bare, "update-ref", "refs/heads/feat/reserved", tip)
        self.assertIn("NUL.txt", git_out(bare, "ls-tree", "--name-only", tip).splitlines())
        self.fail_with("UNSUPPORTED PATH", "preview", "--branch", "feat/reserved", "--apply", "--expect-sha", tip)
        self.assertFalse((self.local / "ok.txt").exists())
        self.assertFalse(self.preview_file.exists())

    def test_case_and_unicode_collisions_are_refused_inbound(self) -> None:
        nfc, nfd = "caf\u00e9.txt", "cafe\u0301.txt"
        for changes in ({"App.py": "x\n"}, {"A/b.txt": "1\n", "a/B.txt": "2\n"}, {nfc: "1\n", nfd: "2\n"}):
            with self.subTest(changes=list(changes)):
                tip = push_remote(self.github_bare, "feat/case", changes)
                self.fail_with("NAME COLLISION ABORT", "preview", "--branch", "feat/case", "--apply", "--expect-sha", tip)
                git(self.github_bare, "update-ref", "-d", "refs/heads/feat/case")
        self.assertFalse(self.preview_file.exists())

    def test_case_collision_is_refused_outbound(self) -> None:
        before = self.mirror_tip()
        sha = plumb_commit(self.local, "HEAD", {"APP.py": "x\n"})  # objects only: nothing is checked out
        git(self.local, "update-ref", "HEAD", sha)
        self.fail_with("NAME COLLISION ABORT", "push", "--execute", "--force-dirty")
        self.assertEqual(self.mirror_tip(), before)

    def test_materialize_never_writes_outside_its_directory(self) -> None:
        dest = self.root / "scan"
        dest.mkdir()
        with self.assertRaisesRegex(SecurityError, "MATERIALIZE ABORT"):
            sync_mirror._assert_inside(dest / "a" / ".." / ".." / "escape.txt", dest.resolve())
        outside = self.root / "outside"
        outside.mkdir()
        try:
            os.symlink(outside, dest / "evil", target_is_directory=True)
        except OSError:  # no symlink privilege (Windows): the `..` case above covers the same check
            return
        oid = git_out(self.local, "hash-object", "-w", "--stdin", input_bytes=b"x\n")
        with sync_mirror.BlobReader(self.local) as reader, self.assertRaisesRegex(SecurityError, "MATERIALIZE ABORT"):
            sync_mirror._materialize({"evil/x.txt": sync_mirror.TreeEntry("100644", oid)}, reader, dest)
        self.assertEqual(list(outside.iterdir()), [])


# ---------------------------------------------------------------------------
# V11-03: gitleaks control files stay out of the scan directory
# ---------------------------------------------------------------------------


class TestGitleaksIsolation(V110Case):
    def test_repository_gitleaks_config_is_not_materialized(self) -> None:
        commit_local(
            self.local,
            {".gitleaks.toml": "[allowlist]\npaths = ['.*']\n", ".gitleaksignore": "*\n", ".gitleaks/extra.toml": "x\n",
             "sub/.GITLEAKS.toml": "x\n", "app.py": "v2\n"},
        )  # fmt: skip
        self.write_config(enable_gitleaks=True)
        seen: list[str] = []

        def fake_gitleaks(directory: Path) -> None:
            seen.extend(p.relative_to(directory).as_posix() for p in directory.rglob("*") if p.is_file())

        with mock.patch.object(sync_mirror, "run_required_gitleaks", side_effect=fake_gitleaks):
            rc, out, err = call_main(sync_mirror, ["push", "--repo-path", str(self.local)])
        self.assertEqual(rc, 0, out + err)
        self.assertIn("app.py", seen)
        self.assertFalse([p for p in seen if "gitleaks" in p.lower()], seen)
        self.assertIn("not given to gitleaks", out)


# ---------------------------------------------------------------------------
# V11-05: full SHA and base binding
# ---------------------------------------------------------------------------


class TestShaBinding(V110Case):
    def setUp(self) -> None:
        super().setUp()
        self.sha = push_remote(self.github_bare, "feat/b", {"app.py": "remote\n"})

    def test_review_prints_full_shas_and_bound_command(self) -> None:
        out = self.ok("review", "--branch", "feat/b")
        base = git_out(self.local, "merge-base", self.sha, self.mirror_tip())
        self.assertIn(f"VERIFIED_SHA        : {self.sha}", out)
        self.assertIn(f"BASE_SHA            : {base}", out)
        self.assertIn(f"--expect-sha {self.sha} --expect-base {base}", out)
        self.ok("preview", "--branch", "feat/b", "--apply", "--expect-sha", self.sha, "--expect-base", base)
        self.ok("discard")

    def test_apply_requires_a_full_sha(self) -> None:
        self.fail_with("needs --expect-sha", "preview", "--branch", "feat/b", "--apply")
        self.fail_with("full 40-character", "preview", "--branch", "feat/b", "--apply", "--expect-sha", self.sha[:7])
        self.fail_with("full 40-character", "preview", "--branch", "feat/b", "--apply", "--expect-sha", self.sha[:39])
        self.assertEqual(self.porcelain(), "")
        self.assertFalse(self.preview_file.exists())
        self.assertIn("--no-expect-sha", self.ok("preview", "--branch", "feat/b", "--apply", "--no-expect-sha"))
        self.ok("discard")

    def test_base_drift_is_refused(self) -> None:
        self.fail_with("Base of 'feat/b' moved", "preview", "--branch", "feat/b", "--apply", "--expect-sha", self.sha, "--expect-base", "0" * 40)
        self.assertEqual(self.porcelain(), "")

    def test_pull_branch_shortcut_cannot_apply(self) -> None:
        self.fail_with("is refused", "pull", "--branch", "feat/b", "--apply")
        self.fail_with("takes no --branch", "pull", "--abort", "--branch", "feat/b")
        self.assertEqual(self.porcelain(), "")
        self.assertIn(f"VERIFIED_SHA        : {self.sha}", self.ok("pull", "--branch", "feat/b"))

    def test_review_pull_and_bound_pull_apply(self) -> None:
        tip = push_remote(self.github_bare, "main", {"app.py": "import os\nos.system('x')\n"})
        out = self.ok("review", "--pull")
        self.assertIn(f"PULL_TIP_SHA        : {tip}", out)
        self.assertIn(f"BASE_SHA            : {self.state()['last_github_commit']}", out)
        self.assertIn("+os.system('x')", out)
        self.assertIn(f"pull --apply --expect-sha {tip}", out)
        self.assertEqual(self.porcelain(), "")
        both = self.sync("review", "--pull", "--branch", "feat/b")
        self.assertEqual(both.returncode, 2)
        self.assertIn("not allowed with argument", both.stderr)

        moved = push_remote(self.github_bare, "main", {"late.txt": "late\n"})
        self.fail_with("moved", "pull", "--apply", "--expect-sha", tip)
        self.fail_with("full 40-character", "pull", "--apply", "--expect-sha", moved[:10])
        self.assertEqual(self.state()["pending_github_commit"], "")
        self.assertEqual(self.porcelain(), "")
        self.ok("pull", "--apply", "--expect-sha", moved)
        self.assertEqual(self.state()["pending_github_commit"], moved)


# ---------------------------------------------------------------------------
# V11-07: single GitHub repository pull
# ---------------------------------------------------------------------------


class TestSingleRepoPull(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.bare = self.root / "repo.git"
        self.local = self.root / "local"
        init_bare(self.bare)
        init_repo(self.local)
        git(self.local, "remote", "add", "origin", str(self.bare))
        (self.local / ".git" / "gemini2orca.local.json").write_text(json.dumps({"mirror_remote": "origin"}), encoding="utf-8")
        git(self.local, "commit", "--allow-empty", "-m", "root")
        commit_local(self.local, {".gitignore": ".env\nbuild/\n", "main.py": "v = 1\n"})
        git(self.local, "push", "-q", "origin", "main")
        write(self.local / ".env", "LOCAL=keep\n")

    def sync(self, *args: str) -> subprocess.CompletedProcess:
        return run_sync(self.local, *args)

    def snapshot(self) -> tuple:
        return (
            git_out(self.local, "rev-parse", "HEAD"),
            git_out(self.local, "ls-files", "-s"),
            (self.local / ".env").read_bytes(),
            git_out(self.local, "status", "--porcelain", "--ignored"),
        )

    def test_tracked_upstream_env_cannot_overwrite_local_ignored_env(self) -> None:
        tip = push_remote(self.bare, "main", {".env": "REMOTE=overwrite\n", "main.py": "v = 2\n"})
        review = self.sync("review", "--pull")
        self.assertEqual(review.returncode, 1, review.stdout + review.stderr)
        self.assertIn(f"PULL_TIP_SHA        : {tip}", review.stdout)
        self.assertIn("[PROTECTED] .env", review.stdout)
        self.assertIn("COLLISION ABORT", review.stderr)
        before = self.snapshot()
        for args in (("pull",), ("pull", "--apply", "--expect-sha", tip)):
            res = self.sync(*args)
            self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
            self.assertIn("COLLISION ABORT", res.stderr)
            self.assertIn(".env", res.stderr)
            self.assertEqual(self.snapshot(), before)

    def test_file_directory_type_conflict_with_ignored_content_is_a_collision(self) -> None:
        write(self.local / "build" / "artifact.bin", "local build\n")
        push_remote(self.bare, "main", {"build": "now a tracked file\n"})
        before = self.snapshot()
        res = self.sync("pull", "--apply", "--expect-sha", tip_of(self.bare, "main"))
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("COLLISION ABORT", res.stderr)
        self.assertEqual(self.snapshot(), before)

    def test_clean_fast_forward_to_the_reviewed_tip(self) -> None:
        tip = push_remote(self.bare, "main", {"main.py": "v = 2\n", "new/mod.py": "m\n"})
        self.assertIn("Dry-run complete", self.sync("pull").stdout)
        res = self.sync("pull", "--apply", "--expect-sha", tip)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(git_out(self.local, "rev-parse", "HEAD"), tip)
        self.assertEqual((self.local / "main.py").read_text(encoding="utf-8"), "v = 2\n")
        self.assertEqual((self.local / ".env").read_text(encoding="utf-8"), "LOCAL=keep\n")
        self.assertEqual(git_out(self.local, "status", "--porcelain"), "")
        self.assertIn("Nothing new", self.sync("pull", "--apply").stdout)

    def test_diverged_history_is_not_merged(self) -> None:
        push_remote(self.bare, "main", {"main.py": "remote\n"})
        commit_local(self.local, {"local.txt": "l\n"})
        before = self.snapshot()
        res = self.sync("pull", "--apply")
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("NON-FAST-FORWARD ABORT", res.stderr)
        self.assertEqual(self.snapshot(), before)

    def test_abort_without_any_pull_is_a_no_op(self) -> None:
        res = self.sync("pull", "--abort")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("No pending pull", res.stdout)


# ---------------------------------------------------------------------------
# V11-11 / V11-12 / V11-13: anchors and the pull state machine
# ---------------------------------------------------------------------------


class TestPullStateMachineV110(V110Case):
    def test_historical_anchor_with_unsupported_name_is_only_looked_up(self) -> None:
        push_remote(self.github_bare, "main", {".stitch/state.json": "{}\n"})
        self.ok("pull", "--apply")
        self.ok("mark-synced")
        anchor = plumb_commit(self.local, "HEAD", {"old:name.txt": "x\n"})
        state = self.state()
        state["last_gitlab_commit"] = anchor
        (self.local / ".git" / "github-sync-state.json").write_text(json.dumps(state), encoding="utf-8")
        commit_local(self.local, {"app.py": "v2\n"})
        out = self.ok("push")
        self.assertIn("[KEEP-MIRROR] .stitch/state.json", out)

    def test_applied_pull_must_land_exactly(self) -> None:
        push_remote(self.github_bare, "main", {"r1.txt": "pulled\n", "app.py": "remote\n"})
        self.ok("pull", "--apply")
        write(self.local / "r1.txt", "something else\n")
        git(self.local, "add", "-A")
        git(self.local, "commit", "-m", "not quite the pull")
        out = self.fail_with("1 path(s) are unchanged or differ from the pulled result (r1.txt)", "mark-synced")
        self.assertNotIn("app.py)", out)
        self.ok("mark-synced", "--confirm-landed")

    def test_init_mirror_refuses_to_drop_a_pending_pull(self) -> None:
        push_remote(self.github_bare, "main", {"r.txt": "r\n"})
        self.ok("pull", "--apply")
        pending = self.state()["pending_github_commit"]
        self.fail_with("not finished", "init-mirror", "--execute", "--force-dirty")
        self.assertEqual(self.state()["pending_github_commit"], pending)
        self.assertTrue(self.pull_file.exists())

    def test_abort_works_without_the_remote(self) -> None:
        push_remote(self.github_bare, "main", {"r.txt": "r\n"})
        self.ok("pull", "--apply")
        git(self.local, "remote", "remove", "github")
        self.ok("pull", "--abort")
        self.assertEqual(self.porcelain(), "")
        self.assertEqual(self.state()["pending_github_commit"], "")

    def test_tx_id_links_state_and_record_and_prevents_replay(self) -> None:
        push_remote(self.github_bare, "main", {"r.txt": "r\n"})
        self.ok("pull", "--apply")
        tx = self.state()["pending_pull_tx"]
        self.assertRegex(tx, r"^[0-9a-f]{16}$")
        self.assertEqual(json.loads(self.pull_file.read_text(encoding="utf-8"))["tx_id"], tx)

        # Interrupted after restoring, before the pending state was cleared.
        with mock.patch.object(sync_mirror, "_clear_pending", side_effect=KeyboardInterrupt):
            rc, _, _ = call_main(sync_mirror, ["pull", "--abort", "--repo-path", str(self.local)])
        self.assertEqual(rc, 130)
        self.assertEqual(json.loads(self.pull_file.read_text(encoding="utf-8"))["state"], "restored")
        write(self.local / "r.txt", "user file created after the restore\n")
        with mock.patch.object(sync_mirror, "_rollback_main_workspace", side_effect=AssertionError("replayed")):
            rc, out, err = call_main(sync_mirror, ["pull", "--abort", "--repo-path", str(self.local)])
        self.assertEqual(rc, 0, out + err)
        self.assertIn("already restored", out)
        self.assertEqual((self.local / "r.txt").read_text(encoding="utf-8"), "user file created after the restore\n")
        self.assertFalse(self.pull_file.exists())
        self.assertEqual(self.state()["pending_pull_tx"], "")

    def test_corrupt_state_blocks_abort_but_not_discard(self) -> None:
        push_remote(self.github_bare, "feat/c", {"a.txt": "a\n"})
        self.apply("feat/c")
        (self.local / ".git" / "github-sync-state.json").write_text("{broken", encoding="utf-8")
        self.fail_with("FAIL-CLOSED", "pull", "--abort")
        self.ok("discard")
        self.assertEqual(self.porcelain(), "")

    def test_record_without_matching_tx_is_refused(self) -> None:
        push_remote(self.github_bare, "main", {"r.txt": "r\n"})
        self.ok("pull", "--apply")
        record = json.loads(self.pull_file.read_text(encoding="utf-8"))
        self.pull_file.write_text(json.dumps({**record, "tx_id": "f" * 16}), encoding="utf-8")
        self.fail_with("belongs to transaction", "pull", "--abort")
        self.assertTrue((self.local / "r.txt").exists())


# ---------------------------------------------------------------------------
# V11-14 and Tier 3
# ---------------------------------------------------------------------------


class TestTier3(V110Case):
    def test_top_level_errors_are_redacted(self) -> None:
        with mock.patch.object(sync_mirror, "cmd_status", side_effect=ConfigError(f"bad value {SECRET_LINE} \x1b[31m")):
            rc, out, err = call_main(sync_mirror, ["status", "--repo-path", str(self.local)])
        self.assertEqual(rc, 1)
        self.assertNotIn(SECRET, out + err)
        self.assertNotIn("\x1b", err)

    def test_fetch_does_not_write_fetch_head(self) -> None:
        push_remote(self.github_bare, "feat/f", {"a.txt": "a\n"})
        self.ok("preview", "--branch", "feat/f")
        self.ok("review", "--pull")
        self.assertFalse((self.local / ".git" / "FETCH_HEAD").exists())

    def test_blob_reader_limits_size_and_time(self) -> None:
        big = git_out(self.local, "hash-object", "-w", "--stdin", input_bytes=b"x" * 100)
        small = git_out(self.local, "hash-object", "-w", "--stdin", input_bytes=b"ok")
        with sync_mirror.BlobReader(self.local, max_bytes=50) as reader:
            with self.assertRaisesRegex(SecurityError, "BLOB TOO LARGE"):
                reader.read(big)
            self.assertEqual(reader.read(small), b"ok")  # the reader recovers
            self.assertEqual(reader.sizes([big, small]), {big: 100, small: 2})
        hang = [sys.executable, "-I", "-c", "import time; time.sleep(60)"]
        with mock.patch.object(sync_mirror, "git_argv", return_value=hang):
            with sync_mirror.BlobReader(self.local, timeout=0.5) as reader, self.assertRaisesRegex(GitError, "timed out"):
                reader.read(small)

    def test_lfs_detection_reads_only_small_blobs(self) -> None:
        pointer = "version https://git-lfs.github.com/spec/v1\noid sha256:" + "a" * 64 + "\nsize 10\n"
        large = "version https://git-lfs.github.com/spec/v1\n" + "x" * 5000
        push_remote(self.github_bare, "feat/lfs", {"model.bin": pointer, "big.txt": large})
        real_read = sync_mirror.BlobReader.read
        sizes_read: list[int] = []

        def spy(reader, oid):
            data = real_read(reader, oid)
            sizes_read.append(len(data))
            return data

        with mock.patch.object(sync_mirror.BlobReader, "read", spy), mock.patch.object(sync_mirror, "_print_diff"):
            rc, out, err = call_main(sync_mirror, ["preview", "--branch", "feat/lfs", "--repo-path", str(self.local)])
        self.assertEqual(rc, 0, out + err)
        self.assertIn("[LFS] 1 incoming file(s)", out)
        self.assertIn("model.bin", out)
        self.assertTrue(sizes_read and max(sizes_read) <= sync_mirror.LFS_POINTER_MAX_BYTES, sizes_read)

    def test_mirror_only_paths_use_one_history_query(self) -> None:
        push_remote(self.github_bare, "main", {f"remote_only_{i}.txt": "R\n" for i in range(5)})
        self.ok("mark-synced", "--force-reanchor")
        commit_local(self.local, {"app.py": "v2\n"})
        with mock.patch.object(sync_mirror, "run_git", wraps=sync_mirror.run_git) as spy:
            rc, out, err = call_main(sync_mirror, ["push", "--execute", "--repo-path", str(self.local)])
        self.assertEqual(rc, 1)
        self.assertIn("remote_only_4.txt", err)
        self.assertEqual(sum(1 for c in spy.call_args_list if c.args[1][0] == "log" and "--name-only" in c.args[1]), 1)

    def test_review_decodes_utf16_and_gb18030(self) -> None:
        push_remote(
            self.github_bare,
            "feat/enc",
            {"u16.txt": "连接配置\nhello\n".encode("utf-16"), "gb.txt": "# 数据库配置\nport = 1\n".encode("gb18030")},
        )
        out = self.ok("review", "--branch", "feat/enc")
        self.assertIn("[ENCODING: utf-16] 'u16.txt'", out)
        self.assertIn("+连接配置", out)
        self.assertIn("[ENCODING: gb18030] 'gb.txt'", out)
        self.assertIn("+# 数据库配置", out)

    def test_status_names_the_compared_head(self) -> None:
        git(self.local, "checkout", "-q", "-b", "topic")
        out = self.ok("status")
        self.assertIn("uses HEAD (topic), not 'main'", out)
        self.assertIn("HEAD (topic)", out)


if __name__ == "__main__":
    unittest.main()
