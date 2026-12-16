"""Isolated Git and process plumbing, state files, the repository lock and small validators.

Every Git call runs without repository hooks, fsmonitor, replace objects, terminal prompts or inherited GIT_*
redirections, so a target repository can neither run code through orca-loop nor point it at another object store.
"""

from __future__ import annotations

import atexit
import contextlib
import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator


class LoopError(Exception):
    """A clean, user-facing failure: orca-loop prints it and exits 1 without a traceback."""


class ConfigError(LoopError):
    """Invalid configuration or arguments (fail-closed)."""


class SecurityError(LoopError):
    """Outbound content or a change set failed a safety check."""


class GitError(LoopError):
    """A Git command failed or the repository is not in the expected state."""


SHA_RE = re.compile(r"[0-9a-f]{40}")
_BRANCH_RE = re.compile(r"(?![-/.])(?!.*(?:\.\.|//|/\.|\.lock$|[/.]$))[A-Za-z0-9._/-]{1,200}")
SYMLINK, GITLINK = "120000", "160000"
ABSENT = "absent"

# Inherited variables that would redirect Git to another repository, index, object store or config.
_SCRUBBED = {
    "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE", "GIT_PREFIX", "GIT_EXTERNAL_DIFF", "GIT_DIFF_OPTS",
    "GIT_CONFIG", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT", "GIT_REPLACE_REF_BASE",
    "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS", "GIT_LITERAL_PATHSPECS",
}
# Terminal control characters (and a carriage return that does not end a line) in untrusted text.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f  ‪-‮⁦-⁩]|\r(?!\n)")
_HOOKS_DIR: list[str] = []


def run(argv: list[str], *, cwd: str | Path | None = None, data: bytes | None = None,
        env: dict[str, str] | None = None, timeout: float = 600.0) -> subprocess.CompletedProcess:
    """Run a program without a shell; stdout and stderr are bytes."""
    stdin = {"input": data} if data is not None else {"stdin": subprocess.DEVNULL}
    try:
        return subprocess.run(argv, cwd=cwd, env=env, capture_output=True, timeout=timeout, shell=False, **stdin)
    except OSError as exc:
        raise LoopError(f"Cannot run {argv[0]}: {exc.strerror or exc}") from None
    except subprocess.TimeoutExpired:
        raise LoopError(f"{Path(argv[0]).name} {argv[1] if len(argv) > 1 else ''} timed out after {timeout:.0f}s.") from None


def text(data: bytes) -> str:
    return data.decode("utf-8", "surrogateescape")


def clean(value: str) -> str:
    """Escape terminal control characters in untrusted text (remote replies, diffs, file names)."""
    return _CONTROL_RE.sub(lambda m: f"\\x{ord(m.group()):02x}", value)


def mask_url(value: str) -> str:
    """Hide credentials embedded in URLs (`https://user:token@host` -> `https://***@host`)."""
    return re.sub(r"(?i)([a-z][a-z0-9+.-]*://)[^/\s@]+@", r"\1***@", value)


def command(*args: str) -> str:
    """A copy-pasteable orca-loop command line run by the trusted host Python in isolated mode."""
    python = ["py", "-3", "-I", "-B"] if sys.platform == "win32" else ["python3", "-I", "-B"]
    argv = [*python, str(Path(__file__).resolve().with_name("orca_loop.py")), *args]
    return subprocess.list2cmdline(argv) if sys.platform == "win32" else shlex.join(argv)


def _empty_hooks_dir() -> str:
    if not _HOOKS_DIR:
        path = tempfile.mkdtemp(prefix="orca_loop_nohooks_")
        atexit.register(shutil.rmtree, path, True)
        _HOOKS_DIR.append(path)
    return _HOOKS_DIR[0]


def git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        k: v for k, v in os.environ.items()
        if k.upper() not in _SCRUBBED and not k.upper().startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
    }
    env.update(GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1")
    env.setdefault("LC_ALL", "C")
    env.update(extra or {})
    return env


def git(cwd: Path, *args: str, data: bytes | None = None, env: dict[str, str] | None = None,
        check: bool = True) -> subprocess.CompletedProcess:
    argv = [
        "git", "--literal-pathspecs", "-C", str(cwd),
        "-c", f"core.hooksPath={_empty_hooks_dir()}", "-c", "core.fsmonitor=false",
        "-c", "core.quotepath=false", "-c", "commit.gpgsign=false", "-c", "color.ui=false",
        *args,
    ]
    proc = run(argv, data=data, env=git_env(env))
    if check and proc.returncode != 0:
        detail = clean(mask_url(text(proc.stderr or proc.stdout).strip()))[-800:]
        raise GitError(f"git {args[0]} failed (exit {proc.returncode}): {detail}")
    return proc


def out(cwd: Path, *args: str, **kwargs) -> str:
    return text(git(cwd, *args, **kwargs).stdout).strip()


@dataclass(frozen=True)
class Repo:
    root: Path
    git_dir: Path
    common_dir: Path


def open_repo(path: str = "") -> Repo:
    start = Path(path or os.getcwd()).resolve()
    if not start.is_dir():
        raise GitError(f"Repository path does not exist: {start}")
    args = ("rev-parse", "--path-format=absolute", "--show-toplevel", "--git-dir", "--git-common-dir")
    proc = git(start, *args, check=False)
    lines = text(proc.stdout).splitlines()
    if proc.returncode != 0 or len(lines) != 3:
        raise GitError(f"'{start}' is not inside a Git work tree (Git 2.31 or newer is required).")
    root, git_dir, common_dir = (Path(line).resolve() for line in lines)
    return Repo(root, git_dir, common_dir)


def repo_python(root: Path) -> str:
    """`label=path` when this interpreter lives inside the target repository (e.g. its .venv), else ''."""
    for label, value in (("sys.executable", sys.executable), ("sys.prefix", sys.prefix)):
        for candidate in {Path(os.path.abspath(value)), Path(value).resolve()} if value else ():
            if candidate == root or root in candidate.parents:
                return f"{label}={candidate}"
    return ""


def check_python(root: Path) -> None:
    found = repo_python(root)
    if found:
        raise SecurityError(
            f"Refusing to run with the repository's own Python ({found}). Use the host Python: "
            "python3 -I -B <skill>/scripts/orca_loop.py (Windows: py -3 -I -B)."
        )


@contextlib.contextmanager
def lock(repo: Repo, cmd: str) -> Iterator[None]:
    """Exclusive `<git-common-dir>/orca-loop.lock`; a stale lock is reported, never taken over."""
    path = repo.common_dir / "orca-loop.lock"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise LoopError(
            f"Another orca-loop command holds {path} ({_lock_owner(path)}). "
            "If no orca-loop command is running any more, confirm that and delete the file."
        ) from None
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"pid": os.getpid(), "host": socket.gethostname(), "ts": int(time.time()), "cmd": cmd}, fh)
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            path.unlink()


def _lock_owner(path: Path) -> str:
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
        since = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(info["ts"])))
        return f"pid {info['pid']} on {info['host']}, '{info['cmd']}' since {since}"
    except (OSError, ValueError, KeyError, TypeError):
        return "owner unknown"


def write_json(path: Path, data: dict) -> None:
    """Atomically replace `path` with `data` as JSON."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def full_sha(value: str, label: str) -> str:
    sha = (value or "").strip().lower()
    if not SHA_RE.fullmatch(sha):
        raise ConfigError(f"{label} must be a full 40-hex commit SHA (got {clean(value or '<empty>')!r}).")
    return sha


def branch_name(value: str, label: str = "branch") -> str:
    name = (value or "").strip()
    if not _BRANCH_RE.fullmatch(name):
        raise ConfigError(f"Invalid {label} name {clean(name)!r}.")
    return name


def head(repo: Repo) -> str:
    return out(repo.root, "rev-parse", "--verify", "HEAD^{commit}")


def current_branch(repo: Repo) -> str:
    """The checked-out branch, or '' when HEAD is detached."""
    proc = git(repo.root, "symbolic-ref", "-q", "--short", "HEAD", check=False)
    return text(proc.stdout).strip() if proc.returncode == 0 else ""


def tree_of(repo: Repo, rev: str) -> str:
    return out(repo.root, "rev-parse", "--verify", f"{rev}^{{tree}}")


def is_ancestor(repo: Repo, ancestor: str, descendant: str) -> bool:
    proc = git(repo.root, "merge-base", "--is-ancestor", ancestor, descendant, check=False)
    if proc.returncode > 1:
        raise GitError(f"Cannot compare {ancestor} and {descendant}: {clean(text(proc.stderr)).strip()}")
    return proc.returncode == 0


def ls_remote(repo: Repo, remote: str, branch: str) -> str:
    """Tip of refs/heads/<branch> on `remote` ('' when it does not exist); GitError when unreachable."""
    ref = f"refs/heads/{branch_name(branch)}"
    proc = git(repo.root, "ls-remote", "--", remote, ref, check=False)
    if proc.returncode != 0:
        detail = clean(mask_url(text(proc.stderr).strip()))[-400:]
        raise GitError(f"Cannot reach remote '{mask_url(remote)}': {detail}")
    for line in text(proc.stdout).splitlines():
        sha, _, name = line.partition("\t")
        if name == ref:
            return sha
    return ""


def fetch(repo: Repo, remote: str, branch: str) -> str:
    """Fetch `branch` from `remote` into refs/remotes/<remote>/<branch> and return its tip."""
    branch = branch_name(branch)
    refspec = f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}"
    git(repo.root, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head",
        "--", remote, refspec)
    return out(repo.root, "rev-parse", "--verify", f"refs/remotes/{remote}/{branch}^{{commit}}")


def ls_tree(repo: Repo, treeish: str) -> dict[str, tuple[str, str]]:
    """{path: (mode, oid)} for every entry of `treeish` (submodules appear as mode 160000)."""
    entries = {}
    for record in git(repo.root, "ls-tree", "-r", "-z", "--full-tree", treeish).stdout.split(b"\0"):
        if record:
            meta, _, path = record.partition(b"\t")
            mode, _kind, oid = text(meta).split()
            entries[text(path)] = (mode, oid)
    return entries


def diff_entries(repo: Repo, a: str, b: str) -> list[tuple[str, str, str, str]]:
    """(status, old_mode, new_mode, path) for every path that differs between tree-ish `a` and `b`."""
    fields = git(repo.root, "diff-tree", "-r", "-z", "--no-renames", a, b).stdout.split(b"\0")
    entries = []
    for meta, path in zip(fields[0::2], fields[1::2]):
        old_mode, new_mode, _old, _new, status = text(meta).lstrip(":").split()
        entries.append((status, old_mode, new_mode, text(path)))
    return entries


def local_entries(repo: Repo) -> set[str]:
    """Paths with staged, unstaged, untracked or ignored content; whole directories end with '/'."""
    raw = git(repo.root, "status", "--porcelain=v1", "-z", "--no-renames", "--ignored=matching",
              "--untracked-files=normal").stdout
    return {text(record[3:]) for record in raw.split(b"\0") if record}


def overlaps(paths: list[str], entries: set[str]) -> list[str]:
    """The `paths` that are, contain or sit inside one of the local `entries`."""
    hits = []
    for path in paths:
        for entry in (e.rstrip("/") for e in entries):
            if entry == path or path.startswith(entry + "/") or entry.startswith(path + "/"):
                hits.append(path)
                break
    return sorted(hits)


def file_state(root: Path, rel: str) -> str:
    """sha256 of a regular file, or a marker for an absent path, a directory or a symlink."""
    path = root / rel
    if path.is_symlink():
        return "symlink"
    if path.is_dir():
        return "dir"
    if not path.exists():
        return ABSENT
    return hashlib.sha256(path.read_bytes()).hexdigest()
