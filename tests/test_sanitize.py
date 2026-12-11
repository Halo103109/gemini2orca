"""Unit tests for Gemini2Orca sanitization engine and shared core helpers."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PLUGIN_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from common import (  # noqa: E402
    ConfigError,
    SecurityError,
    ensure_trusted_python,
    load_config,
    parse_github_slug,
    strip_url_credentials,
    validate_branch_name,
    validate_session_id,
    validate_sha,
)
from sanitize import (  # noqa: E402
    assert_sanitized_text,
    compile_path_patterns,
    fingerprint_line,
    is_blocked_path,
    load_allowlist,
    scan_text,
    scan_unified_diff_added_lines,
)


class TestPathBlocking(unittest.TestCase):
    def setUp(self) -> None:
        self.push_pats = compile_path_patterns(for_pull=False)
        self.pull_pats = compile_path_patterns(for_pull=True)

    def test_blocks_root_and_subdir_env_case_insensitively(self) -> None:
        blocked = [
            ".env",
            ".ENV",
            ".env.local",
            ".env.production",
            "backend/.env",
            "services/api/.ENV.staging",
            "certs/server.PEM",
            "keys/private.KEY",
            "secrets/db.txt",
            "app/Secret/token.json",
            "data/secrets/x.txt",
            "backend/wheels/pkg.WHL",
            "ssh/id_rsa",
            "ssh/id_ed25519",
            ".npmrc",
            "config/.pypirc",
            "gcp/credentials.prod.json",
            "infra/prod.tfstate",
        ]
        for p in blocked:
            with self.subTest(path=p):
                self.assertTrue(is_blocked_path(p, self.push_pats), f"Expected blocked: {p}")

    def test_allows_safe_templates_and_source_files(self) -> None:
        allowed = [
            ".env.example",
            "backend/.env.example",
            "frontend/.env.sample",
            "deploy/.env.template",
            "src/env_loader.py",
            "docs/secrets_guide.md",
            "src/key_handler.ts",
        ]
        for p in allowed:
            with self.subTest(path=p):
                self.assertFalse(is_blocked_path(p, self.push_pats), f"Unexpectedly blocked: {p}")

    def test_pull_also_skips_stitch(self) -> None:
        self.assertTrue(is_blocked_path(".stitch/state.json", self.pull_pats))
        self.assertFalse(is_blocked_path(".stitch/state.json", self.push_pats))


class TestTextSanitization(unittest.TestCase):
    def test_detects_chinese_adjacent_and_underscore_secrets(self) -> None:
        cases = [
            ("连接10.1.2.3失败", "private_ipv4"),
            ("内网172.16.0.9端口异常", "private_ipv4"),
            ("测试机192.168.10.22连不上", "private_ipv4"),
            ("cgnat 100.64.5.6", "private_ipv4"),
            ("ipv6 fd12:3456:789a::1", "private_ipv6"),
            ("_DB_PASSWORD=SuperRealPass123", "credential_assignment"),
            ('{"api_key": "prod_real_value_9988"}', "credential_assignment"),
            ("secret_key: yaml_real_secret_7766", "credential_assignment"),
            ("Authorization: Bearer realTokenValue1234567890", "bearer_header"),
            ("https://alice:myRealPass99@internal.example/repo.git", "url_credentials"),
            ("git@192.168.1.50:team/repo.git", "private_ssh_url"),
            ("ssh://git@10.0.0.5:22/team/repo.git", "private_ssh_url"),
            ("-----BEGIN OPENSSH PRIVATE KEY-----", "private_key_block"),
            ("token=" + "ghp_" + "A" * 24, "vendor_token"),
            ("key=" + "sk-proj-" + "B" * 20, "vendor_token"),
            ("google=" + "AIza" + "C" * 32, "vendor_token"),
            ("aws=" + "AKIA" + "0123456789ABCDEF", "vendor_token"),
        ]
        for sample, expected_rule in cases:
            with self.subTest(sample=sample):
                findings = scan_text(sample, "test")
                rule_ids = {f.rule_id for f in findings}
                self.assertIn(expected_rule, rule_ids, f"Missed {expected_rule} in {sample!r}; got {rule_ids}")

    def test_error_never_echoes_secret_plaintext(self) -> None:
        raw_secret = "SuperUltraSecretValue987654"
        with self.assertRaises(SecurityError) as ctx:
            assert_sanitized_text(f"DB_PASSWORD={raw_secret}", "Body")
        err_msg = str(ctx.exception)
        self.assertNotIn(raw_secret, err_msg)
        self.assertIn("credential_assignment", err_msg)
        self.assertIn("*** (len=", err_msg)

    def test_avoids_false_positives_in_code_diffs_and_versions(self) -> None:
        safe_diff = "\n".join([
            "@@ -1,0 +1,8 @@",
            "+# version 10.0.0.1 and v10.1.2.3 release notes",
            "+password = os.getenv('DB_PASSWORD')",
            "+api_key: string = ''",
            "+secret_key = settings.secret_key",
            '+API_KEY = "changeme"',
            '+DB_PASSWORD = "placeholder_value"',
            "+req_pass = request.password",
        ])
        findings = scan_unified_diff_added_lines("src/config.py", safe_diff)
        self.assertEqual(findings, [])

    def test_catches_real_secret_in_code_diff_and_ignores_removed_lines(self) -> None:
        diff_removed_only = "\n".join([
            "@@ -1,1 +1,1 @@",
            '-API_KEY = "prod_real_secret_987654"',
            '+API_KEY = os.getenv("API_KEY")',
        ])
        self.assertEqual(scan_unified_diff_added_lines("src/app.py", diff_removed_only), [])

        diff_added = "\n".join([
            "@@ -1,0 +1,1 @@",
            '+API_KEY = "prod_real_secret_987654"',
        ])
        findings = scan_unified_diff_added_lines("src/app.py", diff_added)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].rule_id, "credential_assignment")

    def test_scoped_allowlist_and_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            gd = Path(td)
            line = "host = 192.168.1.10"
            fp = fingerprint_line(line)
            (gd / "gemini2orca-allowlist.json").write_text(
                json.dumps([
                    {
                        "rule_id": "private_ipv4",
                        "path": "docs/example.md",
                        "fingerprint": fp,
                        "reason": "RFC1918 documentation example",
                    }
                ]),
                encoding="utf-8",
            )
            allow = load_allowlist(gd)
            self.assertEqual(scan_text(line, "docs/example.md", allowlist=allow), [])
            # Different path or different line must STILL be blocked
            self.assertTrue(scan_text(line, "src/real.py", allowlist=allow))
            self.assertTrue(scan_text("host = 192.168.1.11", "docs/example.md", allowlist=allow))

            # Malformed allowlist must fail closed
            (gd / "gemini2orca-allowlist.json").write_text("{bad json", encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_allowlist(gd)


class TestCommonHelpers(unittest.TestCase):
    def test_fail_closed_config_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            gd = Path(td)
            (gd / "gemini2orca.local.json").write_text("{not valid json", encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(gd)

            (gd / "gemini2orca.local.json").write_text(
                json.dumps({"extra_redact_patterns": ["[unclosed"]}),
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                load_config(gd)

    def test_url_masking_and_github_slug_parsing(self) -> None:
        self.assertEqual(
            strip_url_credentials("https://user:ghp_secret123@github.com/org/repo.git"),
            "https://***@github.com/org/repo.git",
        )
        self.assertEqual(parse_github_slug("https://github.com/Org/Repo.git/"), "Org/Repo")
        self.assertEqual(parse_github_slug("ssh://git@github.com:22/Org/Repo.git"), "Org/Repo")
        self.assertEqual(parse_github_slug("git@github.com:Org/Repo.git"), "Org/Repo")
        self.assertEqual(parse_github_slug("ssh://git@gitlab.internal:22/Org/Repo.git"), "")

    def test_validators(self) -> None:
        self.assertEqual(validate_branch_name("feat/fix-123"), "feat/fix-123")
        with self.assertRaises(ConfigError):
            validate_branch_name("--bad-flag")
        with self.assertRaises(ConfigError):
            validate_branch_name("a..b")
        self.assertEqual(validate_sha("ABCDEF123456"), "abcdef123456")
        with self.assertRaises(ConfigError):
            validate_sha("not-a-sha")
        self.assertEqual(validate_session_id("orca_session_id:3540ecf3-47c3-4876-b825-81bf5d6b3595"), "orca_session_id:3540ecf3-47c3-4876-b825-81bf5d6b3595")
        with self.assertRaises(ConfigError):
            validate_session_id("-inject")

    def test_ensure_trusted_python_blocks_repo_venv(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td).resolve()
            fake_venv_py = repo / ".venv" / "Scripts" / "python.exe"
            with mock.patch.object(sys, "executable", str(fake_venv_py)):
                with self.assertRaises(SecurityError):
                    ensure_trusted_python(repo)
            # Host python outside repo is trusted
            ensure_trusted_python(repo)


if __name__ == "__main__":
    unittest.main()
