"""v2 core: Git isolation, Python self-check, lock, validators, config, target resolver and doctor."""

from __future__ import annotations

import argparse
import ast
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

from support import SCRIPTS, RepoCase, git, write

import cfg
import gitx

CORE = ("orca_loop", "gitx", "cfg", "scan", "orca", "preview", "land")


def no_cli(**values) -> argparse.Namespace:
    base = {"remote": "", "base_branch": "", "local_branch": ""}
    return argparse.Namespace(**{**base, **values})


class GitxTest(RepoCase):
    def test_git_ignores_redirecting_environment_and_repository_hooks(self) -> None:
        hooks = write(self.tmp / "hooks" / "reference-transaction", "#!/bin/sh\necho ran > \"$0.ran\"\n")
        hooks.chmod(0o755)
        git(self.repo, "config", "core.hooksPath", str(hooks.parent))
        with mock.patch.dict(os.environ, {"GIT_DIR": str(self.tmp / "elsewhere"), "GIT_INDEX_FILE": str(self.tmp / "x")}):
            repo = gitx.open_repo(str(self.repo))
            gitx.git(repo.root, "update-ref", "refs/heads/copy", "HEAD")
        self.assertEqual(repo.root, self.repo)
        self.assertFalse(Path(str(hooks) + ".ran").exists())
        self.assertNotIn("GIT_DIR", gitx.git_env({}))

    def test_repository_python_is_refused(self) -> None:
        venv_python = self.repo / ".venv" / "bin" / "python3"
        with mock.patch.object(sys, "executable", str(venv_python)):
            self.assertIn("sys.executable", gitx.repo_python(self.repo))
            self.fails("repository's own Python", "status")
        self.assertEqual(gitx.repo_python(self.repo), "")

    def test_lock_is_exclusive_and_reports_its_owner(self) -> None:
        repo = gitx.open_repo(str(self.repo))
        with gitx.lock(repo, "preview"):
            with self.assertRaisesRegex(gitx.LoopError, r"orca-loop\.lock .*'preview'.*delete the file"):
                with gitx.lock(repo, "land"):
                    pass
        self.assertFalse((repo.common_dir / "orca-loop.lock").exists())

    def test_validators_and_url_masking(self) -> None:
        self.assertEqual(gitx.full_sha("A" * 40, "sha"), "a" * 40)
        for bad in ("abc", "g" * 40, "a" * 39):
            with self.assertRaises(gitx.ConfigError):
                gitx.full_sha(bad, "sha")
        self.assertEqual(gitx.branch_name("feat/x-1"), "feat/x-1")
        for bad in ("-x", "a..b", "a b", "x.lock", "x/", "/x", "a//b", "x;rm"):
            with self.assertRaises(gitx.ConfigError, msg=bad):
                gitx.branch_name(bad)
        self.assertEqual(gitx.mask_url("https://user:tok@host/x"), "https://***@host/x")
        self.assertEqual(gitx.clean("ok\x1b[2Jbad\r\n"), "ok\\x1b[2Jbad\r\n")

    def test_write_json_is_atomic_and_strict_reader_rejects_duplicates(self) -> None:
        path = self.tmp / "state.json"
        gitx.write_json(path, {"a": 1})
        self.assertEqual(cfg.read_json(path, "state"), {"a": 1})
        self.assertEqual([p.name for p in self.tmp.glob(".state.json.*")], [])
        path.write_text('{"a": 1, "a": 2}', encoding="utf-8")
        with self.assertRaisesRegex(gitx.ConfigError, "duplicate key"):
            cfg.read_json(path, "state")


class ConfigTest(RepoCase):
    def load(self) -> cfg.Config:
        return cfg.load(gitx.open_repo(str(self.repo)))

    def test_explicit_global_config_must_exist(self) -> None:
        with mock.patch.dict(os.environ, {"ORCA_LOOP_CONFIG": str(self.tmp / "missing.json")}):
            with self.assertRaisesRegex(gitx.ConfigError, "does not exist"):
                self.load()

    def test_invalid_settings_fail_closed(self) -> None:
        for values, message in (
            ({"gitleaks_config": "x.toml"}, "only be set in the global config"),
            ({"gitleaks_bin": "gitleaks"}, "only be set in the global config"),
            ({"secret_scan": "false"}, "JSON boolean"),
            ({"warn_scan_disabled": 0}, "JSON boolean"),
            ({"extra_redact_patterns": ["("]}, "invalid regex"),
            ({"remote": 3}, "non-empty string"),
            ({"remote_tset_cmd": "x"}, "unknown setting"),
            ({"mode": "triple"}, "'mode' must be one of"),
        ):
            self.project_config(**values)
            with self.assertRaisesRegex(gitx.ConfigError, message):
                self.load()

    def test_verify_hints_merge_project_over_global_and_fail_closed(self) -> None:
        write(self.tmp / "global.json", json.dumps({"verify": {"offline_cmd": "make test", "backend_url": "http://localhost:8000"}}))
        self.project_config(verify={"offline_cmd": "pytest -q", "frontend_url": "http://localhost:5173"})
        with mock.patch.dict(os.environ, {"ORCA_LOOP_CONFIG": str(self.tmp / "global.json")}):
            conf = self.load()
        self.assertEqual(conf.verify, {"offline_cmd": "pytest -q", "backend_url": "http://localhost:8000",
                                       "frontend_url": "http://localhost:5173"})
        self.assertEqual(conf.legacy_keys, [])
        for bad, message in (("make", "must be a JSON object"), ({"offline_cmd": 1}, "non-empty string"),
                             ({"offline_cmd": " "}, "non-empty string"), ({"remote_test": "x"}, "unknown setting 'verify.remote_test'")):
            self.project_config(verify=bad)
            with self.assertRaisesRegex(gitx.ConfigError, message):
                self.load()

    def test_legacy_keys_are_reported_by_name_only(self) -> None:
        self.project_config(enable_gitleaks=False, label="super-secret-label", agent="codex")
        write(cfg.legacy_global_paths()[0], json.dumps({"allow_redact_paths": ["x"]}))
        conf = self.load()
        self.assertEqual(conf.legacy_keys, ["project config: enable_gitleaks", "project config: label"])
        self.assertEqual(conf.get("agent"), "codex")
        rc, output = self.cli("doctor", "--strict")
        self.assertEqual(rc, 1, output)
        self.assertIn("project config: enable_gitleaks is a v1 setting", output)
        self.assertIn("unmigrated security keys: allow_redact_paths", output)
        self.assertNotIn("super-secret-label", output)

    def test_target_priority_cli_project_global_remote_head_default(self) -> None:
        repo = gitx.open_repo(str(self.repo))
        self.assertEqual((cfg.resolve(repo, self.load(), no_cli()).base_branch), "main")
        git(self.repo, "update-ref", "refs/remotes/origin/develop", "HEAD")
        git(self.repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/develop")
        targets = cfg.resolve(repo, self.load(), no_cli())
        self.assertEqual((targets.base_branch, targets.sources["base_branch"]), ("develop", "origin/HEAD"))
        write(self.tmp / "global.json", json.dumps({"base_branch": "release"}))
        with mock.patch.dict(os.environ, {"ORCA_LOOP_CONFIG": str(self.tmp / "global.json")}):
            self.assertEqual(cfg.resolve(repo, self.load(), no_cli()).base_branch, "release")
            self.project_config(base_branch="staging")
            self.assertEqual(cfg.resolve(repo, self.load(), no_cli()).sources["base_branch"], "project config")
            self.assertEqual(cfg.resolve(repo, self.load(), no_cli(base_branch="hotfix")).base_branch, "hotfix")
        self.assertEqual((targets.mode, targets.remote, targets.local_branch), ("single_github", "origin", "main"))

    def test_remote_must_be_unique_or_explicit(self) -> None:
        git(self.repo, "remote", "add", "github", str(self.origin))
        repo = gitx.open_repo(str(self.repo))
        with self.assertRaisesRegex(gitx.ConfigError, "Cannot choose a remote among github, origin"):
            cfg.resolve(repo, self.load(), no_cli())
        self.assertEqual(cfg.resolve(repo, self.load(), no_cli(remote="github")).remote, "github")
        with self.assertRaisesRegex(gitx.ConfigError, "not configured"):
            cfg.resolve(repo, self.load(), no_cli(remote="nope"))

    def test_v1_in_flight_state_blocks_write_commands_and_fails_strict_doctor(self) -> None:
        write(self.repo / ".git" / "gemini2orca-pull.json", "{}")
        self.fails("legacy transaction is still in flight", "pull", "--apply", "--expect-sha", self.head())
        rc, output = self.cli("doctor", "--strict", "--json")
        report = json.loads(output)
        self.assertEqual((rc, report["ready"]), (1, False))
        self.assertIn("legacy state", [c["check"] for c in report["checks"] if c["level"] == "fail"])


class DoctorTest(RepoCase):
    def test_ready_report_and_strict_gitleaks_requirement(self) -> None:
        with mock.patch("sys.flags", mock.Mock(isolated=1)):
            report = json.loads(self.ok("doctor", "--strict", "--json"))
            self.assertTrue(report["ready"], report)
            self.gitleaks.version = "8.18.4"
            self.assertEqual(self.cli("doctor", "--strict")[0], 1)
            self.gitleaks.version = ""
            rc, output = self.cli("doctor", "--strict")
        self.assertEqual(rc, 1)
        self.assertIn("[FAIL] gitleaks: not installed; install:", output)
        self.assertIn("orca: orca; env=devbox (sole paired environment); repo=id:r1", output)

    def test_non_isolated_python_fails_strict_only(self) -> None:
        with mock.patch("sys.flags", mock.Mock(isolated=0)):
            self.assertEqual(self.cli("doctor")[0], 0)
            self.fails("not started with -I", "doctor", "--strict")

    def test_doctor_secret_scan_disabled_and_warning_silence(self) -> None:
        self.gitleaks.version = ""
        self.project_config(secret_scan=False)
        with mock.patch("sys.flags", mock.Mock(isolated=1)):
            out = self.ok("doctor", "--strict")
            self.assertIn("[WARN] secret_scan: disabled (project config)", out)
            self.assertIn("[OK  ] verify: not configured", out)
            self.project_config(secret_scan=False, warn_scan_disabled=False,
                                verify={"offline_cmd": "pytest -q", "backend_url": "http://u:p@127.0.0.1:8009"})
            silenced = self.ok("doctor", "--strict")
            self.assertIn("[OK  ] secret_scan: disabled (project config; reminder silenced)", silenced)
            self.assertNotIn("[WARN] secret_scan", silenced)
            self.assertIn("[OK  ] verify: backend_url=http://***@127.0.0.1:8009, offline_cmd=pytest -q", silenced)


class CliIsolationTest(RepoCase):
    def test_runs_under_isolated_mode_and_core_never_imports_mirror(self) -> None:
        argv = [sys.executable, "-I", "-B", str(SCRIPTS / "orca_loop.py"), "doctor", "--repo-path", str(self.repo)]
        proc = subprocess.run(argv, capture_output=True, text=True, env={**os.environ, "ORCA_EXE": str(self.tmp / "no-orca")})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("[OK  ] python:", proc.stdout)
        probe = f"import sys; sys.path.insert(0, {str(SCRIPTS)!r}); import orca_loop; print('mirror' in sys.modules)"
        self.assertEqual(subprocess.run([sys.executable, "-I", "-B", "-c", probe], capture_output=True, text=True).stdout.strip(), "False")
        for name in CORE:
            tree = ast.parse((SCRIPTS / f"{name}.py").read_text(encoding="utf-8"))
            imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
            imported |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
            self.assertNotIn("mirror", imported, name)
