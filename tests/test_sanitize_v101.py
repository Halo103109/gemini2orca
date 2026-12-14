"""Regression tests for the v1.0.1 findings in sanitize.py and common.py.

Token-shaped samples are assembled at runtime: no literal in this file looks like a credential.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fixtures import SCRIPTS_DIR, SECRET, SECRET_LINE, git, init_repo

import common
import sanitize
from common import ConfigError, Gemini2OrcaError, RunResult, SecurityError
from sanitize import (
    build_text_rules,
    compile_path_patterns,
    custom_rule_id,
    fingerprint_line,
    is_blocked_path,
    is_high_risk_preview_path,
    redact_for_display,
    run_required_gitleaks,
    scan_blob_change,
    scan_blob_content,
    scan_text,
    scan_unified_diff_added_lines,
)

ALNUM = "aB3dE5gH7jK9mN1pQ3sT5vW7xY9zA1cD3"


def rules_of(findings) -> set[str]:
    return {f.rule_id for f in findings}


class TestPathRules(unittest.TestCase):
    """P1-11: path coverage."""

    push = compile_path_patterns()
    pull = compile_path_patterns(for_pull=True)

    def test_blocked(self) -> None:
        for path in (
            "prod.env", "deploy/staging.env", "config/app.env.bak", ".envrc", ".env.d/prod", ".env_backup",
            "server.key.bak", "certs/site.pem.old", "keys/a.ppk", "android/release.keystore", "java/app.jks",
            "infra/prod.tfvars", "infra/prod.auto.tfvars.json", "infra/terraform.tfstate.backup",
            "home/.netrc", ".git-credentials", ".aws/credentials", ".docker/config.json", ".npmrc.bak",
            "credentials.json", "credential.json", "gcp/service-account.json", "service_account_prod.json",
            "ssh/id_ecdsa", "ssh/id_rsa.pub", "a\\b\\.env",
            # names that Windows and macOS resolve to a protected file
            ".env.", ".env ", ".e\u200bnv", "\uff0eenv", "SECRETS/x",
        ):  # fmt: skip
            with self.subTest(path=path):
                self.assertTrue(is_blocked_path(path, self.push))
                self.assertTrue(is_blocked_path(path, self.pull))

    def test_allowed(self) -> None:
        for path in (
            ".env.example", "example.env", "a/sample.env", "docs/template.env", "src/environment.py", "env/readme.md",
            "src/keyboard.ts", "public.keys.md", "docs/credentials.md", "src/secretary.py", "tfvars/readme.md",
            "i18n/zh/密钥说明.md",
        ):  # fmt: skip
            with self.subTest(path=path):
                self.assertFalse(is_blocked_path(path, self.push))

    def test_submodule_config_is_only_blocked_outwards(self) -> None:
        self.assertTrue(is_blocked_path(".gitmodules", self.push))
        self.assertFalse(is_blocked_path(".gitmodules", self.pull))

    def test_high_risk_list(self) -> None:
        for path in (
            ".husky/pre-commit", ".githooks/x", "conftest.py", "tests/conftest.py", "AGENTS.md", "sub/AGENTS.md",
            "CLAUDE.md", ".agents/rules.md", ".claude/settings.json", ".gitattributes", ".gitlab-ci.yml",
            "requirements.txt", "requirements-dev.txt", "build.sh", "run.py", "Makefile", "package.json",
            ".github/workflows/x.yml", "scripts/a.txt", "db/migrations/1.sql", ".vscode/tasks.json",
        ):  # fmt: skip
            with self.subTest(path=path):
                self.assertTrue(is_high_risk_preview_path(path))
        for path in ("src/app.py", "docs/guide.md", "src/descriptions/x.ts"):
            self.assertFalse(is_high_risk_preview_path(path), path)


class TestTextRules(unittest.TestCase):
    """P1-11: text coverage."""

    def test_detected_in_text_and_blobs(self) -> None:
        samples = {
            "vendor_token": [
                "github_" + "pat_" + ALNUM,
                "glpat" + "-" + ALNUM[:20],
                "gldt" + "-" + ALNUM[:20],
                "sk_" + "live_" + ALNUM[:24],
                "npm" + "_" + ALNUM,
                "hf" + "_" + ALNUM,
                "xapp" + "-1-" + ALNUM,
                "xoxe" + "-" + ALNUM,
                "ASIA" + "ABCDEFGH" + "01234567",
                "https://hooks." + "slack.com/services/" + "T000/B000/" + ALNUM,
                "eyJ" + ALNUM + ".eyJ" + ALNUM + "." + ALNUM,
                "密钥" + "ghp" + "_" + ALNUM + "已泄露",
            ],
            "credential_assignment": [
                f'apiKey: "{SECRET}"',
                f'"clientSecret": "{SECRET}"',
                f"client-secret = '{SECRET}'",
                f"AWS_SECRET_ACCESS_KEY={SECRET}",
                f"export DB_PASSWORD={SECRET}",
                f"密码PASSWORD={SECRET}",
                f"PASSWORD\uff1d{SECRET}",  # full-width '='
                f"password\uff1a {SECRET}",  # full-width ':'
                f"PASS\u200bWORD={SECRET}",  # zero-width space
            ],
            "url_credentials": [
                "redis://" + ":" + SECRET + "@cache/0",
                "数据库postgres://" + "app:" + SECRET + "@db/x",
            ],
            "private_ipv4": ["地址10.1.2.3。", "at 192.168.1.5.", "169.254.169.254", "10.0.0.8:8080/x", "\uff11\uff10.1.2.3"],
            "private_key_block": ["-----BEGIN " + "RSA PRIVATE KEY-----", "PuTTY-User-Key-File" + "-3: ssh-rsa"],
            "private_ssh_url": ["git@" + "git.corp.internal:team/x.git"],
        }
        for rule, lines in samples.items():
            for line in lines:
                with self.subTest(rule=rule, line=line):
                    self.assertIn(rule, rules_of(scan_text(line, "body")))
                    self.assertIn(rule, rules_of(scan_blob_content("conf.txt", line.encode("utf-8"))))

    def test_ordinary_source_is_not_flagged(self) -> None:
        source = "\n".join([
            "password = get_password()",
            "api_key = config.api_key",
            "secretKey: string",
            "const accessToken = token;",
            "password: str",
            'API_KEY = "${API_KEY}"',
            'password = "changeme"',
            "version 10.0.0.1",
            "1.10.1.2.3",
            "risk-management-and-planning",
            "task-" + "a" * 30,
        ])
        self.assertEqual(scan_blob_content("src/a.ts", source.encode()), [])

    def test_long_lines_stay_linear(self) -> None:
        blob = ("A_" * 100_000 + "\n" + "a.b-" * 50_000 + "\n" + "x://" * 50_000).encode()
        started = time.monotonic()
        scan_blob_content("min.js", blob)
        self.assertLess(time.monotonic() - started, 30)

    def test_allowlist_is_not_bypassed_by_second_finding(self) -> None:
        line = "host = 10.1.2.3"
        allow = {("private_ipv4", "a.txt", fingerprint_line(line))}
        self.assertEqual(scan_blob_change("a.txt", line.encode(), allowlist=allow), [])
        self.assertTrue(scan_blob_change("a.txt", f"{line} {SECRET_LINE}".encode(), allowlist=allow))

    def test_custom_rule_ids_survive_reordering(self) -> None:
        first = [r.rule_id for r in build_text_rules(["alpha", "beta"])][-2:]
        second = [r.rule_id for r in build_text_rules(["beta", "alpha"])][-2:]
        self.assertEqual(first, second[::-1])
        self.assertEqual(first[0], custom_rule_id("alpha"))


class TestBlobScan(unittest.TestCase):
    """P0-3: content is scanned regardless of encoding, separators or file type."""

    def test_unusual_line_separators_do_not_hide_secrets(self) -> None:
        for sep in ("\r", "\x0b", "\x0c", "\x1c", "\x85", "\u2028", "\u2029"):
            with self.subTest(sep=repr(sep)):
                blob = f"harmless{sep}{SECRET_LINE}\n".encode("utf-8")
                self.assertIn("credential_assignment", rules_of(scan_blob_change("a.txt", blob, b"harmless\n")))

    def test_encodings(self) -> None:
        for enc in ("utf-8-sig", "utf-16", "utf-16-le", "utf-16-be", "utf-32", "utf-32-le", "gb18030"):
            with self.subTest(encoding=enc):
                blob = f"# 配置说明\n{SECRET_LINE}\n".encode(enc)
                self.assertIn("credential_assignment", rules_of(scan_blob_content("a.txt", blob)))

    def test_undecodable_content_is_reported_unless_known_binary(self) -> None:
        noise = bytes(range(256)) * 8
        finding = scan_blob_content("data.dat", noise)
        self.assertEqual(rules_of(finding), {"unscanned_content"})
        self.assertIn("[UNSCANNED]", finding[0].masked_preview)
        opaque: list[str] = []
        self.assertEqual(scan_blob_change("logo.png", noise, opaque_paths=opaque), [])
        self.assertEqual(opaque, ["logo.png"])
        token = b"\x00" + ("ghp" + "_" + ALNUM + "xy").encode() + b"\x00"
        self.assertEqual(rules_of(scan_blob_content("logo.png", noise + token)), {"embedded_binary_secret"})

    def test_svg_and_lock_files_get_high_signal_rules(self) -> None:
        token = "ghp" + "_" + ALNUM
        for path in ("a.svg", "package-lock.json", "yarn.lock", "go.sum"):
            with self.subTest(path=path):
                self.assertEqual(rules_of(scan_blob_content(path, f"x {token}\n".encode())), {"vendor_token"})
        self.assertEqual(scan_blob_content("a.svg", b'<path d="M10.1.2.3.4 5 6 7 8.9 10 11 12 13"/>\n'), [])

    def test_only_new_lines_are_reported(self) -> None:
        old = f"{SECRET_LINE}\na\n".encode()
        self.assertEqual(scan_blob_change("a.py", old + b"b\n", old), [])
        self.assertTrue(scan_blob_change("a.py", old, b"a\n"))


class TestHunkTracking(unittest.TestCase):
    """P0-3: `+++` inside a hunk is content, not a file header."""

    def test_added_line_starting_with_plus_plus(self) -> None:
        diff = f"--- a/x\n+++ b/x\n@@ -0,0 +1,2 @@\n+ok\n+++ {SECRET_LINE}\n"
        findings = scan_unified_diff_added_lines("x.txt", diff)
        self.assertEqual([(f.rule_id, f.line_no) for f in findings], [("credential_assignment", 2)])

    def test_headers_between_hunks_are_not_content(self) -> None:
        diff = (
            "--- a/x\n+++ b/10.1.2.3\n@@ -1 +1 @@\n-a\n+b\n\\ No newline at end of file\n"
            f"--- a/y\n+++ b/10.1.2.3\n@@ -5,2 +7,3 @@ ctx\n c\n+{SECRET_LINE}\n d\n"
        )
        self.assertEqual([f.line_no for f in scan_unified_diff_added_lines("x.txt", diff)], [8])


class TestGitleaks(unittest.TestCase):
    """P1-5: enabled means enforced."""

    def _run(self, version: str, result: RunResult) -> list[list[str]]:
        calls: list[list[str]] = []

        def fake(argv, **_kwargs):
            calls.append(argv)
            return RunResult(0, version, "") if argv[1] == "version" else result

        with mock.patch.object(sanitize.shutil, "which", return_value="/bin/gitleaks"), mock.patch.object(
            sanitize, "run_cmd", side_effect=fake
        ):
            run_required_gitleaks(Path("tree"))
        return calls

    def test_outcomes(self) -> None:
        tree = os.path.abspath("tree")  # the scan runs in a private directory, so the target is absolute
        self.assertEqual(self._run("8.21.2", RunResult(0, "", ""))[-1][1:3], ["dir", tree])
        self.assertEqual(self._run("8.18.4", RunResult(0, "", ""))[-1][1:5], ["detect", "--no-git", "--source", tree])
        with self.assertRaisesRegex(SecurityError, "detected potential secret"):
            self._run("8.21.2", RunResult(42, "", ""))
        for code in (1, 2, 126):
            with self.assertRaisesRegex(SecurityError, "scan itself failed"):
                self._run("8.21.2", RunResult(code, "", "bad config"))

    def test_missing_binary_aborts(self) -> None:
        with mock.patch.object(sanitize.shutil, "which", return_value=None):
            with self.assertRaisesRegex(SecurityError, "not installed"):
                run_required_gitleaks(Path("tree"))


class TestConfig(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.file = self.dir / "gemini2orca.local.json"

    def test_invalid_values_fail_closed(self) -> None:
        for bad in (
            {"enable_gitleaks": "true"}, {"enable_gitleaks": 1}, {"enable_gitleaks": ""}, {"watch_paths": {"x": "("}},
            {"watch_paths": {"x": 1}}, {"orca_env": ["x"]}, {"verify": {"build": ["x"]}}, {"extra_blocked_paths": "x"},
        ):  # fmt: skip
            with self.subTest(config=bad):
                self.file.write_text(json.dumps(bad), encoding="utf-8")
                with self.assertRaisesRegex(ConfigError, "FAIL-CLOSED"):
                    common.load_config(self.dir)

    def test_null_inherits_the_global_setting(self) -> None:
        with tempfile.TemporaryDirectory() as home, mock.patch.object(common.Path, "home", return_value=Path(home)):
            global_file = Path(home) / ".gemini" / "config" / "gemini2orca.local.json"
            global_file.parent.mkdir(parents=True)
            global_file.write_text('{"enable_gitleaks": true}', encoding="utf-8")
            self.file.write_text('{"enable_gitleaks": null}', encoding="utf-8")
            self.assertIs(common.load_config(self.dir).merged["enable_gitleaks"], True)

    def test_bom_and_encoding_errors(self) -> None:
        self.file.write_bytes(b"\xef\xbb\xbf" + b'{"enable_gitleaks": true}')
        self.assertIs(common.load_config(self.dir).merged["enable_gitleaks"], True)
        self.file.write_bytes(b'{"orca_env": "\xff"}')
        with self.assertRaises(ConfigError):
            common.load_config(self.dir)


class TestTrustedPython(unittest.TestCase):
    """P1-10: a POSIX venv interpreter is a symlink to the host Python."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name).resolve() / "repo"
        init_repo(self.repo)
        git(self.repo, "commit", "--allow-empty", "-m", "x")

    def test_real_venv_is_refused(self) -> None:
        subprocess.run([sys.executable, "-I", "-m", "venv", "--without-pip", str(self.repo / ".venv")], check=True)
        bin_dir = self.repo / ".venv" / ("Scripts" if os.name == "nt" else "bin")
        python = next(p for p in (bin_dir / "python.exe", bin_dir / "python") if p.exists())
        for script in ("sync_mirror.py", "orca_handoff.py"):
            res = subprocess.run(
                [str(python), "-I", "-B", str(SCRIPTS_DIR / script), "status", "--repo-path", str(self.repo)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                stdin=subprocess.DEVNULL,
            )
            self.assertEqual(res.returncode, 1, res.stdout)
            self.assertIn("SECURITY ABORT", res.stderr)

    def test_each_signal_is_enough(self) -> None:
        inside = str(self.repo / ".venv" / "bin" / "python")
        for name in ("executable", "prefix", "exec_prefix"):
            with self.subTest(attribute=name), mock.patch.object(sys, name, inside):
                with self.assertRaises(SecurityError):
                    common.ensure_trusted_python(self.repo)
        common.ensure_trusted_python(self.repo)


class TestDiagnostics(unittest.TestCase):
    """P2-1 / P2-4: nothing sensitive or terminal-active is printed, and no raw traceback escapes."""

    def test_urls(self) -> None:
        url = "https://user:" + SECRET + "@host.example/x.git?private_token=" + SECRET + "#access_token=" + SECRET
        for text in (common.strip_url_credentials(url), common.redact_diagnostics(f"fatal: '{url}' failed")):
            self.assertNotIn(SECRET, text)
            self.assertIn("host.example/x.git", text)

    def test_display_redaction_and_escaping(self) -> None:
        shown = redact_for_display(f"run --env API_KEY={SECRET} \x1b[31mred\u202e")
        self.assertNotIn(SECRET, shown)
        self.assertNotIn("\x1b", shown)
        self.assertNotIn("\u202e", shown)

    def test_remote_identity(self) -> None:
        same = {
            common.remote_identity(u)
            for u in (
                "https://github.com/Acme/App.git", "https://x@github.com/acme/app", "git@github.com:acme/app.git",
                "ssh://git@github.com:22/acme/app.git/",
            )  # fmt: skip
        }
        self.assertEqual(len(same), 1)
        self.assertNotIn(common.remote_identity("git@github.com:acme/other.git"), same)
        self.assertNotIn(common.remote_identity("git@gitlab.example:acme/app.git"), same)

    def test_command_failures_become_friendly_errors(self) -> None:
        with self.assertRaises(Gemini2OrcaError):
            common.run_cmd(["g2o-no-such-binary"])
        with self.assertRaisesRegex(Gemini2OrcaError, "(?i)timed out|timeout"):
            common.run_cmd([sys.executable, "-I", "-c", "import time; time.sleep(30)"], timeout=0.5)
        for bad in ("0", "-1", "abc"):
            with mock.patch.dict(os.environ, GEMINI2ORCA_CMD_TIMEOUT=bad), self.assertRaises(ConfigError):
                common.run_cmd([sys.executable, "-I", "-c", "pass"])

    def test_children_never_wait_for_stdin(self) -> None:
        res = common.run_cmd([sys.executable, "-I", "-c", "import sys; print(repr(sys.stdin.read()))"], timeout=30)
        self.assertEqual(res.stdout.strip(), "''")


class TestValidators(unittest.TestCase):
    def test_full_sha(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "r"
            init_repo(repo)
            git(repo, "commit", "--allow-empty", "-m", "x")
            head = common.get_head_sha(repo)
            self.assertEqual(common.resolve_full_sha(head[:10], repo), head)
            self.assertEqual(common.resolve_full_sha("A" * 40, repo), "a" * 40)
            for bad in ("deadbeef00", "HEAD", "main", "-x"):
                with self.assertRaises(ConfigError):
                    common.resolve_full_sha(bad, repo)

    def test_cli_values(self) -> None:
        self.assertEqual(common.validate_cli_value("orca-fix", "label"), "orca-fix")
        for bad in ("--web", "-x", "a\nb", "a\x00b", "x" * 500):
            with self.assertRaises(ConfigError):
                common.validate_cli_value(bad, "label")

    def test_orca_cli_is_found_in_the_user_config_directory(self) -> None:
        if os.name == "nt":
            return  # POSIX install location
        with tempfile.TemporaryDirectory() as home:
            exe = Path(home) / ".config" / "orca" / "cli" / "bin" / "orca"
            exe.parent.mkdir(parents=True)
            exe.write_text("#!/bin/sh\n", encoding="utf-8")
            exe.chmod(0o755)
            with mock.patch.dict(os.environ, HOME=home, ORCA_EXE=""), mock.patch.object(common.shutil, "which", return_value=None):
                self.assertEqual(common.resolve_orca_exe(), str(exe))


if __name__ == "__main__":
    unittest.main()
