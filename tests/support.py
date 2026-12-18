"""Hermetic test fixtures: real Git repositories, a fake Orca and a fake gitleaks, no network.

The real gitleaks binary is exercised by tests/verify_gitleaks_integration.py; here a small in-process fake stands in for
it so the offline suite runs identically on Windows, macOS and Linux with zero skips.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "orca-loop" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import orca  # noqa: E402
import orca_loop  # noqa: E402
import scan  # noqa: E402

for _key in [k for k in os.environ if k.startswith("GIT_")]:
    del os.environ[_key]
os.environ.update(
    GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="Test User", GIT_AUTHOR_EMAIL="test@example.com",
    GIT_COMMITTER_NAME="Test User", GIT_COMMITTER_EMAIL="test@example.com",
)

# Assembled at runtime so that no scanner mistakes this file for a leak.
CANARY = "ORCA_LOOP" + "_FAKE_" + "LEAK_7Q2W9E"


def git(cwd: Path, *args: str, data: bytes | None = None, env: dict | None = None) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args], input=data, capture_output=True, env={**os.environ, **(env or {})})
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)}: {proc.stderr.decode(errors='replace')}")
    return proc.stdout.decode().strip()


def write(path: Path, content: str | bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode() if isinstance(content, str) else content)
    return path


class FakeGitleaks:
    """Finds CANARY in stdin or in the files of a `dir` scan and writes a gitleaks-style JSON report."""

    def __init__(self) -> None:
        self.version, self.calls, self.scanned = "8.30.1", [], []

    def find(self, conf=None) -> tuple[str, str]:
        configured = getattr(conf, "gitleaks_bin", None) if conf is not None else None
        exe = str(configured) if configured else "/fake/gitleaks"
        return (exe, self.version) if self.version else ("", "")

    def run(self, argv: list[str], data: bytes | None, cwd: str) -> subprocess.CompletedProcess:
        self.calls.append(argv)
        if argv[1] == "stdin":
            texts = {"": data.decode()}
        else:
            root = Path(argv[2])
            texts = {str(p): p.read_text(errors="ignore") for p in root.rglob("*") if p.is_file()}
            self.scanned.append(sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()))
        findings = [{"RuleID": "fake-canary", "File": f, "StartLine": 1} for f, t in texts.items() if CANARY in t]
        Path(argv[argv.index("--report-path") + 1]).write_text(json.dumps(findings), encoding="utf-8")
        return subprocess.CompletedProcess(argv, 42 if findings else 0, b"", b"")


class FakeOrca:
    """Canned `orca ... --json` answers keyed by the first two words; records every call."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.inputs: list[bytes | None] = []
        launch = {"outcome": {"kind": "structured", "sessionId": "orca_session_id:s-1"}, "receipt": {"requestId": "req-1"}}
        self.answers: dict[str, tuple[int, object]] = {
            "status": (0, {"ok": True, "result": {"runtime": {"reachable": True}}}),
            "environment list": (0, {"ok": True, "result": {"environments": [{"name": "devbox", "id": "env-1"}]}}),
            "repo list": (0, {"ok": True, "result": {"repos": [
                {"id": "r1", "displayName": "app", "gitRemoteIdentity": {"remoteUrl": "https://github.com/acme/app.git"}},
                {"id": "r2", "displayName": "other", "gitRemoteIdentity": {"remoteUrl": "git@github.com:acme/other.git"}},
            ]}}),
            "worktree create": (0, {"ok": True, "result": {"launch": launch, "worktree": {"branch": "refs/heads/feat-x"}}}),
            "agent wait": (0, {"ok": True, "result": {"status": "done"}}),
            "agent read": (0, {"ok": True, "result": {"state": "idle", "entries": [{"kind": "message", "role": "assistant", "text": "done"}]}}),
            "agent show": (0, {"ok": True, "result": {"address": "term_resolved_1"}}),
            "agent send": (0, {"ok": True, "result": {"receipt": {"requestId": "req-2"}}}),
            "terminal read": (0, {"ok": True, "result": {"output": "terminal transcript ok"}}),
            "orchestration send": (0, {"ok": True, "result": {"messageId": "msg-99"}}),
            "worktree ps": (0, "feat-x  agent idle"),
        }

    def __call__(self, argv: list[str], timeout: float = 180, data: bytes | None = None) -> subprocess.CompletedProcess:
        self.calls.append(argv[1:])
        self.inputs.append(data)
        rc, payload = self.answers["status" if argv[1] == "status" else " ".join(argv[1:3])]
        out = payload if isinstance(payload, str) else json.dumps(payload)
        return subprocess.CompletedProcess(argv, rc, out.encode(), b"")

    def find(self, *words: str) -> list[list[str]]:
        return [c for c in self.calls if c[:len(words)] == list(words)]


class RepoCase(unittest.TestCase):
    """A work tree `repo` whose sole remote `origin` is a bare repository at <tmp>/acme/app.git."""

    real_gitleaks = False  # verify_gitleaks_integration.py runs the real binary

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="orca_loop_", ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        home = self.tmp / "home"
        env = mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home), "XDG_CONFIG_HOME": str(home / ".config")})
        env.start()
        self.addCleanup(env.stop)
        for key in ("ORCA_LOOP_CONFIG", "ORCA_EXE"):
            os.environ.pop(key, None)
        self.gitleaks, self.orca = FakeGitleaks(), FakeOrca()
        fakes = [mock.patch.object(orca, "find_orca", lambda: "orca"), mock.patch.object(orca, "_run", self.orca)]
        if not self.real_gitleaks:
            fakes += [mock.patch.object(scan, "find_gitleaks", self.gitleaks.find), mock.patch.object(scan, "_run_gitleaks", self.gitleaks.run)]
        for patch in fakes:
            patch.start()
            self.addCleanup(patch.stop)
        self.origin = self.tmp / "acme" / "app.git"
        self.repo = self.tmp / "work repo"
        git(self.tmp, "init", "--bare", "-b", "main", str(self.origin))
        git(self.tmp, "init", "-b", "main", str(self.repo))
        git(self.repo, "remote", "add", "origin", str(self.origin))
        self.commit({".gitignore": ".env\nnode_modules/\n", "app.py": "print('v1')\n", "docs/guide.md": "guide\n"}, "initial")
        git(self.repo, "push", "-q", "origin", "main")
        write(self.repo / ".env", "LOCAL_ONLY=keep\n")

    def commit(self, files: dict, message: str = "change") -> str:
        for rel, content in files.items():
            if content is None:
                git(self.repo, "rm", "-q", "--", rel)
            else:
                write(self.repo / rel, content)
                git(self.repo, "add", "-f", "--", rel)
        git(self.repo, "commit", "-q", "-m", message)
        return git(self.repo, "rev-parse", "HEAD")

    def remote_commit(self, bare: Path, branch: str, files: dict, start: str = "main") -> str:
        """Commit `files` ({path: text | (mode, text) | None}) onto `branch` directly in a bare repository."""
        exists = subprocess.run(["git", "-C", str(bare), "rev-parse", "-q", "--verify", f"refs/heads/{branch}"], capture_output=True)
        parent = exists.stdout.decode().strip() or git(bare, "rev-parse", f"refs/heads/{start}")
        index = {"GIT_INDEX_FILE": str(self.tmp / "plumb.index")}
        git(bare, "read-tree", parent, env=index)
        records = []
        for rel, value in files.items():
            mode, content = value if isinstance(value, tuple) else ("100644", value)
            if value is None:
                records.append(f"0 {'0' * 40}\t{rel}\n")
            elif mode == "160000":
                records.append(f"{mode} {content}\t{rel}\n")
            else:
                records.append(f"{mode} {git(bare, 'hash-object', '-w', '--stdin', data=content.encode())}\t{rel}\n")
        git(bare, "update-index", "--index-info", data="".join(records).encode(), env=index)
        sha = git(bare, "commit-tree", git(bare, "write-tree", env=index), "-p", parent, "-m", f"{branch} work")
        git(bare, "update-ref", f"refs/heads/{branch}", sha)
        return sha

    def cli(self, *args: str) -> tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = orca_loop.main([*args, "--repo-path", str(self.repo)])
        return rc, out.getvalue() + err.getvalue()

    def ok(self, *args: str) -> str:
        rc, output = self.cli(*args)
        self.assertEqual(rc, 0, output)
        return output

    def fails(self, expected: str, *args: str, rc: int = 1) -> str:
        code, output = self.cli(*args)
        self.assertEqual(code, rc, output)
        self.assertIn(expected, output)
        self.assertNotIn("Traceback", output)
        return output

    def project_config(self, **values) -> None:
        write(self.repo / ".git" / "orca-loop.local.json", json.dumps(values))

    def head(self) -> str:
        return git(self.repo, "rev-parse", "HEAD")
