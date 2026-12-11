"""Shared hermetic Git fixtures (real repositories, no network, no user configuration)."""

from __future__ import annotations

import atexit
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PLUGIN_ROOT / "scripts"
SYNC_SCRIPT = SCRIPTS_DIR / "sync_mirror.py"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

# Neither ~/.gitconfig, /etc/gitconfig nor ~/.gemini/config of the host may influence results.
_HOME = tempfile.mkdtemp(prefix="g2o_test_home_")
atexit.register(shutil.rmtree, _HOME, ignore_errors=True)
for _key in [k for k in os.environ if k.startswith("GIT_")]:
    del os.environ[_key]
os.environ.update(
    HOME=_HOME,
    USERPROFILE=_HOME,
    XDG_CONFIG_HOME=str(Path(_HOME) / ".config"),
    GIT_CONFIG_NOSYSTEM="1",
    GIT_AUTHOR_NAME="Test User",
    GIT_AUTHOR_EMAIL="test@example.com",
    GIT_COMMITTER_NAME="Test User",
    GIT_COMMITTER_EMAIL="test@example.com",
)

# Assembled at runtime so that no scanner mistakes this repository for leaking a credential.
SECRET = "Prod" + "LiveSecret" + "998877"
SECRET_LINE = f'API_KEY = "{SECRET}"'

Change = "tuple[str, bytes] | bytes | str | None"


def git(cwd: Path, *args: str, check: bool = True, input_bytes: bytes | None = None, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        input=input_bytes,
        stdin=subprocess.DEVNULL if input_bytes is None else None,
        capture_output=True,
        shell=False,
        env={**os.environ, **(env or {})},
    )
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed in {cwd}: {proc.stderr.decode('utf-8', errors='replace')}")
    return proc


def git_out(cwd: Path, *args: str, **kwargs) -> str:
    return git(cwd, *args, **kwargs).stdout.decode("utf-8").strip()


def run_sync(repo: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    """Run the CLI the way users do: separate isolated process, no bytecode written to the plugin."""
    return subprocess.run(
        [sys.executable, "-I", "-B", str(SYNC_SCRIPT), *args, "--repo-path", str(repo)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        env={**os.environ, **(env or {})},
    )


def call_main(module, argv: list[str]) -> tuple[int, str, str]:
    """Run a CLI in-process so tests can inject faults at precise points."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = module.main(argv)
    return rc, out.getvalue(), err.getvalue()


def init_repo(path: Path, branch: str = "main") -> None:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-b", branch)


def init_bare(path: Path, branch: str = "main") -> None:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "--bare", "-b", branch)


def plumb_commit(repo: Path, parent: str, changes: dict, message: str = "change") -> str:
    """Create a commit from {path: bytes | str | (mode, bytes) | None} without touching a worktree.

    Works in bare repositories and creates symlinks, modes and odd names on every platform.
    """
    with tempfile.TemporaryDirectory() as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        git(repo, "read-tree", parent, env=env)
        removed, added = [], []
        for path, value in changes.items():
            raw = path if isinstance(path, bytes) else path.encode("utf-8")
            if value is None:
                removed.append(b"0 " + b"0" * 40 + b"\t" + raw + b"\x00")
                continue
            mode, data = value if isinstance(value, tuple) else ("100644", value)
            data = data.encode("utf-8") if isinstance(data, str) else data
            oid = git(repo, "hash-object", "-w", "--stdin", input_bytes=data).stdout.strip()
            added.append(mode.encode() + b" " + oid + b"\t" + raw + b"\x00")
        git(repo, "update-index", "-z", "--index-info", input_bytes=b"".join(removed + added), env=env)
        tree = git_out(repo, "write-tree", env=env)
    return git_out(repo, "commit-tree", tree, "-p", parent, "-m", message)


def push_remote(bare: Path, branch: str, changes: dict, *, base: str = "main", message: str = "remote change") -> str:
    """Add a commit on `branch` directly in the bare remote (branching from `base` if new)."""
    ref = f"refs/heads/{branch}"
    existing = git(bare, "rev-parse", "--verify", "--quiet", ref, check=False).stdout.decode().strip()
    sha = plumb_commit(bare, existing or git_out(bare, "rev-parse", f"refs/heads/{base}"), changes, message)
    git(bare, "update-ref", ref, sha)
    return sha


def commit_local(repo: Path, changes: dict, message: str = "local change") -> str:
    """Commit in a clean local repository and bring its worktree along."""
    sha = plumb_commit(repo, git_out(repo, "rev-parse", "HEAD"), changes, message)
    git(repo, "reset", "--hard", sha)
    return sha


def tree_map(repo: Path, treeish: str) -> dict[str, tuple[str, str]]:
    out = {}
    for rec in git(repo, "ls-tree", "-r", "-z", treeish).stdout.split(b"\x00"):
        if rec:
            meta, _, path = rec.partition(b"\t")
            mode, _, oid = meta.decode().split()
            out[path.decode("utf-8")] = (mode, oid)
    return out


class DualRemoteCase(unittest.TestCase):
    """Internal `origin` + sanitized `github` mirror, both local bare repositories, already initialized."""

    init_mirror = True

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.origin_bare = self.root / "origin.git"
        self.github_bare = self.root / "github.git"
        self.local = self.root / "local repo"
        init_bare(self.origin_bare)
        init_bare(self.github_bare)
        init_repo(self.local)
        git(self.local, "remote", "add", "origin", str(self.origin_bare))
        git(self.local, "remote", "add", "github", str(self.github_bare))
        self.lines = [f"line {i}\n" for i in range(1, 41)]
        git(self.local, "commit", "--allow-empty", "-m", "root")
        commit_local(
            self.local,
            {
                ".gitignore": ".env\n*.ignored_local\n",
                "app.py": "print('v1')\n",
                "conf.py": "".join(self.lines),
                "to_delete.txt": "remove me later\n",
                "tool.sh": ("100755", "#!/bin/sh\necho hi\n"),
                "backend/.env": "SECRET=never_push_this\n",
            },
            "initial",
        )
        (self.local / ".env").write_text("LOCAL_ONLY=keep_me_safe\n", encoding="utf-8")
        if self.init_mirror:
            self.ok("init-mirror", "--execute")

    def sync(self, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        return run_sync(self.local, *args, env=env)

    def ok(self, *args: str) -> str:
        res = self.sync(*args)
        self.assertEqual(res.returncode, 0, f"{args}\n{res.stdout}\n{res.stderr}")
        return res.stdout + res.stderr

    def fail_with(self, expected: str, *args: str) -> str:
        res = self.sync(*args)
        out = res.stdout + res.stderr
        self.assertEqual(res.returncode, 1, f"{args}\n{out}")
        self.assertIn(expected, out)
        self.assertNotIn("Traceback", out)
        return out

    def state(self) -> dict:
        return json.loads((self.local / ".git" / "github-sync-state.json").read_text(encoding="utf-8"))

    def mirror_tip(self) -> str:
        return git_out(self.github_bare, "rev-parse", "refs/heads/main")

    def porcelain(self) -> str:
        return git_out(self.local, "status", "--porcelain")

    def mirror_text(self, path: str) -> str:
        return git(self.github_bare, "show", f"main:{path}").stdout.decode("utf-8")

    def assert_env_intact(self) -> None:
        self.assertEqual((self.local / ".env").read_text(encoding="utf-8"), "LOCAL_ONLY=keep_me_safe\n")

    def write_config(self, **values) -> None:
        (self.local / ".git" / "gemini2orca.local.json").write_text(json.dumps(values), encoding="utf-8")
