"""Regression tests for v1.1.0 Wave 1A: common.py / sanitize.py / orca_handoff.py hardening and `wait`.

Every credential-shaped sample is assembled at runtime from obvious placeholders; no literal in this
file looks like a real secret. Files are written with LF newlines and no Windows-reserved names.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fixtures import SECRET, call_main, commit_local, git, git_out, init_bare, init_repo, plumb_commit

import common
import orca_handoff
import sanitize
from common import ConfigError, GitError, Gemini2OrcaError, RunResult, SecurityError
from sanitize import (
    compile_path_patterns,
    is_blocked_path,
    is_high_risk_preview_path,
    redact_for_display,
    run_required_gitleaks,
    scan_blob_change,
    scan_blob_content,
    scan_text,
)

SESSION = "orca_session_id:12345678-1234-1234-1234-1234567890ab"
REQUEST_ID = "0d6f3f0e-6b0d-4b8e-9d4c-3f2a1b0c9d8e"
ALNUM = "aB3dE5gH7jK9mN1pQ3sT5vW7xY9zA1cD3"
REMOTE_REPO = {"id": "r1", "displayName": "app", "gitRemoteIdentity": {"remoteUrl": "https://github.com/acme/app.git"}}
OTHER_REPO = {"id": "r9", "displayName": "other", "gitRemoteIdentity": {"remoteUrl": "https://github.com/acme/other.git"}}


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def mktree_commit(repo: Path, parent: str, files: dict[str, str]) -> str:
    """Commit `files` on top of `parent` with `git mktree -z`, never through an index.

    Git for Windows' default core.protectNTFS makes `update-index` silently drop names such as one with a newline;
    mktree writes them as-is on every platform.
    """

    def build(base: str | None, tree: dict) -> str:
        entries: dict[bytes, bytes] = {}
        if base:
            for rec in git(repo, "ls-tree", "-z", base).stdout.split(b"\x00"):
                if rec:
                    meta, _, name = rec.partition(b"\t")
                    entries[name] = meta
        for name, value in tree.items():
            raw = name.encode("utf-8")
            if isinstance(value, dict):
                old = entries.get(raw, b"").split()
                sub_base = old[2].decode() if len(old) == 3 and old[1] == b"tree" else None
                entries[raw] = b"040000 tree " + build(sub_base, value).encode()
            else:
                oid = git(repo, "hash-object", "-w", "--stdin", input_bytes=value.encode("utf-8")).stdout.strip()
                entries[raw] = b"100644 blob " + oid
        data = b"".join(meta + b"\t" + name + b"\x00" for name, meta in entries.items())
        return git_out(repo, "mktree", "-z", input_bytes=data)

    nested: dict = {}
    for path, content in files.items():
        *dirs, leaf = path.split("/")
        node = nested
        for d in dirs:
            node = node.setdefault(d, {})
        node[leaf] = content
    tree = build(git_out(repo, "rev-parse", f"{parent}^{{tree}}"), nested)
    return git_out(repo, "commit-tree", tree, "-p", parent, "-m", "mktree change")


def rules_of(findings) -> set[str]:
    return {f.rule_id for f in findings}


def envelope(result: dict, ok: bool = True, code: int = 0) -> RunResult:
    return RunResult(code, json.dumps({"ok": ok, "result": result}), "")


def failure(message: str, code: int = 1, **data) -> RunResult:
    return RunResult(code, json.dumps({"ok": False, "error": {"message": message, "data": data}}), "")


# ---------------------------------------------------------------------------
# common.py
# ---------------------------------------------------------------------------


class ConfigCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.gcd = self.root / "gitdir"
        self.gcd.mkdir(parents=True)
        self.home.mkdir()
        for patcher in (
            mock.patch.object(common.Path, "home", return_value=self.home),
            mock.patch.dict(os.environ, {common.CONFIG_ENV_VAR: ""}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.xdg = self.home / ".config" / "gemini2orca" / "config.local.json"
        self.legacy = self.home / ".gemini" / "config" / "gemini2orca.local.json"
        self.project = self.gcd / "gemini2orca.local.json"


class TestGlobalConfigPath(ConfigCase):
    """V11-08 / F1: one global config location for every host, with the legacy path still honoured."""

    def test_priority_and_metadata(self) -> None:
        cfg = common.load_config(self.gcd)
        self.assertEqual((cfg.global_path, cfg.global_source, cfg.global_loaded), (self.xdg, "default", False))

        write_text(self.legacy, '{"agent": "legacy"}')
        cfg = common.load_config(self.gcd)
        self.assertEqual((cfg.global_path, cfg.global_source, cfg.merged["agent"]), (self.legacy, "legacy-gemini", "legacy"))

        write_text(self.xdg, '{"agent": "xdg"}')
        cfg = common.load_config(self.gcd)
        self.assertEqual((cfg.global_path, cfg.global_source, cfg.merged["agent"]), (self.xdg, "user-config", "xdg"))

        explicit = self.root / "elsewhere.json"
        write_text(explicit, '{"agent": "env"}')
        with mock.patch.dict(os.environ, {common.CONFIG_ENV_VAR: str(explicit)}):
            cfg = common.load_config(self.gcd)
        self.assertEqual((cfg.global_path, cfg.global_source, cfg.merged["agent"]), (explicit, "env", "env"))

    def test_explicit_env_path_must_exist(self) -> None:
        with mock.patch.dict(os.environ, {common.CONFIG_ENV_VAR: str(self.root / "missing.json")}):
            with self.assertRaisesRegex(ConfigError, "FAIL-CLOSED.*does not exist"):
                common.load_config(self.gcd)

    def test_dangling_link_unreadable_and_non_file_fail_closed(self) -> None:
        target = self.root / "gone.json"
        try:
            os.symlink(target, self.project)
            simulated = False
        except (OSError, NotImplementedError):  # Windows without symlink privilege: simulate the same lstat result
            simulated = True
        if simulated:
            real_lstat = os.lstat

            def fake_lstat(path, *args, **kwargs):
                if Path(path) == self.project:
                    return os.stat_result((0o120777, 0, 0, 1, 0, 0, 0, 0, 0, 0))
                return real_lstat(path, *args, **kwargs)

            with mock.patch.object(common.os, "lstat", side_effect=fake_lstat):
                with self.assertRaisesRegex(ConfigError, "FAIL-CLOSED.*symlink"):
                    common.load_config(self.gcd)
        else:
            with self.assertRaisesRegex(ConfigError, "FAIL-CLOSED.*symlink"):
                common.load_config(self.gcd)
            os.unlink(self.project)

        self.project.mkdir()
        with self.assertRaisesRegex(ConfigError, "FAIL-CLOSED.*not a regular file"):
            common.load_config(self.gcd)
        self.project.rmdir()

        write_text(self.project, "{}")
        with mock.patch.object(common.Path, "read_text", side_effect=PermissionError(13, "Permission denied")):
            with self.assertRaisesRegex(ConfigError, "FAIL-CLOSED"):
                common.load_config(self.gcd)

    def test_duplicate_keys_are_refused(self) -> None:
        write_text(self.project, '{"enable_gitleaks": true, "enable_gitleaks": false}')
        with self.assertRaisesRegex(ConfigError, "FAIL-CLOSED.*duplicate key \"enable_gitleaks\""):
            common.load_config(self.gcd)
        write_text(self.project, '{"verify": {"a": "x", "a": "y"}}')
        with self.assertRaisesRegex(ConfigError, "duplicate key"):
            common.load_config(self.gcd)

    def test_allow_redact_paths_merge_and_replace(self) -> None:
        write_text(self.xdg, json.dumps({"allow_redact_paths": ["^docs/"]}))
        write_text(self.project, json.dumps({"allow_redact_paths": ["^fixtures/"]}))
        cfg = common.load_config(self.gcd)
        self.assertEqual((cfg.allow_redact_paths, cfg.allow_redact_paths_replaced), (["^docs/", "^fixtures/"], False))

        write_text(self.project, json.dumps({"replace_allow_redact_paths": True}))
        cfg = common.load_config(self.gcd)
        self.assertEqual((cfg.allow_redact_paths, cfg.allow_redact_paths_replaced), ([], True))
        self.assertNotIn("replace_allow_redact_paths", cfg.merged)

        write_text(self.project, json.dumps({"replace_allow_redact_paths": "yes"}))
        with self.assertRaisesRegex(ConfigError, "FAIL-CLOSED.*boolean"):
            common.load_config(self.gcd)

    def test_gitleaks_config_is_global_only(self) -> None:
        write_text(self.project, json.dumps({"gitleaks_config": "x.toml"}))
        with self.assertRaisesRegex(ConfigError, "FAIL-CLOSED.*only be set in the global config"):
            common.load_config(self.gcd)


class RepoCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "app"
        self.github_bare = self.root / "github.git"
        init_bare(self.github_bare)
        init_repo(self.repo)
        git(self.repo, "commit", "--allow-empty", "-m", "root")
        git(self.repo, "remote", "add", "origin", str(self.root / "origin.git"))
        git(self.repo, "remote", "add", "github", str(self.github_bare))
        git(self.repo, "push", "github", "HEAD:refs/heads/main")
        self.ctx = common.resolve_repo_context(str(self.repo))
        self.cfg = common.LoadedConfig(global_path=Path("g"), project_path=Path("p"))

    def write_state(self, **values) -> None:
        write_text(self.ctx.git_common_dir / common.SYNC_STATE_FILE_NAME, json.dumps(values))


class TestGitIsolation(RepoCase):
    """V11-09: no Git call can start a repository-configured fsmonitor helper."""

    def test_fsmonitor_is_forced_off(self) -> None:
        argv = common.git_argv(self.repo, ["status"])
        self.assertIn("core.fsmonitor=false", argv)
        self.assertEqual(argv[argv.index("core.fsmonitor=false") - 1], "-c")
        git(self.repo, "config", "core.fsmonitor", "g2o-fsmonitor-helper-that-must-never-run")
        self.assertEqual(common.run_git(self.repo, ["config", "--get", "core.fsmonitor"]).stdout.strip(), "false")
        self.assertEqual(common.run_git(self.repo, ["status", "--porcelain"]).returncode, 0)


class TestSyncTargets(RepoCase):
    """V11-06: one resolver for both scripts, reporting where each value came from."""

    def resolve(self, **kwargs) -> common.SyncTargets:
        return common.resolve_sync_targets(self.ctx, self.cfg, **kwargs)

    def test_priority_chain(self) -> None:
        t = self.resolve()
        self.assertEqual((t.mirror_remote, t.mirror_remote_source), ("github", "default"))
        self.assertEqual((t.mirror_base_branch, t.mirror_base_branch_source, t.mirror_base_branch_detail), ("main", "default", "local branch"))

        git(self.repo, "symbolic-ref", "refs/remotes/github/HEAD", "refs/remotes/github/develop")
        t = self.resolve()
        self.assertEqual((t.mirror_base_branch, t.mirror_base_branch_source), ("develop", "default"))
        self.assertIn("remote HEAD", t.mirror_base_branch_detail)

        self.write_state(github_remote="github", github_branch="release", gitlab_branch="internal")
        t = self.resolve()
        self.assertEqual((t.mirror_base_branch, t.mirror_base_branch_source), ("release", "sync-state"))
        self.assertEqual((t.local_branch, t.local_branch_source), ("internal", "sync-state"))
        self.assertEqual((t.mirror_remote, t.mirror_remote_source), ("github", "sync-state"))

        self.cfg.merged["mirror_base_branch"] = "from-config"
        t = self.resolve()
        self.assertEqual((t.mirror_base_branch, t.mirror_base_branch_source), ("from-config", "config"))

        t = self.resolve(cli_base_branch="from-cli", cli_local_branch="mine")
        self.assertEqual((t.mirror_base_branch, t.mirror_base_branch_source), ("from-cli", "cli"))
        self.assertEqual((t.local_branch, t.local_branch_source), ("mine", "cli"))

    def test_state_of_another_remote_is_ignored(self) -> None:
        self.write_state(github_remote="origin", github_branch="release")
        t = self.resolve(cli_remote="github")
        self.assertEqual((t.mirror_remote_source, t.mirror_base_branch, t.mirror_base_branch_source), ("cli", "main", "default"))

    def test_vanished_state_remote_is_rediscovered(self) -> None:
        self.write_state(github_remote="renamed", github_branch="release")
        t = self.resolve()
        self.assertEqual((t.mirror_remote, t.mirror_remote_source, t.mirror_base_branch), ("github", "default", "main"))
        with self.assertRaises(ConfigError):
            self.resolve(strict_state_remote=True)

    def test_ls_remote_branch(self) -> None:
        tip = git_out(self.repo, "rev-parse", "HEAD")
        self.assertEqual(common.ls_remote_branch(self.repo, "github", "main"), tip)
        self.assertEqual(common.ls_remote_branch(self.repo, "github", "nope"), "")
        with self.assertRaisesRegex(GitError, "Cannot reach remote"):
            common.ls_remote_branch(self.repo, str(self.root / "missing.git"), "main")


class TestValidators(unittest.TestCase):
    """Tier 3: branch names follow `git check-ref-format`."""

    def test_branch_names(self) -> None:
        for good in ("main", "feat/fix-1", "release/v1.2", "a@b", "fix_issue-7"):
            self.assertEqual(common.validate_branch_name(good), good)
        for bad in (
            "a\x01b", "a\x7fb", "x@{1}", "feat.lock", "feat.lock/x", "feat/.hidden", ".hidden", "@", "/x", "x/",
            "x.", "a..b", "a//b", "-x", "a b", "a~1", "a^", "a:b", "a?b", "a*b", "a[b", "a\\b",
        ):  # fmt: skip
            with self.subTest(name=bad), self.assertRaises(ConfigError):
                common.validate_branch_name(bad)

    def test_nul_in_argv_is_a_friendly_error(self) -> None:
        with self.assertRaisesRegex(ConfigError, "NUL byte"):
            common.run_cmd([sys.executable, "-I", "-c", "pass", "a\x00b"])

    def test_isolation_flags(self) -> None:
        self.assertIs(common.is_python_isolated(), bool(sys.flags.isolated))
        with mock.patch.dict(os.environ, GEMINI2ORCA_ALLOW_REPO_PYTHON="1"):
            self.assertTrue(common.is_repo_python_override_enabled())
        with mock.patch.dict(os.environ, GEMINI2ORCA_ALLOW_REPO_PYTHON="0"):
            self.assertFalse(common.is_repo_python_override_enabled())


class TestWindowsOrcaExe(unittest.TestCase):
    """Tier 3: on Windows only a real orca.exe is used; batch wrappers are refused."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        for patcher in (
            mock.patch.object(common.sys, "platform", "win32"),
            mock.patch.dict(os.environ, {"ORCA_EXE": "", "LOCALAPPDATA": str(self.dir), "ProgramFiles": str(self.dir)}),
            mock.patch.object(common.Path, "home", return_value=self.dir),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_batch_wrappers_are_skipped_or_refused(self) -> None:
        exe = str(self.dir / "bin" / "orca.exe")
        lookups = {"orca.exe": None, "orca": str(self.dir / "npm" / "orca.CMD")}
        with mock.patch.object(common.shutil, "which", side_effect=lambda name: lookups.get(name)):
            self.assertIsNone(common.resolve_orca_exe())
            lookups["orca.exe"] = exe
            self.assertEqual(common.resolve_orca_exe(), exe)
        for wrapper in ("orca.cmd", "orca.BAT"):
            with mock.patch.dict(os.environ, ORCA_EXE=str(self.dir / wrapper)), self.assertRaisesRegex(ConfigError, "batch wrapper"):
                common.resolve_orca_exe()


class TestLockTakeover(unittest.TestCase):
    """Tier 3: a takeover file left by a killed process no longer blocks every later run."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        proc = subprocess.run([sys.executable, "-I", "-c", "import os; print(os.getpid())"], capture_output=True, text=True)
        self.dead_pid = int(proc.stdout.strip())

    def record(self, path: Path, pid: int, host: str | None = None, age: float = 0.0) -> None:
        write_text(path, json.dumps({"pid": pid, "host": host or socket.gethostname(), "token": "t", "created_at": 0}))
        if age:
            stamp = time.time() - age
            os.utime(path, (stamp, stamp))

    def test_dead_or_expired_takeover_is_recovered(self) -> None:
        lock = common.RepoLock(self.dir)
        for host, age in ((None, 0.0), ("other-host.example", 3600.0)):
            with self.subTest(host=host):
                self.record(lock.lock_path, self.dead_pid)
                self.record(lock.takeover_path, self.dead_pid, host, age)
                with common.RepoLock(self.dir):
                    self.assertTrue(lock.lock_path.exists())
                self.assertFalse(lock.lock_path.exists())
                self.assertFalse(lock.takeover_path.exists())

    def test_fresh_takeover_of_another_host_still_blocks(self) -> None:
        lock = common.RepoLock(self.dir)
        self.record(lock.lock_path, self.dead_pid)
        self.record(lock.takeover_path, 1, "other-host.example")
        with self.assertRaisesRegex(Gemini2OrcaError, "cleared automatically"):
            with common.RepoLock(self.dir):
                pass
        self.assertTrue(lock.takeover_path.exists())


class TestRemoteIdentity(unittest.TestCase):
    """Tier 3: ports name different services; local paths compare by real directory."""

    def test_network_urls(self) -> None:
        ident = common.remote_identity
        self.assertEqual(ident("ssh://git@host.example:22/team/app.git"), ident("git@host.example:team/app.git"))
        self.assertEqual(ident("https://host.example:443/team/app"), ident("https://host.example/team/app.git"))
        self.assertNotEqual(ident("ssh://git@host.example:2222/team/app.git"), ident("git@host.example:team/app.git"))
        self.assertNotEqual(ident("https://host.example:8443/team/app"), ident("https://host.example/team/app"))
        self.assertEqual(ident("https://github.com/Acme/App.git"), ident("ssh://git@github.com:22/acme/app"))

    def test_local_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "app").mkdir()
            (root / "app.git").mkdir()
            self.assertNotEqual(common.remote_identity(str(root / "app")), common.remote_identity(str(root / "app.git")))
            (root / "app").rmdir()
            # Git opens <path>.git when <path> does not exist: that is the same repository.
            self.assertEqual(common.remote_identity(str(root / "app")), common.remote_identity(str(root / "app.git")))
            self.assertEqual(common.remote_identity((root / "app.git").as_uri()), common.remote_identity(str(root / "app.git")))
            self.assertEqual(
                common.remote_identity(str(root / "sub" / ".." / "app.git")), common.remote_identity(str(root / "app.git"))
            )


class TestJsonOutput(unittest.TestCase):
    def test_safe_json_dumps_stays_valid_and_terminal_safe(self) -> None:
        data = {"text": "a\u0085b‮c\x1bd\x7f 中文 \U000e0041", "n": 1}
        out = common.safe_json_dumps(data)
        self.assertEqual(json.loads(out), data)
        for raw in ("\u0085", "‮", "\x1b", "\x7f", "\U000e0041"):
            self.assertNotIn(raw, out)
        self.assertIn("中文", out)
        self.assertIn("\\x85", common.safe_display("\u0085"))  # display escaping is not JSON, hence two functions


# ---------------------------------------------------------------------------
# sanitize.py
# ---------------------------------------------------------------------------


class TestGitleaksPolicy(unittest.TestCase):
    """V11-03: nothing in the scanned tree or the environment can change the gitleaks policy."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.tree = self.root / "tree"
        write_text(self.tree / ".gitleaks.toml", "[allowlist]\npaths = ['.*']\n")
        self.calls: list[tuple[list[str], dict]] = []
        self.seen_config = ""

    def fake(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        if argv[1] == "version":
            return RunResult(0, "8.21.2", "")
        self.seen_config = Path(argv[argv.index("--config") + 1]).read_text(encoding="utf-8")
        ignore = Path(argv[argv.index("--gitleaks-ignore-path") + 1])
        self.assertEqual(ignore.read_text(encoding="utf-8"), "")
        return RunResult(0, "", "")

    def scan(self, **env) -> list[str]:
        with (
            mock.patch.object(sanitize.shutil, "which", return_value="/bin/gitleaks"),
            mock.patch.object(sanitize, "run_cmd", side_effect=self.fake),
            mock.patch.dict(os.environ, {"GITLEAKS_CONFIG": str(self.tree / ".gitleaks.toml"), **env}),
        ):
            run_required_gitleaks(self.tree)
        return self.calls[-1][0]

    def test_controlled_default_policy(self) -> None:
        argv = self.scan()
        self.assertEqual(argv[1:3], ["dir", str(self.tree)])
        self.assertIn("useDefault = true", self.seen_config)
        self.assertNotIn("allowlist", self.seen_config)
        for call_argv, kwargs in self.calls:
            self.assertNotIn("GITLEAKS_CONFIG", kwargs["env"])
            cwd = Path(kwargs["cwd"])
            self.assertFalse(str(cwd).startswith(str(self.tree)))
            self.assertNotEqual(cwd, Path.cwd())

    def test_global_gitleaks_config_is_used(self) -> None:
        policy = self.root / "team-gitleaks.toml"
        write_text(policy, "title = 'team policy'\n")
        global_cfg = self.root / "global.json"
        write_text(global_cfg, json.dumps({"gitleaks_config": str(policy)}))
        self.scan(**{common.CONFIG_ENV_VAR: str(global_cfg)})
        self.assertIn("team policy", self.seen_config)

    def test_tree_ignore_file_is_refused(self) -> None:
        write_text(self.tree / ".gitleaksignore", "x\n")
        with self.assertRaisesRegex(SecurityError, "gitleaksignore"):
            self.scan()
        self.assertEqual(self.calls, [])


class TestPathRulesV110(unittest.TestCase):
    """V11-03 / V11-04: path coverage."""

    push = compile_path_patterns()

    def test_credentials_and_env_suffix_files(self) -> None:
        for path in (
            "credentials-prod.json", "gcp/credentials_backup.json", "CREDENTIALS2.JSON", "prod.env.local",
            "deploy/app.env.prod", "a/b.env.staging",
        ):  # fmt: skip
            with self.subTest(path=path):
                self.assertTrue(is_blocked_path(path, self.push))
        for path in (
            "credentials.example.json", "credentials-sample.json", "credentials.template.json", ".env.example",
            ".env.sample", ".env.template", "example.env", "app.env.example", "docs/credentials.md",
        ):  # fmt: skip
            with self.subTest(path=path):
                self.assertFalse(is_blocked_path(path, self.push))

    def test_high_risk_scanner_policy_and_folded_names(self) -> None:
        for path in (
            ".gitleaks.toml", "sub/.gitleaksignore", ".gitleaks/rules.toml", "AGENTS.md.", "AGENTS.md ",
            "AGEN​TS.md", "ＡＧＥＮＴＳ.md", "Makefile.",
        ):  # fmt: skip
            with self.subTest(path=path):
                self.assertTrue(is_high_risk_preview_path(path))
        self.assertFalse(is_high_risk_preview_path("docs/gitleaks.md"))


class TestContentRulesV110(unittest.TestCase):
    """V11-04: content coverage without new noise in ordinary code."""

    def rules(self, text: str, path: str = "conf.yaml") -> set[str]:
        return rules_of(scan_blob_content(path, text.encode("utf-8")))

    def test_parenthesis_is_only_exempt_in_source_code(self) -> None:
        value = "abc(" + SECRET
        for path in ("conf.yaml", "app.ini", "db.properties", "nginx.conf"):
            with self.subTest(path=path):
                self.assertIn("credential_assignment", self.rules(f"password: {value}", path))
                self.assertIn("credential_assignment", self.rules("password = settings.db_password_value", path))
        self.assertEqual(self.rules("password = get_password()", "src/app.py"), set())
        self.assertEqual(self.rules("password = settings.db_password", "src/app.py"), set())

    def test_quoted_values_run_to_the_closing_quote(self) -> None:
        for line in (
            f'password = "a b, {SECRET}"', f"password: 'x;y) {SECRET}'", f'"apiKey": "a b {SECRET}"',
            'password: "correct horse battery staple"', f'password = "unterminated {SECRET}',
        ):  # fmt: skip
            with self.subTest(line=line):
                self.assertIn("credential_assignment", self.rules(line))
                self.assertIn("credential_assignment", rules_of(scan_text(line, "body")))
        for line in ('password = "Enter your password:"', '"secret": "Shown as secret key"', 'password = "${DB_PASSWORD}"'):
            with self.subTest(line=line):
                self.assertEqual(self.rules(line), set())

    def test_token_keys_need_a_known_prefix(self) -> None:
        for key in (
            "GITHUB_TOKEN", "GITLAB_TOKEN", "SLACK_TOKEN", "WEBHOOK_TOKEN", "OAUTH_TOKEN", "NPM_TOKEN", "ADMIN_TOKEN",
            "SERVICE_TOKEN", "SIGNING_TOKEN", "BEARER_TOKEN", "PAT_TOKEN", "my_github_token", "githubToken",
        ):  # fmt: skip
            with self.subTest(key=key):
                self.assertIn("credential_assignment", self.rules(f"{key}={SECRET}", "deploy/vars.txt"))
        for line in (f"token = {SECRET}", f"const token = '{SECRET}';", f"csrf_token = {SECRET}"):
            with self.subTest(line=line):
                self.assertNotIn("credential_assignment", self.rules(line, "src/app.ts"))

    def test_json_key_and_value_on_separate_lines(self) -> None:
        doc = (
            '{\n  "db": {\n    "password":\n      "' + SECRET + '"\n  },\n'
            '  "labels": {"secret": "Enter your secret", "password": "Password"},\n'
            '  "tokenizer": "' + SECRET + '"\n}\n'
        )
        findings = scan_blob_content("config/app.json", doc.encode("utf-8"))
        self.assertEqual(sorted((f.rule_id, f.line_no) for f in findings), [("credential_assignment", 4), ("credential_assignment", 6)])
        self.assertNotIn(SECRET, " ".join(f.masked_preview for f in findings))
        old = doc.encode("utf-8")
        self.assertEqual(scan_blob_change("config/app.json", old, old), [])
        self.assertEqual(scan_blob_content("config/app.txt", b'{"password":\n "' + SECRET.encode() + b'"}'), [])
        self.assertEqual(scan_blob_content("broken.json", b'{"password":\n "' + SECRET.encode() + b'"'), [])

    def test_url_parameters_and_token_userinfo(self) -> None:
        for param in sanitize._SENSITIVE_URL_PARAMS:
            with self.subTest(param=param):
                self.assertIn("url_sensitive_param", self.rules(f"see https://h.example/cb?x=1&{param}={SECRET}", "README.md"))
        for line in ("https://h.example/cb?token=${TOKEN}", "https://h.example/cb?auth=true", "https://h.example/cb?sig=<sig>"):
            with self.subTest(line=line):
                self.assertNotIn("url_sensitive_param", self.rules(line, "README.md"))
        self.assertIn("url_token_userinfo", self.rules(f"git clone https://{ALNUM}@git.example/a/b.git", "README.md"))
        for line in ("https://git@git.example/a.git", "https://firstname.lastname.example@host.example/x"):
            self.assertEqual(self.rules(line, "README.md"), set())

    def test_version_prefix_is_strict(self) -> None:
        self.assertIn("private_ipv4", self.rules("HOST_V=10.1.2.3"))
        self.assertIn("private_ipv4", self.rules("prev 10.1.2.3"))
        for line in ("v10.1.2.3", "V10.0.0.1", "version 10.1.2.3", "ver: 10.1.2.3", "APP_VERSION=10.1.2.3"):
            with self.subTest(line=line):
                self.assertEqual(self.rules(line), set())

    def test_display_redaction_folds_obfuscation(self) -> None:
        for text in (f"PASS​WORD={SECRET}", f"PASSWORD＝{SECRET}", f"ＰＡＳＳＷＯＲＤ={SECRET}"):
            with self.subTest(text=text):
                shown = redact_for_display(text)
                self.assertNotIn(SECRET, shown)
                self.assertNotIn(SECRET, sanitize._fold_text(shown))
        self.assertEqual(redact_for_display("普通 text"), "普通 text")


# ---------------------------------------------------------------------------
# orca_handoff.py
# ---------------------------------------------------------------------------


class Tools:
    """Fake `orca`/`gh`: answers by command prefix and records every call with its keyword arguments."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict]] = []
        self.repos: list[dict] = [REMOTE_REPO]
        self.answers: dict[tuple[str, ...], object] = {}

    def __call__(self, argv, **kwargs) -> RunResult:
        self.calls.append((list(argv), kwargs))
        for prefix, answer in sorted(self.answers.items(), key=lambda kv: -len(kv[0])):
            if tuple(argv[: len(prefix)]) == prefix:
                if isinstance(answer, BaseException):
                    raise answer
                if callable(answer):
                    return answer(argv)
                if isinstance(answer, list):
                    return answer.pop(0)
                return answer
        tool, rest = argv[0], argv[1:]
        if tool == "orca":
            if rest[:2] == ["environment", "list"]:
                return envelope({"environments": [{"name": "vps"}]})
            if rest[:2] == ["repo", "list"]:
                return envelope({"repos": self.repos})
            if rest[:2] == ["worktree", "create"]:
                return envelope({"launch": {"outcome": {"kind": "structured", "sessionId": SESSION}}})
            return envelope({})
        if tool == "gh":
            if rest[:2] == ["issue", "create"]:
                return RunResult(0, "https://github.com/acme/app/issues/7\n", "")
            if rest[:2] == ["label", "list"]:
                return RunResult(0, "[]", "")
            return RunResult(0, "", "")
        raise AssertionError(f"unexpected command {argv}")

    def find(self, *prefix: str) -> list[list[str]]:
        return [argv for argv, _ in self.calls if argv[: len(prefix)] == list(prefix)]


class Handoff(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "app"
        init_repo(self.repo)
        git(self.repo, "commit", "--allow-empty", "-m", "root")
        self.head = commit_local(self.repo, {"a.txt": "a\n"})
        git(self.repo, "remote", "add", "github", "https://github.com/acme/app.git")
        self.tools = Tools()
        self.ls_remote = mock.Mock(return_value="a" * 40)
        for patcher in (
            mock.patch.object(orca_handoff, "resolve_orca_exe", return_value="orca"),
            mock.patch.object(orca_handoff, "resolve_gh_exe", return_value="gh"),
            mock.patch.object(orca_handoff, "run_cmd", side_effect=self.tools),
            mock.patch.object(orca_handoff, "gitleaks_status", return_value={"exe": "", "version": ""}),
            mock.patch.object(orca_handoff, "ls_remote_branch", self.ls_remote),
            mock.patch.object(orca_handoff, "is_python_isolated", return_value=True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def cli(self, command: str, *args: str) -> tuple[int, str, str]:
        return call_main(orca_handoff, [command, "--repo-path", str(self.repo), *args])

    def dispatch(self, *args: str) -> tuple[int, str, str]:
        return self.cli("dispatch", "--title", "Fix bug", "--body", "Steps", *args)

    def write_preview(self, **fields) -> dict:
        record = {"branch": "feat/x", "feature_sha": self.head, "base_sha": "b" * 40, "state": "active", **fields}
        record = {k: v for k, v in record.items() if v is not None}
        write_text(self.repo / ".git" / "gemini2orca-preview.json", json.dumps(record))
        return record

    def assert_nothing_created(self) -> None:
        self.assertEqual(self.tools.find("gh", "issue", "create"), [])
        self.assertEqual(self.tools.find("gh", "label", "create"), [])
        self.assertEqual(self.tools.find("orca", "worktree", "create"), [])


class TestWait(Handoff):
    """F2: bounded wait on the turn a message joined."""

    def wait_calls(self) -> list[list[str]]:
        return self.tools.find("orca", "agent", "wait")

    def test_wraps_orca_agent_wait(self) -> None:
        self.tools.answers[("orca", "agent", "wait")] = envelope({"status": "done"})
        rc, out, err = self.cli("wait", "--request-id", REQUEST_ID, "--orca-env", "vps")
        self.assertEqual(rc, 0, err)
        self.assertEqual(
            self.wait_calls(), [["orca", "agent", "wait", REQUEST_ID, "--environment", "vps", "--timeout", "120", "--json"]]
        )
        self.assertIn("WAIT_STATUS=done", out)

    def test_timeouts_are_clamped(self) -> None:
        self.tools.answers[("orca", "agent", "wait")] = lambda argv: envelope({"status": "done"})
        for args, expected in (
            (["--timeout", "0"], "1"), (["--timeout", "-5"], "1"), (["--timeout", "5000"], "600"),
            (["--timeout", "300", "--max-timeout", "100"], "100"),
        ):  # fmt: skip
            with self.subTest(args=args):
                self.tools.calls.clear()
                self.assertEqual(self.cli("wait", "--request-id", REQUEST_ID, *args)[0], 0)
                self.assertEqual(self.wait_calls()[0][7], expected)

    def test_long_budget_is_served_in_slices_up_to_the_hard_limit(self) -> None:
        self.tools.answers[("orca", "agent", "wait")] = lambda argv: envelope({"status": "timed_out"}, code=2)
        rc, out, _ = self.cli("wait", "--request-id", REQUEST_ID, "--timeout", "1500", "--max-timeout", "1800")
        self.assertEqual(rc, 2)
        self.assertEqual([c[7] for c in self.wait_calls()], ["600", "600", "300"])
        self.assertIn("WAIT_STATUS=timed_out", out)
        self.tools.calls.clear()
        self.cli("wait", "--request-id", REQUEST_ID, "--timeout", "9999", "--max-timeout", "9999")
        self.assertEqual(sum(int(c[7]) for c in self.wait_calls()), 1800)

    def test_failures_and_json(self) -> None:
        self.tools.answers[("orca", "agent", "wait")] = RunResult(0, json.dumps({"ok": False, "error": {"message": f"PASSWORD={SECRET}"}}), "")
        rc, out, err = self.cli("wait", "--request-id", REQUEST_ID)
        self.assertEqual(rc, 1)
        self.assertNotIn(SECRET, out + err)
        self.tools.answers[("orca", "agent", "wait")] = RunResult(1, json.dumps({"ok": True, "result": {"status": "refused"}}), "")
        self.assertEqual(self.cli("wait", "--request-id", REQUEST_ID)[0], 1)
        self.tools.answers[("orca", "agent", "wait")] = envelope({"status": "done", "note": "x\u0085y"})
        rc, out, _ = self.cli("wait", "--request-id", REQUEST_ID, "--json")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["result"]["note"], "x\u0085y")
        for bad in ("-x", "a b", "x"):
            self.assertEqual(self.cli("wait", f"--request-id={bad}")[0], 1)


class TestRequestIdAndEnvelopes(Handoff):
    def test_reply_and_approve_print_request_id(self) -> None:
        for receipt in ({"receipt": {"requestId": REQUEST_ID}}, {"mutation": {"requestId": REQUEST_ID}}):
            with self.subTest(receipt=receipt):
                self.tools.answers[("orca", "agent", "send")] = envelope(receipt)
                rc, out, err = self.cli("reply", "--session", SESSION, "--message", "retest please")
                self.assertEqual(rc, 0, err)
                self.assertIn(f"REQUEST_ID={REQUEST_ID}", out)
                rc, out, err = self.cli("approve", "--session", SESSION, "--verified-sha", self.head, "--message", "ok")
                self.assertEqual(rc, 0, err)
                self.assertIn(f"REQUEST_ID={REQUEST_ID}", out)

    def test_dispatch_prints_request_id(self) -> None:
        self.tools.answers[("orca", "worktree", "create")] = envelope(
            {"launch": {"outcome": {"kind": "structured", "sessionId": SESSION}, "receipt": {"requestId": REQUEST_ID}}}
        )
        rc, out, err = self.dispatch("--no-issue")
        self.assertEqual(rc, 0, err)
        self.assertIn(f"REQUEST_ID={REQUEST_ID}", out)

    def test_ok_false_with_exit_zero_is_a_failure(self) -> None:
        bad = RunResult(0, json.dumps({"ok": False, "error": {"message": f"denied API_KEY={SECRET}"}}), "")
        self.tools.answers[("orca", "agent", "send")] = bad
        rc, out, err = self.cli("reply", "--session", SESSION, "--message", "hi")
        self.assertEqual(rc, 1)
        self.assertNotIn(SECRET, out + err)
        self.tools.answers[("orca", "agent", "read")] = bad
        self.assertEqual(self.cli("read", "--session", SESSION)[0], 1)
        self.tools.answers[("orca", "worktree", "create")] = bad
        rc, out, err = self.dispatch("--no-issue")
        self.assertEqual(rc, 1)
        self.assertIn("ok: false", err)
        self.assertNotIn(SECRET, out + err)

    def test_read_json_is_pure_json(self) -> None:
        payload = {"ok": True, "result": {"messages": [{"text": "line\u0085next ‮ 中文"}]}}
        self.tools.answers[("orca", "agent", "read")] = RunResult(0, json.dumps(payload), "")
        rc, out, _ = self.cli("read", "--session", SESSION, "--json")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out), payload)
        self.assertNotIn("‮", out)

    def test_terminal_fallback_names_type_and_body_file(self) -> None:
        self.tools.answers[("orca", "agent", "send")] = failure("terminal agents cannot receive agent send")
        rc, _, err = self.cli("reply", "--session", SESSION, "--message", "please retest")
        self.assertEqual(rc, 1)
        self.assertIn("--type handoff", err)
        self.assertIn("--body-file", err)
        saved = list((self.repo / ".git" / orca_handoff.OUTBOX_DIR_NAME).glob("reply-*.md"))
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0].read_text(encoding="utf-8"), "please retest")

        self.tools.answers[("orca", "worktree", "create")] = envelope({"launch": {"outcome": {"kind": "terminal", "handle": "term-1"}}})
        rc, _, err = self.dispatch("--no-issue")
        self.assertEqual(rc, 0)
        self.assertIn("orca orchestration send --on vps --to term-1 --type handoff", err)
        self.assertIn("--body-file", err)


class TestDispatchV110(Handoff):
    def test_sync_state_base_branch_is_used(self) -> None:
        write_text(self.repo / ".git" / "github-sync-state.json", json.dumps({"github_remote": "github", "github_branch": "release"}))
        rc, _, err = self.dispatch("--no-issue")
        self.assertEqual(rc, 0, err)
        create = self.tools.find("orca", "worktree", "create")[0]
        self.assertEqual(create[create.index("--base-branch") + 1], "release")
        self.assertEqual(self.ls_remote.call_args[0][1:], ("github", "release"))

    def test_missing_or_unreachable_base_branch_stops_before_the_issue(self) -> None:
        self.ls_remote.return_value = ""
        rc, _, err = self.dispatch()
        self.assertEqual(rc, 1)
        self.assertIn("Base branch 'main' does not exist", err)
        self.ls_remote.side_effect = GitError("Cannot reach remote 'github'")
        rc, _, err = self.dispatch()
        self.assertEqual(rc, 1)
        self.assertIn("Nothing was created", err)
        self.assert_nothing_created()

    def test_identity_conflict_aborts_unless_confirmed(self) -> None:
        self.tools.repos = [REMOTE_REPO, OTHER_REPO]
        rc, _, err = self.dispatch("--orca-repo", "id:r9")
        self.assertEqual(rc, 1)
        self.assertIn("acme/other", err)
        self.assert_nothing_created()
        rc, _, err = self.dispatch("--orca-repo", "id:r9", "--no-issue", "--allow-orca-repo-mismatch")
        self.assertEqual(rc, 0, err)

    def test_contradictory_flags(self) -> None:
        for args in (["--no-issue", "--issue-only"], ["--no-issue", "--issue", "7"]):
            with self.subTest(args=args):
                rc, _, err = self.dispatch(*args)
                self.assertEqual(rc, 1)
                self.assertIn("contradict", err)
        self.assert_nothing_created()

    def test_label_is_reused_and_gh_is_pinned_to_github_com(self) -> None:
        self.tools.answers[("gh", "label", "list")] = RunResult(0, json.dumps([{"name": "orca-fix"}]), "")
        with mock.patch.dict(os.environ, GH_HOST="ghe.example"):
            rc, _, err = self.dispatch()
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.tools.find("gh", "label", "create"), [])
        for argv, kwargs in self.tools.calls:
            if argv[0] == "gh":
                self.assertEqual(kwargs["env"]["GH_HOST"], "github.com", argv)

    def test_ensure_label_command(self) -> None:
        rc, out, _ = self.cli("ensure-label")
        self.assertEqual(rc, 0)
        self.assertNotIn("--force", self.tools.find("gh", "label", "create")[0])
        self.tools.answers[("gh", "label", "list")] = RunResult(0, json.dumps([{"name": "ORCA-FIX"}]), "")
        self.tools.calls.clear()
        rc, out, _ = self.cli("ensure-label")
        self.assertIn("reused unchanged", out)
        self.assertEqual(self.tools.find("gh", "label", "create"), [])
        self.assertEqual(self.cli("ensure-label", "--force")[0], 0)
        self.assertIn("--force", self.tools.find("gh", "label", "create")[0])

    def test_issue_url_must_belong_to_the_repository(self) -> None:
        self.tools.answers[("gh", "issue", "create")] = RunResult(0, "https://github.com/evil/app/issues/7\n", "")
        rc, _, err = self.dispatch()
        self.assertEqual(rc, 1)
        self.assertIn("not in github.com/acme/app", err)
        self.assertEqual(self.tools.find("orca", "worktree", "create"), [])

    def test_recovery_without_operation_id_never_prints_a_launch(self) -> None:
        self.tools.answers[("orca", "worktree", "create")] = Gemini2OrcaError("Command timed out after 600s: orca")
        rc, _, err = self.dispatch()
        self.assertEqual(rc, 1)
        self.assertIn("Issue #7 already exists", err)
        self.assertIn("worktree ps --environment vps", err)
        self.assertNotIn(" dispatch ", err.replace("dispatch again", ""))

    def test_recovery_after_issue_covers_steps_before_launch(self) -> None:
        real = orca_handoff._build_worktree_argv

        def fail_once_the_issue_exists(ctx, args, wt_name, prompt, issue_num):
            # On Windows the command-line budget check builds the argv before the Issue (with the reserved number);
            # only the launch itself, which carries the real Issue number, should fail.
            if issue_num == "7":
                raise Gemini2OrcaError("boom")
            return real(ctx, args, wt_name, prompt, issue_num)

        with mock.patch.object(orca_handoff, "_build_worktree_argv", side_effect=fail_once_the_issue_exists) as built:
            rc, _, err = self.dispatch()
        self.assertNotEqual(self.tools.find("gh", "issue", "create"), [])
        self.assertEqual([c.args[4] for c in built.call_args_list][-1], "7")
        self.assertEqual(rc, 1)
        self.assertIn("Issue #7 already exists", err)
        line = next(x for x in err.splitlines() if "orca_handoff.py" in x and " dispatch " in x)
        self.assertIn("py -3 -I" if sys.platform == "win32" else "python3 -I", line.replace("'", ""))
        self.assertIn("--issue 7", line)
        self.assertIn("--body-file=", line)
        self.assertNotIn("--retry-launch", line)
        body_file = Path(line.split("--body-file=")[1].split()[0].strip("'\""))
        self.assertEqual(body_file.read_text(encoding="utf-8"), "Steps")

    def test_prompt_limit_reserves_room_for_the_issue_before_creating_it(self) -> None:
        rc, out, err = self.dispatch("--no-issue", "--dry-run")
        self.assertEqual(rc, 0, err)
        overhead = int(out.split("Prompt      : ")[1].split(" chars")[0]) - len("Steps")
        words = "word " * ((orca_handoff.MAX_OUTBOUND_TEXT_LEN - overhead) // 5 + 1)
        body = words[: orca_handoff.MAX_OUTBOUND_TEXT_LEN - overhead - 1] + "z"  # prompt is exactly at the limit
        self.assertEqual(len(body), orca_handoff.MAX_OUTBOUND_TEXT_LEN - overhead)
        with self.subTest("fits without an Issue"):
            rc, out, err = self.cli("dispatch", "--title", "Fix bug", "--body", body, "--no-issue", "--dry-run")
            self.assertEqual(rc, 0, err)
            self.assertIn(f"Prompt      : {orca_handoff.MAX_OUTBOUND_TEXT_LEN} chars", out)
        self.tools.calls.clear()
        with mock.patch.object(orca_handoff.sys, "platform", "linux"):
            rc, _, err = self.cli("dispatch", "--title", "Fix bug", "--body", body)
        self.assertEqual(rc, 1)
        self.assertIn("room for the new Issue number", err)
        self.assertIn("exceeds safe outbound limit", err)
        self.assertNotIn("Issue #", err)
        self.assert_nothing_created()

    def test_windows_command_line_budget_is_checked_before_the_issue(self) -> None:
        body = "x " + "\U0001F600" * 16_000  # under the character limit, over the UTF-16 command-line limit
        with mock.patch.object(orca_handoff.sys, "platform", "win32"):
            rc, _, err = self.cli("dispatch", "--title", "Fix", "--body", body)
        self.assertEqual(rc, 1)
        self.assertIn("more than Windows allows", err)
        self.assert_nothing_created()

    def test_top_level_errors_are_redacted(self) -> None:
        rc, _, err = self.dispatch(f"--orca-env=-x PASSWORD={SECRET}")
        self.assertEqual(rc, 1)
        self.assertIn("Invalid orca_env", err)
        self.assertNotIn(SECRET, err)


class TestApproveV110(Handoff):
    def approve(self, *args: str) -> tuple[int, str, str]:
        return self.cli("approve", "--session", SESSION, "--message", "passed", *args)

    def sent_text(self) -> str:
        return next(a for a in self.tools.find("orca", "agent", "send")[-1] if a.startswith("--text="))

    def test_preview_must_be_active_same_base_and_present(self) -> None:
        self.write_preview(state=None)
        self.assertIn("no 'state'", self.approve("--from-preview")[2])
        self.write_preview(mirror_base_branch="develop")
        self.assertIn("base branch 'develop'", self.approve("--from-preview")[2])
        self.assertEqual(self.approve("--from-preview", "--mirror-base-branch", "develop")[0], 0)
        self.write_preview(mode="isolated_worktree", worktree_path=str(self.root / "gone"))
        self.assertIn("no longer exists", self.approve("--from-preview")[2])
        (self.root / "wt").mkdir()
        self.write_preview(mode="isolated_worktree", worktree_path=str(self.root / "wt"))
        self.assertEqual(self.approve("--from-preview")[0], 0)
        self.assertEqual(len(self.tools.find("orca", "agent", "send")), 2)

    def test_explicit_base_sha_recomputes_skipped_paths(self) -> None:
        feature = mktree_commit(
            self.repo, self.head, {"src/ok.py": "x = 1\n", ".env.prod": "A=1\n", "secrets/new\nline.txt": "s\n"}
        )
        names = git(self.repo, "ls-tree", "-r", "-z", "--name-only", feature).stdout.split(b"\x00")
        self.assertIn(b"secrets/new\nline.txt", names)  # really in the tree on every platform
        self.assertIn(b"a.txt", names)
        rc, _, err = self.approve("--verified-sha", feature, "--base-sha", self.head)
        self.assertEqual(rc, 1)
        self.assertIn("2 protected path(s)", err)
        self.assertIn("[SKIP] .env.prod", err)
        self.assertIn("[SKIP] secrets/new\\nline.txt", err)
        rc, _, err = self.approve("--verified-sha", feature, "--base-sha", self.head, "--ack-skipped")
        self.assertEqual(rc, 0, err)
        text = self.sent_text()
        self.assertIn('- "secrets/new\\nline.txt"', text)
        self.assertNotIn("new\nline", text)
        self.assertNotIn("src/ok.py", text)

    def test_explicit_base_sha_requires_local_ancestor_commits(self) -> None:
        self.assertIn("not available locally", self.approve("--verified-sha", self.head, "--base-sha", "c" * 40)[2])
        other = plumb_commit(self.repo, git_out(self.repo, "rev-parse", "HEAD~1"), {"b.txt": "b\n"})
        self.assertIn("not an ancestor", self.approve("--verified-sha", self.head, "--base-sha", other)[2])
        self.assertEqual(self.tools.find("orca", "agent", "send"), [])


class TestDoctorV110(Handoff):
    def doctor(self, *args: str) -> tuple[int, dict]:
        rc, out, err = self.cli("doctor", "--json", *args)
        return rc, json.loads(out)

    def test_ready_reports_new_fields(self) -> None:
        rc, data = self.doctor("--strict")
        self.assertEqual((rc, data["ready"], data["problems"]), (0, True, []))
        for key in ("python_isolated", "config_path", "config_source", "allow_redact_paths_count", "orca_env_reachable",
                    "orca_repo_found", "orca_repo_conflict", "mirror_base_branch_source", "gitleaks_runnable"):  # fmt: skip
            self.assertIn(key, data)
        self.assertTrue(data["orca_env_reachable"])
        self.assertEqual(self.tools.find("orca", "status", "--environment", "vps", "--json")[0][-1], "--json")

    def test_explicit_targets_are_really_probed(self) -> None:
        self.tools.answers[("orca", "status", "--environment")] = envelope({"runtime": {"reachable": False}})
        rc, data = self.doctor("--strict", "--orca-env", "vps", "--orca-repo", "id:r1")
        self.assertEqual((rc, data["ready"], data["orca_env_reachable"]), (1, False, False))
        del self.tools.answers[("orca", "status", "--environment")]
        rc, data = self.doctor("--strict", "--orca-repo", "id:nope")
        self.assertEqual((rc, data["orca_repo_found"]), (1, False))
        self.tools.repos = [REMOTE_REPO, OTHER_REPO]
        rc, data = self.doctor("--strict", "--orca-repo", "id:r9")
        self.assertEqual((rc, data["orca_repo_conflict"]), (1, True))
        self.assertEqual(self.doctor("--orca-repo", "id:r9")[0], 0)  # not strict: report only

    def test_local_runtime_must_be_reachable(self) -> None:
        self.tools.answers[("orca", "status", "--json")] = envelope({"runtime": {"reachable": False}})
        rc, data = self.doctor("--strict")
        self.assertEqual((rc, data["orca_runtime_ok"]), (1, False))

    def test_isolation_override_and_gitleaks(self) -> None:
        with mock.patch.object(orca_handoff, "is_python_isolated", return_value=False):
            rc, data = self.doctor("--strict")
        self.assertEqual((rc, data["python_isolated"]), (1, False))
        with mock.patch.dict(os.environ, GEMINI2ORCA_ALLOW_REPO_PYTHON="1"):
            rc, data = self.doctor("--strict")
            self.assertEqual((rc, data["repo_python_override"]), (1, True))
            self.assertIn("guard is OFF", self.cli("doctor")[1])
        write_text(self.repo / ".git" / "gemini2orca.local.json", '{"enable_gitleaks": true}')
        with mock.patch.object(orca_handoff, "gitleaks_status", return_value={"exe": "/bin/gitleaks", "version": ""}):
            rc, data = self.doctor("--strict")
        self.assertEqual((rc, data["gitleaks_runnable"]), (1, False))
        with mock.patch.object(orca_handoff, "gitleaks_status", return_value={"exe": "/bin/gitleaks", "version": "8.21.2"}):
            self.assertEqual(self.doctor("--strict")[0], 0)


if __name__ == "__main__":
    unittest.main()
