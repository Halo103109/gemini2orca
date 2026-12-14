"""v2 scan: blocked and high-risk paths, private-network checks and the controlled gitleaks runner."""

from __future__ import annotations

import contextlib
import io
import os
import re
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from support import CANARY, RepoCase, write

import cfg
import gitx
import scan
from gitx import SecurityError


def config(**values) -> cfg.Config:
    conf = cfg.Config(Path("global.json"), Path("project.json"))
    for key, value in values.items():
        setattr(conf, key, value)
    return conf


class PathRulesTest(unittest.TestCase):
    def test_blocked_paths_case_insensitive_at_any_depth(self) -> None:
        blocked = (
            ".env", ".ENV.local", "app/.env.production", "prod.env", ".env/x", "secrets/a.txt", "deep/Secret/b",
            "certs/server.pem", "k.KEY", "a.p12", "b.pfx", "infra/prod.tfvars", "home/id_rsa", "id_ed25519",
            ".npmrc", "x/.pypirc", ".git-credentials", ".gitmodules", "credentials.json", "gcp/Credentials-prod.json",
            ".gitleaks.toml", "sub/.gitleaksignore", ".env.", "secrets\\win.txt",
        )
        allowed = (".env.example", "cfg/.env.sample", ".env.template", "envoy.yaml", "docs/secretary.md", "keys.py",
                   "id_rsa.pub", "my_credentials.md", "README.md")
        for path in blocked:
            self.assertTrue(scan.is_blocked_path(path), path)
        for path in allowed:
            self.assertFalse(scan.is_blocked_path(path), path)

    def test_project_patterns_only_tighten(self) -> None:
        extra = [re.compile(r"(^|/)internal/", re.IGNORECASE)]
        self.assertTrue(scan.is_blocked_path("src/Internal/x.py", extra))
        self.assertTrue(scan.is_blocked_path(".env", extra))

    def test_high_risk_paths(self) -> None:
        for path in ("scripts/run.sh", "Makefile", "Dockerfile.dev", "package.json", "pyproject.toml",
                     "requirements-dev.txt", "tests/conftest.py", ".husky/pre-commit", ".githooks/x", ".gitattributes",
                     "AGENTS.md", "skills/a/SKILL.md", ".github/workflows/ci.yml", "db/migrations/001.sql"):
            self.assertTrue(scan.is_high_risk(path), path)
        for path in ("src/app.py", "docs/scripts.md", "README.md"):
            self.assertFalse(scan.is_high_risk(path), path)


class NetworkCheckTest(unittest.TestCase):
    def rules(self, text: str) -> list[str]:
        return [hit.split(" at ")[0] for hit in scan.network_findings(text)]

    def test_private_ranges_are_found(self) -> None:
        for text, rule in (
            ("db at 10.1.2.3", "private-ipv4"), ("172.31.255.1:5432", "private-ipv4"), ("(192.168.0.10)", "private-ipv4"),
            ("cgnat 100.64.0.1", "private-ipv4"), ("link 169.254.10.10.", "private-ipv4"), ("net 10.0.0.0/8", "private-ipv4"),
            ("ula fd12:3456::1", "private-ipv6"), ("http://[fe80::1]:8080/", "private-ipv6"),
            ("mapped ::ffff:192.168.1.1", "private-ipv6"), ("https://bob:hunter2@git.example.com/x", "url-credentials"),
            ("ssh git@build.corp:team/app.git", "intranet-host"), ("api.internal", "intranet-host"), ("nas.lan", "intranet-host"),
        ):
            self.assertIn(rule, self.rules(text), text)

    def test_public_addresses_versions_and_file_names_pass(self) -> None:
        for text in ("dns 8.8.8.8", "release v10.1.2.3", "version 1.2.3.4.5", "100.128.0.1", "2001:4860::8888",
                     "std::vector<int> a::b", "edit gemini2orca.local.json", "https://github.com/acme/app", "12:30:45",
                     "ssh://git@github.com/acme/app.git"):
            self.assertEqual(self.rules(text), [], text)

    def test_lines_and_extra_patterns_are_reported_without_values(self) -> None:
        hits = scan.network_findings("ok\nticket PROJ-1234\n", [re.compile(r"PROJ-\d+")])
        self.assertEqual(hits, ["extra_redact_patterns[0] at line 2"])


class GitleaksRunnerTest(RepoCase):
    def test_controlled_invocation(self) -> None:
        seen = {}

        def record(argv, data, cwd):
            seen.update(argv=argv, data=data, cwd=cwd, files=os.listdir(cwd), env=scan._env())
            seen["config"] = Path(argv[argv.index("--config") + 1]).read_text(encoding="utf-8")
            seen["ignore"] = Path(argv[argv.index("--gitleaks-ignore-path") + 1]).read_text(encoding="utf-8")
            return self.gitleaks.run(argv, data, cwd)

        with mock.patch.object(scan, "_run_gitleaks", record), mock.patch.dict(os.environ, {"GITLEAKS_CONFIG": "/x.toml"}):
            scan.check_text("harmless", "test", config())
        argv = seen["argv"]
        self.assertEqual(argv[:2], ["/fake/gitleaks", "stdin"])
        for flag in ("--ignore-gitleaks-allow", "--redact", "--no-banner"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--exit-code") + 1], "42")
        self.assertEqual(argv[argv.index("--report-format") + 1], "json")
        self.assertEqual((seen["config"], seen["ignore"], seen["data"]), ("[extend]\nuseDefault = true\n", "", b"harmless"))
        self.assertNotIn("GITLEAKS_CONFIG", seen["env"])
        self.assertNotIn(str(self.repo), seen["cwd"])
        self.assertFalse(os.path.exists(seen["cwd"]))

    def test_finding_reports_rule_and_line_but_not_the_secret(self) -> None:
        with self.assertRaises(SecurityError) as ctx:
            scan.check_text(f"token {CANARY}", "dispatch", config())
        self.assertIn("SECURITY ABORT (dispatch): gitleaks found 1 finding(s): fake-canary at line 1", str(ctx.exception))
        self.assertNotIn(CANARY, str(ctx.exception))

    def test_network_findings_fail_before_gitleaks(self) -> None:
        with self.assertRaisesRegex(SecurityError, "private-ipv4 at line 2"):
            scan.check_text("fine\nserver 10.9.8.7\n", "reply", config())
        self.assertEqual(self.gitleaks.calls, [])

    def test_missing_old_or_failing_gitleaks_fails_closed(self) -> None:
        self.gitleaks.version = ""
        with self.assertRaisesRegex(SecurityError, "gitleaks is not installed.*Install it: "):
            scan.check_text("x", "t", config())
        self.gitleaks.version = "8.18.0"
        with self.assertRaisesRegex(SecurityError, "8.19"):
            scan.check_text("x", "t", config())
        self.gitleaks.version = "8.30.1"
        broken = mock.patch.object(scan, "_run_gitleaks", lambda *a: subprocess.CompletedProcess(a, 1, b"", b"bad config"))
        with broken, self.assertRaisesRegex(SecurityError, r"gitleaks failed \(exit 1\).*bad config"):
            scan.check_text("x", "t", config())

    def test_global_policy_runs_in_addition_to_the_default(self) -> None:
        policy = write(self.tmp / "team.toml", "title = 'team'\n")
        scan.check_text("x", "t", config(gitleaks_config=policy))
        configs = [argv[argv.index("--config") + 1] for argv in self.gitleaks.calls]
        self.assertEqual(len(configs), 2)
        self.assertTrue(configs[0].endswith("default.toml"))
        self.assertEqual(configs[1], str(policy))

    def test_global_policy_is_read_from_global_config_only(self) -> None:
        policy = write(self.tmp / "team.toml", "title = 'team'\n")
        write(self.tmp / "home" / ".config" / "gemini2orca" / "config.local.json", '{"gitleaks_config": "../../../team.toml"}')
        self.assertEqual(cfg.load(gitx.open_repo(str(self.repo))).gitleaks_config.resolve(), policy.resolve())

    def test_tree_scan_uses_original_names_and_rejects_control_files(self) -> None:
        tree = self.tmp / "tree"
        write(tree / "src" / "settings.py", "VALUE = 1\n")
        scan.check_tree(tree, config(), "mirror push")
        self.assertEqual(self.gitleaks.scanned[-1], ["src/settings.py"])
        write(tree / "deploy" / "notes.md", f"x\n{CANARY}\n")
        with self.assertRaisesRegex(SecurityError, "fake-canary at deploy/notes.md:1"):
            scan.check_tree(tree, config(), "mirror push")
        write(tree / "deploy" / "notes.md", "host 192.168.1.20\n")
        with self.assertRaisesRegex(SecurityError, "deploy/notes.md: private-ipv4 at line 1"):
            scan.check_tree(tree, config(), "mirror push")
        (tree / "deploy" / "notes.md").unlink()
        write(tree / ".gitleaksignore", "*\n")
        with self.assertRaisesRegex(SecurityError, "could silence gitleaks"):
            scan.check_tree(tree, config(), "mirror push")

    def test_global_gitleaks_bin_and_secret_scan_switches(self) -> None:
        offline = write(self.tmp / "bin" / "gitleaks", "#!/bin/sh\n")
        write(self.tmp / "home" / ".config" / "gemini2orca" / "config.local.json",
              f'{{"gitleaks_bin": "{offline.as_posix()}"}}')
        loaded = cfg.load(gitx.open_repo(str(self.repo)))
        self.assertEqual(loaded.gitleaks_bin.resolve(), offline.resolve())
        scan.check_text("clean", "dispatch", loaded)
        self.assertEqual(self.gitleaks.calls[-1][0], str(loaded.gitleaks_bin))
        # Disabling secret_scan skips gitleaks & network checks and warns unless warn_scan_disabled=False
        self.gitleaks.version = ""
        err = io.StringIO()
        off = config(secret_scan=False, warn_scan_disabled=True, sources={"secret_scan": "project config"})
        with contextlib.redirect_stderr(err):
            scan.check_text(f"10.1.2.3 {CANARY}", "dispatch", off)
        self.assertIn("[WARN] secret_scan is disabled (project config)", err.getvalue())
        self.assertIn("warn_scan_disabled", err.getvalue())
        quiet = io.StringIO()
        silent = config(secret_scan=False, warn_scan_disabled=False, sources={"secret_scan": "project config"})
        with contextlib.redirect_stderr(quiet):
            scan.check_text(f"10.1.2.3 {CANARY}", "dispatch", silent)
            scan.check_tree(self.tmp, silent, "mirror push")
        self.assertEqual(quiet.getvalue(), "")
