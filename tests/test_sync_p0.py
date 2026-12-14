"""Adversarial regression tests for the five release-blocking (P0) findings of v1.0.0."""

from __future__ import annotations

import os
import unittest
from unittest import mock

from fixtures import SECRET, SECRET_LINE, DualRemoteCase, call_main, commit_local, git, git_out, push_remote, tree_map

import sync_mirror
from common import GitError, SecurityError


def preview_apply(case, branch: str) -> list[str]:
    """`preview --apply` bound to the reviewed tip, as required since v1.1.0."""
    return ["preview", "--branch", branch, "--apply", "--expect-sha", git_out(case.github_bare, "rev-parse", f"refs/heads/{branch}")]


class TestP01SymlinkSafety(DualRemoteCase):
    """Removing a preview must never follow a symlink, and unsafe incoming links are refused."""

    def test_discard_removes_the_link_itself_not_the_tracked_target(self) -> None:
        push_remote(self.github_bare, "feat/link", {"alias.py": ("120000", "app.py"), "d/alias": ("120000", "../conf.py")})
        self.ok(*preview_apply(self, "feat/link"))
        self.assertTrue(os.path.lexists(self.local / "alias.py"))
        self.ok("discard")
        self.assertFalse(os.path.lexists(self.local / "alias.py"))
        self.assertFalse(os.path.lexists(self.local / "d"))
        self.assertEqual((self.local / "app.py").read_text(encoding="utf-8"), "print('v1')\n")
        self.assertEqual(self.porcelain(), "")
        self.assert_env_intact()

    def test_rollback_never_follows_links_to_env_or_outside(self) -> None:
        """Even when a link bypassed validation (e.g. created by v1.0.0), only the link is removed."""
        outside = self.root / "outside.txt"
        outside.write_text("precious\n", encoding="utf-8")
        links = {"config.env.link": ".env", "abs.link": str(outside), "dangling.link": "nowhere"}
        created = []
        for name, target in links.items():
            try:
                os.symlink(target, self.local / name)
            except OSError:  # Windows without the symlink privilege: a plain file exercises the same path
                (self.local / name).write_text(target, encoding="utf-8")
            created.append(name)
        record = {
            "original_head": git_out(self.local, "rev-parse", "HEAD"),
            "changed_paths": created,
            "created_paths": created,
            "created_dirs": [],
        }
        self.assertEqual(sync_mirror._rollback_main_workspace(self.local, record, verify=False), [])
        for name in created:
            self.assertFalse(os.path.lexists(self.local / name))
        self.assertEqual(outside.read_text(encoding="utf-8"), "precious\n")
        self.assert_env_intact()

    def test_conflict_rollback_with_link_keeps_target(self) -> None:
        push_remote(self.github_bare, "feat/conflict", {"app.py": "print('remote')\n", "alias": ("120000", "conf.py")})
        commit_local(self.local, {"app.py": "print('local')\n"})
        self.fail_with("git apply --3way failed", *preview_apply(self, "feat/conflict"))
        self.assertEqual(self.porcelain(), "")
        self.assertFalse(os.path.lexists(self.local / "alias"))
        self.assertEqual((self.local / "conf.py").read_text(encoding="utf-8"), "".join(self.lines))
        self.assertFalse((self.local / ".git" / "gemini2orca-preview.json").exists())
        self.assert_env_intact()

    def test_unsafe_incoming_links_are_refused_by_preview_and_pull(self) -> None:
        targets = {
            "env": ".env",
            "abs": "/etc/hosts",
            "drive": "C:/Windows/win.ini",
            "escape": "../../outside",
            "secrets": "secrets",
            "nested": "./x/../secrets",
            "gitdir": ".git/config",
            "backslash": "..\\outside",
        }
        for name, target in targets.items():
            tip = push_remote(self.github_bare, f"feat/{name}", {"lnk": ("120000", target)})
            for extra in ((), ("--apply", "--expect-sha", tip)):
                with self.subTest(target=target, extra=extra):
                    self.fail_with("SYMLINK ABORT", "preview", "--branch", f"feat/{name}", *extra)
                    self.assertFalse(os.path.lexists(self.local / "lnk"))
        push_remote(self.github_bare, "main", {"lnk": ("120000", ".env")})
        self.fail_with("SYMLINK ABORT", "pull", "--apply")
        self.assertEqual(self.state()["pending_github_commit"], "")
        self.assertEqual(self.porcelain(), "")
        self.assert_env_intact()

    def test_dangling_untracked_link_is_a_collision(self) -> None:
        try:
            os.symlink("missing-target", self.local / "x.ignored_local")
        except OSError:
            (self.local / "x.ignored_local").write_text("mine", encoding="utf-8")
        push_remote(self.github_bare, "feat/col", {"x.ignored_local": "remote\n"})
        self.fail_with("COLLISION ABORT", *preview_apply(self, "feat/col"))
        self.assertTrue(os.path.lexists(self.local / "x.ignored_local"))


class TestP02LiteralPaths(DualRemoteCase):
    def test_glob_shaped_name_cannot_smuggle_protected_path(self) -> None:
        (self.local / ".env").unlink()
        changes = {"[.]env": "decoy\n", ".env": "REMOTE=1\n", "pages/[id].tsx": "x\n"}
        if os.name != "nt":  # '*' and '?' are not valid in Windows file names
            changes.update({"*": "star\n", "?env": "q\n"})
        push_remote(self.github_bare, "feat/glob", changes)
        out = self.ok(*preview_apply(self, "feat/glob"))
        self.assertIn("[SKIP] .env", out)
        self.assertFalse((self.local / ".env").exists())
        self.assertEqual((self.local / "[.]env").read_text(encoding="utf-8"), "decoy\n")
        self.ok("discard")
        self.assertFalse((self.local / ".env").exists())
        self.assertFalse((self.local / "[.]env").exists())
        self.assertEqual(self.porcelain(), "")

    def test_bracket_names_delete_only_the_literal_file(self) -> None:
        commit_local(self.local, {"p/[id].tsx": "route\n", "p/i.tsx": "i\n", "p/d.tsx": "d\n"})
        self.ok("push", "--execute")
        commit_local(self.local, {"p/[id].tsx": None})
        self.ok("push", "--execute")
        mirror = tree_map(self.github_bare, "main")
        self.assertNotIn("p/[id].tsx", mirror)
        self.assertIn("p/i.tsx", mirror)
        self.assertIn("p/d.tsx", mirror)

    def test_unusual_names_round_trip(self) -> None:
        # ':' is refused since v1.1.0 (drive prefix / NTFS stream); pathspec magic is still covered by '(top)'.
        names = ["-leading dash.txt", "空 格/中文 名.txt", "quote'name.txt", "(top)magic.txt"]
        if os.name != "nt":
            names += ["tab\tname.txt", "new\nline.txt", 'double"quote.txt']
        push_remote(self.github_bare, "feat/names", {n: f"{i}\n" for i, n in enumerate(names)})
        self.ok(*preview_apply(self, "feat/names"))
        for i, name in enumerate(names):
            self.assertEqual((self.local / name).read_text(encoding="utf-8"), f"{i}\n")
        self.ok("discard")
        self.assertEqual(self.porcelain(), "")
        commit_local(self.local, {n: "local\n" for n in names})
        self.ok("push", "--execute")
        self.assertLessEqual(set(names), set(tree_map(self.github_bare, "main")))

    def test_large_change_set_does_not_depend_on_command_line_length(self) -> None:
        changes = {f"generated/{'d' * 60}/{i:04d}_{'n' * 60}.txt": f"{i}\n" for i in range(600)}
        push_remote(self.github_bare, "feat/large", changes)
        self.ok(*preview_apply(self, "feat/large"))
        self.ok("discard")
        self.assertEqual(self.porcelain(), "")
        self.assertFalse((self.local / "generated").exists())

    def test_patch_touching_an_unreviewed_path_is_refused(self) -> None:
        tip = push_remote(self.github_bare, "feat/two", {"a.txt": "a\n", "b.txt": "b\n"})
        git(self.local, "fetch", "github", "feat/two")
        entries = sync_mirror._get_delta_entries(self.local, f"{tip}~1", tip)
        patch = sync_mirror._generate_patch(self.local, entries)
        with self.assertRaisesRegex(SecurityError, "unexpected: b.txt"):
            sync_mirror._assert_patch_paths(self.local, patch, entries[:1])
        with self.assertRaisesRegex(SecurityError, "missing: b.txt"):
            sync_mirror._assert_patch_paths(self.local, sync_mirror._generate_patch(self.local, entries[:1]), entries)


class TestP03ContentScan(DualRemoteCase):
    def assert_blocked(self, changes: dict, expected: str = "SANITIZATION ABORT") -> None:
        before_head, before_mirror = git_out(self.local, "rev-parse", "HEAD"), self.mirror_tip()
        commit_local(self.local, changes)
        for args in (("push",), ("push", "--execute")):
            out = self.fail_with(expected, *args)
            self.assertNotIn(SECRET, out)
        self.assertEqual(self.mirror_tip(), before_mirror)
        git(self.local, "reset", "--hard", before_head)

    def test_display_settings_and_attributes_cannot_disable_the_scan(self) -> None:
        settings = [
            ("color.diff", "always"),
            ("color.ui", "always"),
            ("diff.external", "true"),
            ("diff.noprefix", "true"),
            ("diff.mnemonicPrefix", "true"),
            ("diff.context", "0"),
        ]
        for key, value in settings:
            with self.subTest(config=key):
                git(self.local, "config", key, value)
                self.assert_blocked({"app.py": f"print('v2')\n{SECRET_LINE}\n"})
                # The same settings must not break applying patches either.
                push_remote(self.github_bare, "feat/cfg", {"app.py": f"print('{key}')\n"})
                self.ok(*preview_apply(self, "feat/cfg"))
                self.assertIn(key, (self.local / "app.py").read_text(encoding="utf-8"))
                self.ok("discard")
                git(self.local, "config", "--unset", key)
        with self.subTest(attribute="-diff"):
            self.assert_blocked({".gitattributes": "*.conf -diff\n", "x.conf": SECRET_LINE + "\n"})
        with self.subTest(attribute="textconv"):
            git(self.local, "config", "diff.hide.textconv", "true")
            self.assert_blocked({".gitattributes": "*.conf diff=hide\n", "x.conf": SECRET_LINE + "\n"})

    def test_line_and_encoding_tricks_are_still_scanned(self) -> None:
        token = "ghp_" + "A1b2" * 8
        cases = {
            "plus_prefix": {"note.txt": f"++ {SECRET_LINE}\n"},
            "cr_only": {"cr.txt": f"a\r{SECRET_LINE}\rb\r"},
            "form_feed": {"ff.txt": f"a\f{SECRET_LINE}\n"},
            "utf16_bom": {"u16.txt": SECRET_LINE.encode("utf-16")},
            "utf16le_no_bom": {"u16le.txt": f"连接配置\n{SECRET_LINE}\n".encode("utf-16-le")},
            "utf16be_no_bom": {"u16be.txt": f"{SECRET_LINE}\n".encode("utf-16-be")},
            "utf32_bom": {"u32.txt": SECRET_LINE.encode("utf-32")},
            "utf8_bom": {"bom.txt": b"\xef\xbb\xbf" + SECRET_LINE.encode()},
            "gbk": {"gbk.txt": f"# 数据库配置\n{SECRET_LINE}\n".encode("gbk")},
            "stray_nul": {"stray_nul.txt": b"\x00" + SECRET_LINE.encode()},
            "svg": {"logo.svg": f"<svg><!-- {token} --></svg>\n"},
            "lockfile": {"package-lock.json": f'{{"resolved": "https://u:{SECRET}@npm.example/x.tgz"}}\n'},
            "text_named_png": {"fake.png": SECRET_LINE + "\n"},
            "token_in_binary": {"real.png": b"\x89PNG\r\n\x1a\n\x00\xff\xfe\x01" + token.encode() + b"\x00\x9f" * 40},
        }
        for name, changes in cases.items():
            with self.subTest(case=name):
                self.assert_blocked(changes)

    def test_undecodable_content_aborts_unless_known_binary_or_accepted(self) -> None:
        blob = bytes(range(256)) * 20
        self.assert_blocked({"model.bin": blob}, "[UNSCANNED]")
        commit_local(self.local, {"pic.png": b"\x89PNG\r\n\x1a\n" + blob})
        self.assertIn("binary asset", self.ok("push", "--execute"))
        commit_local(self.local, {"model.bin": blob})
        self.write_config(allow_redact_paths=[r"\.bin$"])
        self.ok("push", "--execute")

    def test_empty_patch_for_real_changes_is_an_error_and_keeps_anchor(self) -> None:
        entry = sync_mirror.TreeEntry("100644", tree_map(self.local, "HEAD")["app.py"][1])
        with self.assertRaisesRegex(GitError, "empty patch"):
            sync_mirror._generate_patch(self.local, [sync_mirror.DeltaEntry("M", "app.py", entry, entry)])

        before = self.state()["last_github_commit"]
        push_remote(self.github_bare, "main", {"app.py": "print('remote')\n"})
        real = sync_mirror._filtered_trees
        with mock.patch.object(sync_mirror, "_filtered_trees", side_effect=lambda r, i: (real(r, i)[0],) * 2):
            rc, _, err = call_main(sync_mirror, ["pull", "--apply", "--repo-path", str(self.local)])
        self.assertEqual(rc, 1)
        self.assertIn("empty patch", err)
        self.assertEqual(self.state()["last_github_commit"], before)
        self.assertEqual(self.state()["pending_github_commit"], "")
        self.ok("pull", "--apply")  # the commit is still offered


class TestP04ScansWhatItPushes(DualRemoteCase):
    def test_blocked_secret_cannot_ride_along_after_mark_synced(self) -> None:
        leaked = list(self.lines)
        leaked[4] = SECRET_LINE + "\n"
        commit_local(self.local, {"conf.py": "".join(leaked)})
        self.fail_with("SANITIZATION ABORT", "push", "--execute")

        # The official pull -> commit -> mark-synced flow moves the local anchor past that commit.
        push_remote(self.github_bare, "main", {"other.py": "Y = 1\n"})
        self.ok("pull", "--apply")
        git(self.local, "commit", "-m", "apply remote")
        self.assertIn("still differ from the mirror", self.ok("mark-synced"))

        leaked[29] = "harmless edit\n"
        commit_local(self.local, {"conf.py": "".join(leaked)})
        self.assertNotIn(SECRET, self.fail_with("SANITIZATION ABORT", "push", "--execute"))
        self.assertNotIn(SECRET, self.mirror_text("conf.py"))

        leaked[4] = "API_KEY = os.environ['API_KEY']\n"
        commit_local(self.local, {"conf.py": "".join(leaked)})
        self.ok("push", "--execute")
        self.assertIn("harmless edit", self.mirror_text("conf.py"))

    def test_mirror_tree_equals_filtered_local_tree_after_bidirectional_sync(self) -> None:
        commit_local(self.local, {"local_only.py": "L = 1\n", "tool.sh": ("100644", "#!/bin/sh\necho hi\n")})
        push_remote(self.github_bare, "main", {"remote_only.py": "R = 1\n", "to_delete.txt": None, "run": ("100755", "x\n")})
        self.ok("pull", "--apply")
        git(self.local, "commit", "-m", "apply remote")
        self.ok("mark-synced")
        self.assertIn("[PUSH AVAILABLE]", self.ok("status"))
        self.ok("push", "--execute")
        expected = {p: e for p, e in tree_map(self.local, "HEAD").items() if p != "backend/.env"}
        self.assertEqual(tree_map(self.github_bare, "main"), expected)
        self.assertEqual(expected["tool.sh"][0], "100644")
        self.assertEqual(expected["run"][0], "100755")

    def test_public_content_already_on_the_mirror_is_not_reported_again(self) -> None:
        push_remote(self.github_bare, "main", {"doc.md": "server 10.1.2.3\nsecond\n"})
        self.ok("pull", "--apply")
        git(self.local, "commit", "-m", "apply remote")
        self.ok("mark-synced")
        commit_local(self.local, {"doc.md": "server 10.1.2.3\nsecond edited\n"})
        self.ok("push", "--execute")


class TestP05FixedObjects(DualRemoteCase):
    def _racing_scan(self):
        real = sync_mirror._scan_candidate

        def scan_then_commit(*args, **kwargs):
            real(*args, **kwargs)
            commit_local(self.local, {"app.py": SECRET_LINE + "\n", "late.txt": "late\n"}, "concurrent commit")

        return mock.patch.object(sync_mirror, "_scan_candidate", side_effect=scan_then_commit)

    def test_commit_during_push_is_neither_pushed_nor_recorded(self) -> None:
        scanned = commit_local(self.local, {"app.py": "print('v2')\n"})
        with self._racing_scan():
            rc, out, err = call_main(sync_mirror, ["push", "--execute", "--repo-path", str(self.local)])
        self.assertEqual(rc, 0, out + err)
        self.assertNotEqual(git_out(self.local, "rev-parse", "HEAD"), scanned)
        self.assertEqual(self.mirror_text("app.py"), "print('v2')\n")
        self.assertNotIn("late.txt", tree_map(self.github_bare, "main"))
        self.assertEqual(self.state()["last_gitlab_commit"], scanned)
        self.fail_with("SANITIZATION ABORT", "push", "--execute")

    def test_state_is_reloaded_after_taking_the_lock(self) -> None:
        commit_local(self.local, {"app.py": "print('v2')\n"})
        before = self.mirror_tip()
        real_enter = sync_mirror.RepoLock.__enter__

        def enter_after_other_process(lock):
            state_file = self.local / ".git" / "github-sync-state.json"
            text = state_file.read_text(encoding="utf-8").replace('"pending_github_commit": ""', f'"pending_github_commit": "{before}"')
            state_file.write_text(text, encoding="utf-8")
            return real_enter(lock)

        with mock.patch.object(sync_mirror.RepoLock, "__enter__", enter_after_other_process):
            rc, _, err = call_main(sync_mirror, ["push", "--execute", "--repo-path", str(self.local)])
        self.assertEqual(rc, 1)
        self.assertIn("Unfinished pull pending", err)
        self.assertEqual(self.mirror_tip(), before)

    def test_replaced_objects_are_ignored(self) -> None:
        """`git replace` must not make the scan read something other than what push sends."""
        commit_local(self.local, {"app.py": SECRET_LINE + "\n"})
        clean = git(self.local, "hash-object", "-w", "--stdin", input_bytes=b"clean\n").stdout.decode().strip()
        git(self.local, "replace", tree_map(self.local, "HEAD")["app.py"][1], clean)
        self.fail_with("SANITIZATION ABORT", "push", "--execute", "--force-dirty")


class TestP05InitMirror(DualRemoteCase):
    init_mirror = False

    def test_commit_during_init_is_not_published(self) -> None:
        scanned = git_out(self.local, "rev-parse", "HEAD")
        with TestP05FixedObjects._racing_scan(self):
            rc, out, err = call_main(sync_mirror, ["init-mirror", "--execute", "--repo-path", str(self.local)])
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.mirror_text("app.py"), "print('v1')\n")
        self.assertEqual(self.state()["last_gitlab_commit"], scanned)


if __name__ == "__main__":
    unittest.main()
