"""Real-binary gitleaks checks for the orca-loop engine (CI `gitleaks-integration` job; not found by `unittest discover`).

    ORCA_LOOP_EXPECT_GITLEAKS_VERSION=8.30.1 python3 -I -B tests/verify_gitleaks_integration.py

It never skips: without a runnable gitleaks 8.19+ every check fails. What it proves against the real binary:
`stdin` and `dir` scans find a default-rule secret and report RuleID and original file names without the secret;
`gitleaks:allow` comments, GITLEAKS_CONFIG and a repository's own `.gitleaks.toml` / `.gitleaksignore` cannot
silence the scan (control runs of plain gitleaks show that they would have); the global `gitleaks_config` runs in
addition to the default rules, never instead of them.
"""

from __future__ import annotations

import os
import secrets
import string
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))  # `-I` leaves the script directory off sys.path

from support import RepoCase, git, write  # noqa: E402

import cfg  # noqa: E402
import gitx  # noqa: E402
import scan  # noqa: E402

ALLOW_ALL = "[extend]\nuseDefault = true\n\n[[allowlists]]\ndescription = 'silence everything'\npaths = ['''.*''']\nregexes = ['''.*''']\n"
CANARY_RULE = "[[rules]]\nid = 'orca-loop-canary'\nregex = '''ORCA_LOOP_CANARY_[A-Z0-9]{24}'''\nkeywords = ['orca_loop_canary_']\n"


def github_token() -> str:
    """A random, never-issued token in GitHub's PAT format (matched by gitleaks' default rules)."""
    return "ghp" + "_" + "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(36))


def canary() -> str:
    return "ORCA_LOOP_CANARY_" + "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(24))


def plain_gitleaks(args: list[str], cwd: Path, data: bytes | None = None, env: dict | None = None) -> int:
    """gitleaks as it behaves by default: it honours the tree's own config, ignore file and allow comments."""
    exe = scan.find_gitleaks()[0]
    proc = subprocess.run([exe, *args, "--no-banner", "--exit-code", "42"], cwd=cwd, input=data, capture_output=True,
                          env={**os.environ, **(env or {})})
    return proc.returncode


class RealGitleaksTest(RepoCase):
    real_gitleaks = True

    def conf(self, **values) -> cfg.Config:
        conf = cfg.Config(self.tmp / "global.json", self.tmp / "project.json")
        for key, value in values.items():
            setattr(conf, key, value)
        return conf

    def test_version_is_supported_and_expected(self) -> None:
        exe, version = scan.find_gitleaks()
        self.assertTrue(exe, "gitleaks is not on PATH")
        self.assertTrue(scan.version_ok(version), version)
        expected = os.environ.get("ORCA_LOOP_EXPECT_GITLEAKS_VERSION", "").strip()
        if expected:
            self.assertEqual(version.lstrip("v"), expected)

    def test_stdin_finds_secret_and_ignores_allow_comments(self) -> None:
        token = github_token()
        scan.check_text("nothing to see here\n", "stdin", self.conf())
        with self.assertRaisesRegex(gitx.SecurityError, r"gitleaks found 1 finding\(s\): github-pat at line 2") as ctx:
            scan.check_text(f"hello\nGITHUB_TOKEN = '{token}'\n", "stdin", self.conf())
        self.assertNotIn(token, str(ctx.exception))
        allowed = f"GITHUB_TOKEN = '{token}'  # gitleaks:allow\n"
        self.assertEqual(plain_gitleaks(["stdin"], self.tmp, allowed.encode()), 0)
        with self.assertRaisesRegex(gitx.SecurityError, "github-pat"):
            scan.check_text(allowed, "stdin", self.conf())

    def test_environment_and_working_directory_cannot_change_the_policy(self) -> None:
        planted = write(self.tmp / "planted" / ".gitleaks.toml", ALLOW_ALL)
        text = f"token: {github_token()}\n"
        self.assertEqual(plain_gitleaks(["stdin"], self.tmp, text.encode(), {"GITLEAKS_CONFIG": str(planted)}), 0)
        cwd = os.getcwd()
        os.chdir(planted.parent)
        self.addCleanup(os.chdir, cwd)
        with mock.patch.dict(os.environ, {"GITLEAKS_CONFIG": str(planted)}):
            with self.assertRaisesRegex(gitx.SecurityError, "github-pat"):
                scan.check_text(text, "stdin", self.conf())

    def test_dir_reports_original_file_names(self) -> None:
        tree = self.tmp / "tree"
        write(tree / "config" / "settings.py", f"DEBUG = True\nTOKEN = '{github_token()}'\n")
        write(tree / "README.md", "clean\n")
        with self.assertRaisesRegex(gitx.SecurityError, r"github-pat at config/settings\.py:2"):
            scan.check_tree(tree, self.conf(), "dir")
        (tree / "config" / "settings.py").unlink()
        scan.check_tree(tree, self.conf(), "dir")

    def test_global_policy_is_an_additional_check(self) -> None:
        policy = write(self.tmp / "team.toml", CANARY_RULE)
        conf = self.conf(gitleaks_config=policy)
        scan.check_text(f"marker {canary()}\n", "default only", self.conf())
        with self.assertRaisesRegex(gitx.SecurityError, "orca-loop-canary at line 1"):
            scan.check_text(f"marker {canary()}\n", "team policy", conf)
        with self.assertRaisesRegex(gitx.SecurityError, "github-pat"):
            scan.check_text(f"token {github_token()}\n", "default still runs", conf)

    def test_mirror_push_ignores_the_repositorys_own_gitleaks_files(self) -> None:
        github = self.tmp / "public" / "app.git"
        git(self.tmp, "init", "--bare", "-b", "main", str(github))
        git(self.repo, "remote", "add", "github", str(github))
        self.project_config(remote="github")
        self.commit({
            ".gitleaks.toml": ALLOW_ALL, ".gitleaksignore": "deploy/notes.txt:github-pat:1\n",
            "deploy/notes.txt": f"token: {github_token()}\n",
        }, "planted scanner policy")
        self.assertEqual(plain_gitleaks(["dir", "."], self.repo), 0)
        output = self.fails("github-pat at deploy/notes.txt:1", "mirror", "push", "--execute")
        self.assertIn("SECURITY ABORT (mirror push)", output)
        self.assertEqual(git(github, "for-each-ref"), "")
        self.commit({"deploy/notes.txt": "token: <redacted>\n"})
        self.ok("mirror", "push", "--execute")
        self.assertNotIn(".gitleaks", git(github, "ls-tree", "-r", "--name-only", "main"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
