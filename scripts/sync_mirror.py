#!/usr/bin/env python3
"""Gemini2Orca: Cross-platform sanitized mirror sync & transactional preview CLI.

Pure Python 3 standard library only (Windows / macOS / Linux).

Design invariants:
- What is scanned is what is pushed: a candidate tree is assembled from fixed (mode, oid) pairs of one
  resolved commit, compared with the fetched mirror tip, scanned, committed and pushed as that exact tree.
- Patches are generated from two filtered trees, never from path arguments, and their path set is verified.
- Write commands hold the repository lock and re-read state, branch and preview records inside it.
- A recovery record is written before the workspace is touched, so every interruption can be rolled back.
- Removal works on directory entries and never follows symlinks.
- Rollback only ever touches the paths a patch changed, and refuses to overwrite edits made after the patch
  (unless forced, in which case the edited files are backed up first).
"""

from __future__ import annotations

import argparse
import contextlib
import difflib
import hashlib
import os
import posixpath
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, NamedTuple

# Ensure sibling modules resolve cleanly even under `python -I` (isolated mode).
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from common import (  # noqa: E402
    CONFIG_ENV_VAR,
    PREVIEW_FILE_NAME,
    ConfigError,
    Gemini2OrcaError,
    GitError,
    LoadedConfig,
    RepoContext,
    RepoLock,
    SecurityError,
    SyncTargets,
    assert_single_verifiable_push_target,
    atomic_write_json,
    configure_stdio_utf8,
    ensure_trusted_python,
    get_current_branch,
    get_head_sha,
    git_argv,
    git_env,
    load_config,
    read_json_record,
    read_preview_state,
    redact_diagnostics,
    resolve_repo_context,
    resolve_sync_targets,
    run_git,
    safe_display,
    strip_url_credentials,
    validate_branch_name,
    validate_sha,
)
from sanitize import (  # noqa: E402
    Finding,
    _path_variants,
    assert_sanitized_text,
    compile_path_patterns,
    decode_text_blob,
    is_blocked_path,
    is_high_risk_preview_path,
    load_allowlist,
    redact_for_display,
    run_required_gitleaks,
    scan_blob_change,
    scan_text,
)

GITLINK_MODE = "160000"
SYMLINK_MODE = "120000"
# `-c color.ui=false` does not override color.diff=always, so every diff carries explicit flags.
SAFE_DIFF_FLAGS = ("--no-color", "--no-ext-diff", "--no-textconv")
# POSIX ELOOP limit: longer chains (or cycles) are refused.
MAX_SYMLINK_HOPS = 40
# Git LFS pointer files are at most 1024 bytes; larger blobs are never read to look for one.
LFS_POINTER_MAX_BYTES = 1024
LFS_POINTER_PREFIX = b"version https://git-lfs.github.com/spec/"
# Single blobs larger than this are refused instead of being read into memory.
DEFAULT_MAX_BLOB_BYTES = 512 * 1024 * 1024
# Review renders decoded text diffs only up to this size.
REVIEW_DECODE_MAX_BYTES = 8 * 1024 * 1024
PREVIEW_REF_PREFIX = "refs/gemini2orca/preview/"
BACKUP_DIR_NAME = "gemini2orca-backup"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _pick_first(*values: Any) -> str:
    for v in values:
        if v is not None and str(v).strip():
            return str(v).strip()
    return ""


def _validate_tx_id(value: str, field_name: str) -> str:
    val = (value or "").strip()
    if val and not re.fullmatch(r"[0-9a-f]{8,64}", val):
        raise ConfigError(f"FAIL-CLOSED: invalid {field_name}: '{safe_display(val)}'.")
    return val


def _full_sha_arg(value: str, flag: str) -> str:
    """'' when not given; otherwise a complete 40- (or 64-) character object ID. Abbreviations are refused."""
    val = (value or "").strip()
    if not val:
        return ""
    if not re.fullmatch(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?", val):
        raise ConfigError(
            f"{flag} needs the full 40-character SHA printed by `sync_mirror.py review` (got '{safe_display(val)}'); "
            "abbreviated SHAs are refused because they can match a different commit."
        )
    return val.lower()


def _preview_list(items: Iterable[str], limit: int = 10) -> str:
    items = list(items)
    more = f" (+{len(items) - limit} more)" if len(items) > limit else ""
    return ", ".join(safe_display(i) for i in items[:limit]) + more


# ---------------------------------------------------------------------------
# Git object access (fixed object IDs, NUL-delimited, no path arguments)
# ---------------------------------------------------------------------------


class TreeEntry(NamedTuple):
    mode: str
    oid: str


class DeltaEntry(NamedTuple):
    status: str  # A / M / T / D
    path: str
    old: TreeEntry | None
    new: TreeEntry | None

    @property
    def is_gitlink(self) -> bool:
        return any(e is not None and e.mode == GITLINK_MODE for e in (self.old, self.new))


def _validate_rel_repo_path(rel_path: str) -> str:
    norm = rel_path.replace("\\", "/")
    if not norm or norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        raise SecurityError(f"Unsafe absolute path in Git tree/delta: '{safe_display(rel_path)}'")
    if any(p in ("..", ".", "") for p in norm.split("/")):
        raise SecurityError(f"Unsafe relative path traversal in Git tree/delta: '{safe_display(rel_path)}'")
    return norm


# Windows device names are reserved with any extension (`NUL.txt`, `com1.log`), in any letter case.
_WINDOWS_RESERVED_RE = re.compile(r"^(?:con|prn|aux|nul|conin\$|conout\$|com[1-9¹²³]|lpt[1-9¹²³])$", re.IGNORECASE)
# The 8.3 short name Windows gives `.git` (and other names starting with "git").
_GIT_SHORT_NAME_RE = re.compile(r"^git~\d+$", re.IGNORECASE)


def _is_git_dir_name(component: str) -> bool:
    """True for `.git` and every spelling a filesystem could resolve to it (case, NFKC, zero-width, `.git.`, `GIT~1`)."""
    for variant in _path_variants(component):
        for part in variant.split("/"):
            low = part.lower()
            if low == ".git" or _GIT_SHORT_NAME_RE.match(low):
                return True
    return False


def _check_portable_component(component: str, path: str) -> None:
    shown = safe_display(path)
    if ":" in component:
        raise SecurityError(
            f"UNSUPPORTED PATH: '{shown}' contains ':' (a drive prefix or NTFS stream on Windows). Rename the file."
        )
    if component != component.rstrip(". "):
        raise SecurityError(
            f"UNSUPPORTED PATH: '{shown}' has a component ending in a dot or space, which Windows silently drops. Rename it."
        )
    if _WINDOWS_RESERVED_RE.match(component.split(".", 1)[0].rstrip(" ")):
        raise SecurityError(f"UNSUPPORTED PATH: '{shown}' uses a reserved Windows device name. Rename the file.")
    if _is_git_dir_name(component):
        raise SecurityError(f"UNSUPPORTED PATH: '{shown}' names the Git directory. Refusing to handle it.")


def _decode_git_path(raw: bytes) -> str:
    """Decode a Git path losslessly; names that cannot round-trip on all platforms are rejected."""
    try:
        path = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SecurityError(
            f"UNSUPPORTED PATH: {raw!r} is not valid UTF-8. Rename the file; it cannot be synchronized safely."
        ) from exc
    if "\\" in path:
        raise SecurityError(
            f"UNSUPPORTED PATH: '{safe_display(path)}' contains a backslash, which is a separator on Windows. Rename the file."
        )
    norm = _validate_rel_repo_path(path)
    for component in norm.split("/"):
        _check_portable_component(component, norm)
    return norm


def _name_collisions(paths: Iterable[str], changed: set[str]) -> list[list[str]]:
    """Groups of paths that one case-insensitive or Unicode-normalizing filesystem stores as the same name.

    Only groups that involve a changed path are returned, so collisions that already existed do not block.
    """
    groups: dict[str, list[str]] = {}
    for path in paths:
        groups.setdefault(unicodedata.normalize("NFC", path).casefold(), []).append(path)
    return [sorted(g) for g in groups.values() if len(g) > 1 and any(p in changed for p in g)]


def _assert_no_name_collisions(paths: Iterable[str], changed: set[str], label: str) -> None:
    hits = _name_collisions(paths, changed)
    if hits:
        shown = "; ".join(" <-> ".join(safe_display(p) for p in g) for g in hits[:10])
        raise SecurityError(
            f"NAME COLLISION ABORT ({label}): these paths are the same file on Windows/macOS "
            f"(case or Unicode normalization differs only): {shown}. Rename one of them."
        )


def _split_nul(raw: bytes) -> list[bytes]:
    return [t for t in raw.split(b"\x00") if t]


def _tree_entry(mode: str, oid: str) -> TreeEntry:
    """Normalize historical file modes such as 100664 the way Git's index does."""
    if mode.startswith("100"):
        mode = "100755" if int(mode, 8) & 0o100 else "100644"
    return TreeEntry(mode, oid)


def _list_tree(repo_root: Path, treeish: str, *, strict: bool = True) -> dict[str, TreeEntry]:
    """Path -> entry. Non-strict listings tolerate unsupported names and are only used for lookups."""
    raw = run_git(repo_root, ["ls-tree", "-r", "-z", "--full-tree", treeish], binary=True).stdout
    out: dict[str, TreeEntry] = {}
    for rec in _split_nul(raw):
        meta, _, path = rec.partition(b"\t")
        mode, _type, oid = meta.decode("ascii").split()
        name = _decode_git_path(path) if strict else path.decode("utf-8", errors="surrogateescape")
        out[name] = _tree_entry(mode, oid)
    return out


def _list_index(repo_root: Path) -> dict[str, TreeEntry]:
    """Stage-0 index entries; unmerged paths are absent."""
    raw = run_git(repo_root, ["ls-files", "-s", "-z"], binary=True).stdout
    out: dict[str, TreeEntry] = {}
    for rec in _split_nul(raw):
        meta, _, path = rec.partition(b"\t")
        mode, oid, stage = meta.decode("ascii").split()
        if stage == "0":
            out[path.decode("utf-8", errors="surrogateescape")] = TreeEntry(mode, oid)
    return out


def _list_unmerged(repo_root: Path) -> list[str]:
    raw = run_git(repo_root, ["ls-files", "-u", "-z"], binary=True).stdout
    return sorted({rec.partition(b"\t")[2].decode("utf-8", errors="replace") for rec in _split_nul(raw)})


def _list_paths(repo_root: Path, *flags: str) -> list[str]:
    raw = run_git(repo_root, ["ls-files", *flags, "-z"], binary=True).stdout
    return sorted(t.decode("utf-8", errors="surrogateescape") for t in _split_nul(raw))


def _delta_between(old: dict[str, TreeEntry], new: dict[str, TreeEntry]) -> list[DeltaEntry]:
    out: list[DeltaEntry] = []
    for path in sorted(old.keys() | new.keys()):
        a, b = old.get(path), new.get(path)
        if a == b:
            continue
        if a is None:
            status = "A"
        elif b is None:
            status = "D"
        else:
            status = "M" if a.mode[:2] == b.mode[:2] else "T"
        out.append(DeltaEntry(status, path, a, b))
    return out


def _get_delta_entries(repo_root: Path, from_ref: str, to_ref: str) -> list[DeltaEntry]:
    raw = run_git(
        repo_root,
        ["diff-tree", "-r", "-z", "--raw", "--no-abbrev", "--no-renames", *SAFE_DIFF_FLAGS, from_ref, to_ref],
        binary=True,
    ).stdout
    tokens = raw.split(b"\x00")
    out: list[DeltaEntry] = []
    for meta, path in zip(tokens[0::2], tokens[1::2]):
        old_mode, new_mode, old_oid, new_oid, status = meta.decode("ascii").lstrip(":").split()
        out.append(
            DeltaEntry(
                status[0],
                _decode_git_path(path),
                _tree_entry(old_mode, old_oid) if status[0] != "A" else None,
                _tree_entry(new_mode, new_oid) if status[0] != "D" else None,
            )
        )
    return out


def _env_number(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    if not 0 < value < float("inf"):
        raise ConfigError(f"{name} must be a positive number.")
    return value


class BlobReader:
    """One long-lived `git cat-file --batch` process instead of one process per file.

    Every read is bounded in time (GEMINI2ORCA_CMD_TIMEOUT) and size (GEMINI2ORCA_MAX_BLOB_BYTES), so a
    stalled Git process or a huge blob can neither hang the command nor exhaust memory.
    """

    def __init__(self, repo_root: Path, *, timeout: float | None = None, max_bytes: int | None = None) -> None:
        self._repo_root = repo_root
        self._proc: subprocess.Popen[bytes] | None = None
        self._timeout = timeout if timeout is not None else _env_number("GEMINI2ORCA_CMD_TIMEOUT", 600.0)
        self._max_bytes = (
            max_bytes if max_bytes is not None else int(_env_number("GEMINI2ORCA_MAX_BLOB_BYTES", DEFAULT_MAX_BLOB_BYTES))
        )
        self._timed_out = False
        self._deadline = 0.0  # monotonic time by which the current read must finish (0 = idle)
        self._stopped: threading.Event | None = None

    def __enter__(self) -> "BlobReader":
        return self

    def _watchdog(self, proc: subprocess.Popen[bytes], stopped: threading.Event) -> None:
        """One thread per process (not per read): kills cat-file when a read overruns its deadline."""
        while not stopped.wait(0.2):
            deadline = self._deadline
            if deadline and time.monotonic() > deadline:
                self._timed_out = True
                with contextlib.suppress(OSError):
                    proc.kill()
                return

    def _stop(self) -> None:
        proc, self._proc = self._proc, None
        if self._stopped is not None:
            self._stopped.set()
            self._stopped = None
        if proc is None:
            return
        for stream in (proc.stdin, proc.stdout):
            with contextlib.suppress(OSError):
                if stream is not None:
                    stream.close()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

    def sizes(self, oids: Iterable[str]) -> dict[str, int]:
        """Object sizes from one `cat-file --batch-check` call; nothing is read."""
        wanted = sorted(set(oids))
        if not wanted:
            return {}
        raw = run_git(
            self._repo_root, ["cat-file", "--batch-check"], input_data="".join(o + "\n" for o in wanted), timeout=self._timeout
        ).stdout
        out: dict[str, int] = {}
        for line in raw.splitlines():
            parts = line.split()
            if len(parts) == 3 and parts[2].isdigit():
                out[parts[0]] = int(parts[2])
        missing = [o for o in wanted if o not in out]
        if missing:
            raise GitError(f"Object(s) missing from the repository: {_preview_list(missing, 3)}.")
        return out

    def read(self, oid: str) -> bytes:
        if self._proc is None:
            self._timed_out = False
            self._proc = subprocess.Popen(
                git_argv(self._repo_root, ["cat-file", "--batch"]),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=git_env(),
            )
            self._stopped = threading.Event()
            threading.Thread(target=self._watchdog, args=(self._proc, self._stopped), daemon=True).start()
        proc = self._proc
        assert proc.stdin is not None and proc.stdout is not None
        self._deadline = time.monotonic() + self._timeout
        try:
            try:
                proc.stdin.write(oid.encode("ascii") + b"\n")
                proc.stdin.flush()
            except OSError as exc:
                self._stop()
                raise GitError(f"git cat-file terminated while reading object {oid}.") from exc
            header = proc.stdout.readline().split()
            if len(header) != 3 or header[1] != b"blob":
                self._stop()
                if self._timed_out:
                    raise GitError(f"Reading object {oid} timed out after {self._timeout:g}s.")
                raise GitError(f"Object {oid} is missing or is not a blob.")
            size = int(header[2])
            if size > self._max_bytes:
                self._stop()  # the unread content would desynchronize the stream
                raise SecurityError(
                    f"BLOB TOO LARGE: object {oid} has {size} bytes (limit {self._max_bytes}). Keep such files out with "
                    "'extra_blocked_paths', or raise GEMINI2ORCA_MAX_BLOB_BYTES deliberately."
                )
            data = proc.stdout.read(size + 1)
            if len(data) != size + 1:
                self._stop()
                if self._timed_out:
                    raise GitError(f"Reading object {oid} timed out after {self._timeout:g}s.")
                raise GitError(f"Truncated read of object {oid}.")
            return data[:-1]
        finally:
            self._deadline = 0.0

    def __exit__(self, exc_type, exc, tb) -> None:
        self._stop()


def _build_tree(repo_root: Path, entries: dict[str, TreeEntry]) -> str:
    """Write a tree holding exactly `entries`, using a private temporary index and no worktree."""
    with tempfile.TemporaryDirectory(prefix="g2o_index_") as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        payload = b"".join(
            f"{e.mode} {e.oid}\t".encode("ascii") + path.encode("utf-8") + b"\x00"
            for path, e in sorted(entries.items())
        )
        flags = ["-c", "core.splitIndex=false", "-c", "core.fsmonitor=false"]
        run_git(repo_root, [*flags, "update-index", "-z", "--index-info"], binary=True, input_data=payload, env=env)
        tree = run_git(repo_root, [*flags, "write-tree"], env=env).stdout.strip()
    if _list_tree(repo_root, tree) != entries:
        raise GitError("Assembled tree does not match the requested entries (conflicting file/directory names?).")
    return tree


# ---------------------------------------------------------------------------
# Workspace helpers
# ---------------------------------------------------------------------------


def _get_porcelain_items(repo_root: Path) -> list[str]:
    """Return 'XY path' records. Untracked files are always listed, whatever status.* config says."""
    raw = run_git(repo_root, ["status", "--porcelain=v1", "-z", "--untracked-files=normal"], binary=True).stdout
    tokens = _split_nul(raw)
    items: list[str] = []
    i = 0
    while i < len(tokens):
        entry = tokens[i].decode("utf-8", errors="replace")
        items.append(entry)
        # Rename/copy entries consume an extra NUL-terminated path
        i += 2 if entry[0] in "RC" or entry[1:2] in ("R", "C") else 1
    return items


def _entry_path(root: Path, rel_path: str) -> Path:
    """Join without dereferencing anything, refusing paths whose parent leaves the repository.

    Only the parent is resolved: the final component may itself be a symlink and must be handled with
    lstat/unlink so that its target is never touched.
    """
    root_res = root.resolve()
    target = root_res.joinpath(*_validate_rel_repo_path(rel_path).split("/"))
    try:
        target.parent.resolve().relative_to(root_res)
    except ValueError as exc:
        raise SecurityError(f"Path '{safe_display(rel_path)}' escapes repository root '{root_res}'.") from exc
    return target


def _parent_dirs(rel_path: str) -> list[str]:
    """'a/b/c' -> ['a', 'a/b']"""
    parts = rel_path.split("/")[:-1]
    return ["/".join(parts[: i + 1]) for i in range(len(parts))]


def _has_symlink_parent(root: Path, rel_path: str) -> bool:
    return any(os.path.islink(root.joinpath(*p.split("/"))) for p in _parent_dirs(rel_path))


def _files_below(root: Path, rel_dir: str) -> list[str]:
    base = root.joinpath(*rel_dir.split("/"))
    out: list[str] = []
    for cur, dirs, files in os.walk(base):
        links = [d for d in dirs if os.path.islink(os.path.join(cur, d))]
        for name in files + links:
            out.append(Path(cur, name).relative_to(root).as_posix())
    return out


def _check_untracked_collisions(repo_root: Path, entries: list[DeltaEntry]) -> None:
    """Abort before applying a patch that would overwrite, or write through, an untracked local entry."""
    root = repo_root.resolve()
    tracked = set(_list_paths(repo_root))
    collisions: set[str] = set()
    for entry in entries:
        if entry.status == "D":
            continue
        for parent in _parent_dirs(entry.path):
            full = root.joinpath(*parent.split("/"))
            if parent not in tracked and os.path.lexists(full) and (full.is_symlink() or not full.is_dir()):
                collisions.add(parent)
        target = root.joinpath(*entry.path.split("/"))
        if entry.path in tracked or not os.path.lexists(target):
            continue
        if target.is_dir() and not target.is_symlink():
            collisions.update(f for f in _files_below(root, entry.path) if f not in tracked)
        else:
            collisions.add(entry.path)
    if collisions:
        raise SecurityError(
            "COLLISION ABORT: Incoming patch would overwrite existing local untracked/ignored file(s): "
            f"{_preview_list(sorted(collisions))}. Back up or move those files before applying."
        )


def _check_workspace_parents(repo_root: Path, entries: list[DeltaEntry]) -> None:
    """Refuse writing below an existing symlink that the change itself does not replace."""
    root = repo_root.resolve()
    replaced = {e.path for e in entries if e.old is not None}
    for entry in entries:
        if entry.new is None:
            continue
        for parent in _parent_dirs(entry.path):
            if parent not in replaced and os.path.islink(root.joinpath(*parent.split("/"))):
                raise SecurityError(
                    f"SYMLINK ABORT: '{safe_display(entry.path)}' would be written through the existing symlink "
                    f"'{safe_display(parent)}' in the workspace."
                )


class _LinkResolver:
    """Resolve symlinks component by component inside one complete tree, like the operating system would.

    Every step (not only the final target) must stay inside the repository, outside `.git` and outside
    protected paths. A directory symlink in the middle of a chain is expanded before the next `..` is applied.
    """

    def __init__(self, entries: dict[str, TreeEntry], reader: BlobReader, blocked: list[re.Pattern[str]]) -> None:
        self._entries = entries
        self._reader = reader
        self._blocked = blocked
        self._targets: dict[str, list[str]] = {}

    def _target_parts(self, path: str) -> list[str]:
        if path not in self._targets:
            shown = safe_display(path)
            try:
                raw = self._reader.read(self._entries[path].oid).decode("utf-8")
            except UnicodeDecodeError as exc:
                raise SecurityError(f"SYMLINK ABORT: Symlink '{shown}' has a non-UTF-8 target.") from exc
            if not raw.strip() or "\x00" in raw:
                raise SecurityError(f"SYMLINK ABORT: Empty or malformed symlink target for '{shown}'.")
            target = raw.replace("\\", "/")
            if target.startswith("/") or re.match(r"^\s*(?:/|[A-Za-z]:)", target):
                raise SecurityError(f"SYMLINK ABORT: Absolute symlink target forbidden for '{shown}'.")
            if ":" in target:
                raise SecurityError(f"SYMLINK ABORT: Symlink '{shown}' has a drive or stream (':') in its target.")
            self._targets[path] = target.split("/")
        return self._targets[path]

    def _check_step(self, link: str, current: str) -> None:
        if any(_is_git_dir_name(c) for c in current.split("/")):
            raise SecurityError(f"SYMLINK ABORT: Symlink '{safe_display(link)}' reaches the Git directory via '{safe_display(current)}'.")
        # `current + "/"` also catches a link to a protected directory itself (e.g. `lnk -> secrets`).
        if is_blocked_path(current, self._blocked) or is_blocked_path(current + "/", self._blocked):
            raise SecurityError(
                f"SYMLINK ABORT: Symlink '{safe_display(link)}' points to blocked path '{safe_display(current)}'."
            )

    def resolve(self, link: str) -> str:
        """Return the real in-repository path `link` resolves to; raise SecurityError when unsafe."""
        parts = link.split("/")[:-1]
        rest = deque(self._target_parts(link))
        hops = 1
        while rest:
            comp = rest.popleft()
            if comp in ("", "."):
                continue
            if comp == "..":
                if not parts:
                    raise SecurityError(f"SYMLINK ABORT: Symlink '{safe_display(link)}' escapes repository root.")
                parts.pop()
                continue
            parts.append(comp)
            current = "/".join(parts)
            self._check_step(link, current)
            entry = self._entries.get(current)
            if entry is not None and entry.mode == SYMLINK_MODE:
                hops += 1
                if hops > MAX_SYMLINK_HOPS:
                    raise SecurityError(
                        f"SYMLINK ABORT: Symlink '{safe_display(link)}' needs more than {MAX_SYMLINK_HOPS} hops (a cycle?)."
                    )
                parts.pop()
                rest.extendleft(reversed(self._target_parts(current)))
        final = "/".join(parts)
        if not final:
            raise SecurityError(
                f"SYMLINK ABORT: Symlink '{safe_display(link)}' points at the repository root, which exposes `.git`."
            )
        self._check_step(link, final)
        return final


def _validate_tree_links(
    merged: dict[str, TreeEntry],
    base: dict[str, TreeEntry],
    changed: set[str],
    reader: BlobReader,
    blocked: list[re.Pattern[str]],
) -> None:
    """Resolve every symlink of the complete resulting tree; refuse any problem the change introduces.

    A link that already failed identically before the change (a local link of the user's own) is tolerated;
    a changed link, or an old link whose chain now runs through changed entries, is not.
    """
    for path in changed:
        if path not in merged:
            continue
        for parent in _parent_dirs(path):
            entry = merged.get(parent)
            if entry is not None and entry.mode == SYMLINK_MODE:
                raise SecurityError(
                    f"SYMLINK ABORT: '{safe_display(path)}' lies below the symlink '{safe_display(parent)}'."
                )
    resolver = _LinkResolver(merged, reader, blocked)
    previous: _LinkResolver | None = None
    for path, entry in sorted(merged.items()):
        if entry.mode != SYMLINK_MODE:
            continue
        try:
            resolver.resolve(path)
        except SecurityError:
            if path in changed or base.get(path) != entry:
                raise
            previous = previous or _LinkResolver(base, reader, blocked)
            try:
                previous.resolve(path)
            except SecurityError:
                continue
            raise


def _merge_delta(base: dict[str, TreeEntry], entries: list[DeltaEntry]) -> dict[str, TreeEntry]:
    merged = dict(base)
    for e in entries:
        if e.new is None:
            merged.pop(e.path, None)
        else:
            merged[e.path] = e.new
    return merged


# ---------------------------------------------------------------------------
# Worktree fingerprints and backups (rollback ownership protection)
# ---------------------------------------------------------------------------


def _hash_algo(sample_oid: str) -> str:
    return "sha256" if len(sample_oid) == 64 else "sha1"


def _raw_blob_oid(size: int, chunks: Iterable[bytes], algo: str) -> str:
    """What `git hash-object --no-filters` prints for this content."""
    h = hashlib.new(algo)
    h.update(f"blob {size}\0".encode("ascii"))
    for chunk in chunks:
        h.update(chunk)
    return h.hexdigest()


def _fingerprint(root: Path, rel_path: str, algo: str) -> str:
    """'missing', 'dir', 'link:<oid>', 'file:<oid>' or 'other' for the directory entry at rel_path."""
    if _has_symlink_parent(root, rel_path):
        return "below-link"
    full = root.joinpath(*rel_path.split("/"))
    try:
        st = os.lstat(full)
    except (FileNotFoundError, NotADirectoryError):
        return "missing"
    if stat.S_ISLNK(st.st_mode):
        data = os.fsencode(os.readlink(full))
        return "link:" + _raw_blob_oid(len(data), (data,), algo)
    if stat.S_ISDIR(st.st_mode):
        return "dir"
    if not stat.S_ISREG(st.st_mode):
        return "other"
    with open(full, "rb") as fh:
        return "file:" + _raw_blob_oid(st.st_size, iter(lambda: fh.read(1 << 20), b""), algo)


def _new_backup_dir(git_dir: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return git_dir / BACKUP_DIR_NAME / f"{stamp}-{secrets.token_hex(3)}"


def _backup_paths(root: Path, paths: Iterable[str], backup_dir: Path) -> list[str]:
    """Copy the current directory entries at `paths` (never following symlinks) below backup_dir."""
    saved: list[str] = []
    for rel in sorted(set(paths)):
        src = root.joinpath(*rel.split("/"))
        if _has_symlink_parent(root, rel) or not os.path.lexists(src):
            continue
        dst = backup_dir.joinpath(*_validate_rel_repo_path(rel).split("/"))
        dst.parent.mkdir(parents=True, exist_ok=True)
        if os.path.islink(src):
            dst.with_name(dst.name + ".symlink.txt").write_bytes(os.fsencode(os.readlink(src)))
        elif src.is_dir():
            shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True)
        else:
            shutil.copy2(src, dst, follow_symlinks=False)
        saved.append(rel)
    return saved


# ---------------------------------------------------------------------------
# Filtered patch application and rollback
# ---------------------------------------------------------------------------


def _filtered_trees(repo_root: Path, included: list[DeltaEntry]) -> tuple[str, str]:
    """Two trees that contain only the allowed entries, before and after the change."""
    return (
        _build_tree(repo_root, {e.path: e.old for e in included if e.old is not None}),
        _build_tree(repo_root, {e.path: e.new for e in included if e.new is not None}),
    )


def _generate_patch(repo_root: Path, included: list[DeltaEntry]) -> bytes:
    before, after = _filtered_trees(repo_root, included)
    patch = run_git(
        repo_root,
        [
            "diff", "--binary", "--full-index", *SAFE_DIFF_FLAGS, "--no-renames", "--no-relative",
            "-U3", "--inter-hunk-context=0", "--src-prefix=a/", "--dst-prefix=b/", before, after,
        ],
        binary=True,
    ).stdout  # fmt: skip
    if not patch.strip():
        raise GitError(
            f"PATCH ABORT: {len(included)} path(s) differ but Git produced an empty patch. "
            "Nothing was applied and sync anchors were not moved."
        )
    return patch


def _assert_patch_paths(repo_root: Path, patch: bytes, included: list[DeltaEntry]) -> None:
    """Independently re-read the patch and require its path set to equal the allowed set."""
    raw = run_git(repo_root, ["apply", "--numstat", "-z", "-"], binary=True, input_data=patch).stdout
    touched = {rec.split(b"\t", 2)[2].decode("utf-8", errors="replace") for rec in _split_nul(raw)}
    allowed = {e.path for e in included}
    if touched != allowed:
        raise SecurityError(
            "PATCH ABORT: patch paths do not match the reviewed file list "
            f"(unexpected: {_preview_list(sorted(touched - allowed)) or 'none'}; "
            f"missing: {_preview_list(sorted(allowed - touched)) or 'none'})."
        )


def _apply_filtered_patch(source_repo: Path, target_dir: Path, included: list[DeltaEntry]) -> bool:
    """Apply exactly the `included` changes onto target_dir. False only when there is nothing to apply."""
    if not included:
        return False
    patch = _generate_patch(source_repo, included)
    _assert_patch_paths(target_dir, patch, included)
    res = run_git(
        target_dir,
        ["apply", "--3way", "--whitespace=nowarn", "--no-ignore-whitespace", "-"],
        check=False,
        binary=True,
        input_data=patch,
    )
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).decode("utf-8", errors="replace").strip()
        raise GitError(f"git apply --3way failed (exit {res.returncode}): {safe_display(redact_diagnostics(detail))}")
    return True


def _workspace_recovery_fields(repo_root: Path, original_head: str, included: list[DeltaEntry]) -> dict[str, Any]:
    """Everything a rollback needs, computed before the workspace is modified.

    `path_states` keeps, per changed path, the index entry and worktree fingerprint before the patch and the
    entry the patch delivers; `_record_after_states` adds what the patch actually produced.
    """
    root = repo_root.resolve()
    base = _list_tree(repo_root, original_head, strict=False)
    index = _list_index(repo_root)
    algo = _hash_algo(original_head)
    created = [e.path for e in included if e.status != "D" and e.path not in base]
    created_dirs = sorted(
        {d for p in created for d in _parent_dirs(p) if not os.path.lexists(root.joinpath(*d.split("/")))}
    )
    return {
        "original_head": original_head,
        "original_branch": get_current_branch(repo_root),
        "pre_dirty": _get_porcelain_items(repo_root),
        "added_paths": [e.path for e in included if e.status == "A"],
        "created_paths": created,
        "created": created,
        "created_dirs": created_dirs,
        "changed_paths": [e.path for e in included],
        "path_states": {
            e.path: {
                "before_index": list(index[e.path]) if e.path in index else None,
                "before_wt": _fingerprint(root, e.path, algo),
                "target": list(e.new) if e.new is not None else None,
            }
            for e in included
        },
    }


def _record_after_states(workdir: Path, record: dict[str, Any], paths: Iterable[str], algo: str) -> None:
    """Remember the index entry and worktree fingerprint the patch left behind (the rollback baseline)."""
    root = workdir.resolve()
    index = _list_index(workdir)
    states = record.setdefault("path_states", {})
    for path in paths:
        state = states.setdefault(path, {})
        state["after_index"] = list(index[path]) if path in index else None
        state["after_wt"] = _fingerprint(root, path, algo)


def _foreign_edits(workdir: Path, record: dict[str, Any], paths: list[str], algo: str) -> list[str]:
    """Changed paths whose current content is neither the pre-patch nor the patched state.

    Restoring those would destroy an edit made after the patch was applied (in the worktree or the index).
    """
    root = workdir.resolve()
    states = record.get("path_states") if isinstance(record.get("path_states"), dict) else {}
    created = set(record.get("created_paths") or record.get("added_paths") or [])
    index = _list_index(workdir)
    index_clean: set[str] | None = None
    foreign: list[str] = []
    for path in paths:
        state = states.get(path) if isinstance(states.get(path), dict) else {}
        current = _fingerprint(root, path, algo)
        accepted = {state[k] for k in ("before_wt", "after_wt") if isinstance(state.get(k), str)}
        if "after_wt" not in state:
            # Interrupted while applying (or an older record): accept what the patch would have written.
            if "target" in state:
                target = state["target"]
                accepted |= {f"link:{target[1]}", f"file:{target[1]}"} if target else {"missing"}
            elif path in created:
                accepted.add("missing")
            if current not in accepted:
                if index_clean is None:
                    index_clean = set(index) - set(_list_paths(workdir, "-m"))
                # The worktree matches the index, and the index holds the patch's (or the original) entry.
                expected_index = (state.get("target"), state.get("before_index")) if "target" in state else None
                if path in index_clean and (expected_index is None or list(index[path]) in expected_index):
                    accepted.add(current)
        index_ok = True
        if "after_index" in state:
            now = list(index[path]) if path in index else None
            index_ok = now in (state.get("after_index"), state.get("before_index"))
        if current not in accepted or not index_ok:
            foreign.append(path)
    return foreign


def _assert_rollback_identity(
    repo_root: Path, record: dict[str, Any], *, allow_moved_head: bool, what: str, hint: str = ""
) -> str:
    """Branch and HEAD must be where the patch was applied; returns the current HEAD.

    Shared by `discard`, `pull --abort` and the automatic rollback after a failure, so that none of them
    can rewrite a different branch or silently drop new commits.
    """
    original_head = validate_sha(str(record.get("original_head") or ""), f"original_head in {what} record")
    original_branch = str(record.get("original_branch") or "")
    current_branch = get_current_branch(repo_root)
    cur_head = get_head_sha(repo_root)
    if original_branch and current_branch != original_branch:
        raise ConfigError(
            f"The {what} was started on '{original_branch}' ({original_head[:12]}) but '{current_branch}' is checked out. "
            f"Run `git checkout {original_branch}` first; rollback never resets a different branch."
        )
    if cur_head != original_head and not allow_moved_head:
        raise ConfigError(
            f"HEAD moved since the {what} started ({original_head[:12]} -> {cur_head[:12]}). "
            f"Refusing to silently reset new commits. {hint}".rstrip()
        )
    return cur_head


class RollbackConflict(ConfigError):
    """Files changed by the patch were edited afterwards; nothing was touched."""


def _rollback_main_workspace(
    repo_root: Path,
    record: dict[str, Any],
    *,
    verify: bool = True,
    force: bool = False,
    backup_dir: Path | None = None,
    backup_all: bool = False,
    reset_head_from: str = "",
) -> list[str]:
    """Undo exactly the paths a patch touched; return unrelated local changes that were left alone.

    - verify: refuse (and change nothing) when a changed path was edited after the patch, unless `force`;
      edited files are copied to `backup_dir` first (every changed path with `backup_all`).
    - Only the index entries of the changed paths are restored, so unrelated (partial) staging survives.
    - Added entries are unlinked as directory entries, so a symlink never leads to its target being removed.
    """
    original_head = str(record["original_head"])
    algo = _hash_algo(original_head)
    base = _list_tree(repo_root, original_head, strict=False)
    root = repo_root.resolve()
    changed = [_validate_rel_repo_path(p) for p in record.get("changed_paths") or []]
    created = {
        _validate_rel_repo_path(p)
        for p in (record.get("created_paths") or record.get("added_paths") or [])
        if p not in base
    }
    restore = [p for p in changed if p in base]
    created_dirs = record.get("created_dirs")

    if verify:
        foreign = _foreign_edits(repo_root, record, changed, algo)
        if foreign and not force:
            raise RollbackConflict(
                f"ROLLBACK REFUSED: {len(foreign)} file(s) changed by the patch were edited afterwards: "
                f"{_preview_list(foreign, 20)}. Nothing was changed and the recovery record is kept. "
                "Commit or copy your edits elsewhere first, or re-run with --force (the edited files are backed up "
                f"to <git-dir>/{BACKUP_DIR_NAME}/ first)."
            )
        to_save = changed if backup_all else foreign
        if to_save and backup_dir is not None:
            saved = _backup_paths(root, to_save, backup_dir)
            if saved:
                print(f"[BACKUP] {len(saved)} file(s) saved to: {backup_dir}")
                for path in saved[:20]:
                    print(f"  {safe_display(path)}")

    # Refuse up front if restoring a file would have to delete a directory holding the user's files.
    for path in restore:
        target = root.joinpath(*path.split("/"))
        if target.is_dir() and not target.is_symlink():
            foreign_files = [f for f in _files_below(root, path) if f not in created]
            if foreign_files:
                raise GitError(
                    f"Cannot restore '{safe_display(path)}': a directory with your own file(s) is in its place "
                    f"({_preview_list(foreign_files)}). Move them elsewhere and retry."
                )

    if reset_head_from:
        run_git(repo_root, ["update-ref", "-m", "gemini2orca: roll back preview", "HEAD", original_head, reset_head_from])

    if changed:
        states = record.get("path_states") if isinstance(record.get("path_states"), dict) else {}
        if all(isinstance(states.get(p), dict) and "before_index" in states[p] for p in changed):
            # Remove every stage (also conflict stages) first, then put back the exact original entries.
            zero = "0" * len(original_head)
            payload = b"".join(f"0 {zero}\t".encode("ascii") + p.encode("utf-8") + b"\x00" for p in changed)
            for path in changed:
                before = states[path]["before_index"]
                if before:
                    payload += f"{before[0]} {before[1]}\t".encode("ascii") + path.encode("utf-8") + b"\x00"
            run_git(repo_root, ["update-index", "-z", "--index-info"], binary=True, input_data=payload)
        else:  # record of an older version: restore these paths from the original commit
            payload = b"".join(p.encode("utf-8") + b"\x00" for p in changed)
            run_git(
                repo_root,
                ["reset", "-q", original_head, "--pathspec-from-file=-", "--pathspec-file-nul"],
                binary=True,
                input_data=payload,
            )

    for path in sorted(created, reverse=True):
        if _has_symlink_parent(root, path):
            continue
        target = _entry_path(root, path)
        if target.is_symlink() or target.is_file():
            target.unlink()
        for parent in reversed(_parent_dirs(path)):
            if created_dirs is not None and parent not in created_dirs:
                break
            try:
                root.joinpath(*parent.split("/")).rmdir()
            except OSError:
                break

    if restore:
        payload = b"".join(p.encode("utf-8") + b"\x00" for p in restore)
        run_git(repo_root, ["checkout-index", "-f", "-u", "-q", "-z", "--stdin"], binary=True, input_data=payload)

    pre_dirty = set(record.get("pre_dirty") or [])
    return [item for item in _get_porcelain_items(repo_root) if item not in pre_dirty]


def _print_leftovers(leftovers: list[str]) -> None:
    if leftovers:
        print(f"[NOTE] {len(leftovers)} local change(s) outside the patch were kept; remove them yourself if unwanted:")
        for item in leftovers[:20]:
            print(f"  {safe_display(item)}")


# ---------------------------------------------------------------------------
# Context
# ---------------------------------------------------------------------------


def _global_config_hint(cfg: LoadedConfig) -> str:
    """Where the global config is read from, phrased like `common.resolve_global_config_path()` decides it."""
    return (
        f"{cfg.global_path} [{cfg.global_source}]; lookup order: ${CONFIG_ENV_VAR} > "
        "~/.config/gemini2orca/config.local.json > ~/.gemini/config/gemini2orca.local.json (legacy)"
    )


class RemoteBranchMissing(GitError):
    """The remote answered and does not have the branch (as opposed to being unreachable)."""


class SyncContext:
    def __init__(self, args: argparse.Namespace, *, require_remote: bool = True) -> None:
        self._args = args
        self._require_remote = require_remote
        self.repo: RepoContext = resolve_repo_context(getattr(args, "repo_path", "") or "")
        ensure_trusted_python(self.repo.repo_root)
        self.state_file = self.repo.git_common_dir / "github-sync-state.json"
        self.pull_file = self.repo.git_common_dir / "gemini2orca-pull.json"
        self.preview_file = self.repo.git_dir / PREVIEW_FILE_NAME
        self.reload()

    def reload(self) -> None:
        """(Re)load configuration, anchors and branch identity. Called again after taking the lock."""
        args = self._args
        self.cfg: LoadedConfig = load_config(self.repo.git_common_dir)
        self.allowlist = load_allowlist(self.repo.git_common_dir)
        extra = self.cfg.extra_blocked_paths
        self.push_blocked = compile_path_patterns(for_pull=False, extra_patterns=extra)
        self.pull_skipped = compile_path_patterns(for_pull=True, extra_patterns=extra)
        self.allow_redact_paths = [re.compile(p, re.IGNORECASE) for p in self.cfg.allow_redact_paths]
        self.current_branch = get_current_branch(self.repo.repo_root)
        self.state_error: ConfigError | None = None
        if not self._require_remote:
            # Purely local commands (`discard`, `pull --abort`) must work when the remote is gone. A broken
            # state file only matters to `pull --abort`, which re-raises `state_error`.
            try:
                existing_state = read_json_record(self.state_file, "sync state") or {}
                anchors = self._normalized_anchors(existing_state)
            except ConfigError as exc:
                self.state_error, existing_state, anchors = exc, {}, self._normalized_anchors({})
            self.mirror = {"mode": "offline", "remote": str(existing_state.get("github_remote") or "")}
            self.mirror_base_branch = str(existing_state.get("github_branch") or "")
            self.local_branch = str(existing_state.get("gitlab_branch") or self.current_branch)
            self.state = {**existing_state, **anchors}
            return

        existing_state = read_json_record(self.state_file, "sync state") or {}
        # One resolver for both scripts (V11-06): orca_handoff.py dispatches against exactly the base branch
        # that `preview`/`pull`/`push` use. A remote recorded in the sync state that no longer exists is an
        # error here (strict), because the stored anchors belong to that remote's history.
        self.targets: SyncTargets = resolve_sync_targets(
            self.repo,
            self.cfg,
            cli_remote=_pick_first(getattr(args, "mirror_remote", ""), getattr(args, "github_remote", "")),
            cli_local_branch=_pick_first(getattr(args, "local_branch", ""), getattr(args, "gitlab_branch", "")),
            cli_base_branch=_pick_first(getattr(args, "mirror_base_branch", ""), getattr(args, "github_branch", "")),
            current_branch=self.current_branch,
            state=existing_state,
            strict_state_remote=True,
        )
        self.mirror = self.targets.mirror
        if not self.mirror.get("remote"):
            avail = self.mirror.get("available", "")
            raise ConfigError(
                f"Cannot unambiguously determine mirror remote (mode={self.mirror.get('mode')}, available={avail}). "
                f"Pass --mirror-remote, or set 'mirror_remote' in the project config ({self.cfg.project_path}) or "
                f"the global config ({_global_config_hint(self.cfg)})."
            )
        self.local_branch = self.targets.local_branch
        self.mirror_base_branch = self.targets.mirror_base_branch
        # Unknown keys written by other versions are preserved.
        self.state: dict[str, Any] = {
            **existing_state,
            "github_remote": self.mirror["remote"],
            "github_branch": self.mirror_base_branch,
            "mirror_branch": _pick_first(
                existing_state.get("mirror_branch"),
                self.cfg.merged.get("mirror_branch"),
                f"gh-{self.mirror_base_branch}",
            ),
            "gitlab_branch": self.local_branch,
            **self._normalized_anchors(existing_state),
        }

    @classmethod
    def _normalized_anchors(cls, state: dict[str, Any]) -> dict[str, str]:
        return {
            "last_github_commit": cls._state_sha(state, "last_github_commit"),
            "last_gitlab_commit": cls._state_sha(state, "last_gitlab_commit"),
            "pending_github_commit": cls._state_sha(state, "pending_github_commit"),
            "pending_pull_tx": _validate_tx_id(str(state.get("pending_pull_tx") or ""), "pending_pull_tx in sync state"),
            "updated_at": str(state.get("updated_at") or "").strip(),
        }

    @staticmethod
    def _state_sha(state: dict[str, Any], key: str) -> str:
        value = str(state.get(key) or "").strip()
        return validate_sha(value, f"{key} in sync state") if value else ""

    @contextlib.contextmanager
    def locked(self) -> Iterator[None]:
        with RepoLock(self.repo.git_common_dir):
            self.reload()
            yield

    def save_state(self) -> None:
        self.state["updated_at"] = _utc_now_iso()
        atomic_write_json(self.state_file, self.state)

    def read_preview(self) -> dict[str, Any] | None:
        return read_preview_state(self.repo.git_dir)

    def read_pull_record(self) -> dict[str, Any] | None:
        return read_json_record(self.pull_file, "pull record")

    def assert_dual_remote(self) -> None:
        if self.mirror.get("mode") != "dual_remote":
            raise ConfigError(
                f"This command requires dual-remote sanitized mirror mode (current mode: {self.mirror.get('mode')}, "
                f"remote: {self.mirror.get('remote')}). For single-remote GitHub repos, use "
                "`sync_mirror.py review --branch` / `preview` / `discard` to verify feature branches, and "
                "`sync_mirror.py review --pull` then `sync_mirror.py pull --apply --expect-sha <PULL_TIP_SHA>` "
                "(collision-checked fast-forward) instead of a plain `git pull`."
            )
        assert_single_verifiable_push_target(self.mirror)

    def assert_on_local_branch(self) -> None:
        cur = get_current_branch(self.repo.repo_root)
        if cur != self.local_branch:
            raise ConfigError(
                f"Current branch is '{cur}', but sync anchor expects '{self.local_branch}'. "
                f"Switch with `git checkout {self.local_branch}` or pass `--local-branch {cur}`."
            )

    def assert_no_active_preview(self) -> None:
        tx = self.read_preview()
        if tx:
            raise ConfigError(
                f"Active preview transaction exists for branch '{tx.get('branch')}' "
                f"(sha={str(tx.get('feature_sha', ''))[:12]}, state={tx.get('state', 'active')}). "
                "Run `sync_mirror.py discard` first."
            )

    def assert_clean(self, allow_dirty: bool) -> None:
        dirty = _get_porcelain_items(self.repo.repo_root)
        if dirty and not allow_dirty:
            raise ConfigError(
                f"Working tree on '{self.local_branch}' has {len(dirty)} uncommitted item(s) "
                f"({_preview_list(dirty, 5)}). Commit/stash first or pass --force-dirty."
            )

    # -- remote access ------------------------------------------------------

    @property
    def remote(self) -> str:
        return str(self.mirror["remote"])

    def _push_lookup_target(self) -> str:
        """Where `git push <remote>` writes, so verification reads the same URL."""
        push_url = self.mirror.get("push_url") or ""
        return push_url if push_url and push_url != self.mirror.get("fetch_url") else self.remote

    def ls_remote_branch_sha(self, branch: str, *, target: str = "") -> str:
        """Return the branch tip, '' when the remote answers without it; raise when unreachable."""
        ref = f"refs/heads/{branch}"
        res = run_git(self.repo.repo_root, ["ls-remote", "--", target or self._push_lookup_target(), ref], check=False)
        if res.returncode != 0:
            raise GitError(
                f"Cannot reach mirror remote '{self.remote}' (network or authentication failure): "
                f"{safe_display(redact_diagnostics((res.stderr or res.stdout).strip()))}"
            )
        for line in res.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1] == ref:
                return parts[0]
        return ""

    def fetch_branch_tip(self, branch: str) -> str:
        """Fetch one branch into a private ref and return its commit.

        FETCH_HEAD is shared by every Git process in the repository, and a bare name could resolve to a
        tag, so neither is used. A lost race on the ordinary tracking ref does not matter here.
        """
        root = self.repo.repo_root
        ref = f"refs/gemini2orca/{secrets.token_hex(12)}"
        try:
            res = run_git(
                root,
                [
                    "-c", "gc.auto=0", "-c", "maintenance.auto=false", "fetch", "--no-tags",
                    "--no-write-fetch-head", "--no-recurse-submodules", self.remote, f"+refs/heads/{branch}:{ref}",
                ],
                check=False,
            )  # fmt: skip
            tip = run_git(root, ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], check=False)
            if tip.returncode == 0 and tip.stdout.strip():
                return tip.stdout.strip()
        finally:
            run_git(root, ["update-ref", "-d", ref], check=False)
        if not self.ls_remote_branch_sha(branch, target=self.remote):
            raise RemoteBranchMissing(f"Branch '{self.remote}/{branch}' does not exist on the remote.")
        raise GitError(
            f"Failed to fetch {self.remote}/{branch}: {safe_display(redact_diagnostics((res.stderr or res.stdout).strip()))}"
        )

    def detect_remote_default_branch(self) -> str:
        res = run_git(self.repo.repo_root, ["ls-remote", "--symref", "--", self.remote, "HEAD"], check=False)
        for line in res.stdout.splitlines() if res.returncode == 0 else []:
            m = re.match(r"^ref:\s+refs/heads/(\S+)\s+HEAD$", line.strip())
            if m:
                return validate_branch_name(m.group(1), "remote default branch")
        return ""

    def fetch_mirror_base_tip(self, *, allow_missing: bool = False, fallback_remote_head: bool = False) -> str:
        br = self.mirror_base_branch
        print(f"[sync] Fetching {self.remote}/{br} ...")
        try:
            return self.fetch_branch_tip(br)
        except RemoteBranchMissing as exc:
            if fallback_remote_head:
                default_br = self.detect_remote_default_branch()
                if default_br and default_br != br:
                    print(f"[sync] Branch '{self.remote}/{br}' not found; falling back to remote default '{self.remote}/{default_br}' ...")
                    tip = self.fetch_branch_tip(default_br)
                    self.mirror_base_branch = default_br
                    self.state["github_branch"] = default_br
                    return tip
            if allow_missing:
                return ""
            raise GitError(
                f"{exc} If this is a brand-new mirror branch, run `sync_mirror.py init-mirror --execute` first."
            ) from exc

    # -- reporting ----------------------------------------------------------

    def print_watch_alerts(self, entries: list[DeltaEntry]) -> list[str]:
        def _risky(e: DeltaEntry) -> bool:
            gains_exec = e.new is not None and e.new.mode == "100755" and (e.old is None or e.old.mode != "100755")
            is_link = e.new is not None and e.new.mode == SYMLINK_MODE
            return is_high_risk_preview_path(e.path) or gains_exec or is_link

        high_risk = [e.path for e in entries if _risky(e)]
        if high_risk:
            print(f"[REVIEW REQUIRED] High-risk paths changed ({len(high_risk)}) — review diff carefully before running local tests:")
            for p in high_risk[:20]:
                print(f"  [HIGH-RISK] {safe_display(p)}")
            if len(high_risk) > 20:
                print(f"  ... (+{len(high_risk) - 20} more)")
        for label, pat in (self.cfg.merged.get("watch_paths") or {}).items():
            rx = re.compile(pat, re.IGNORECASE)
            hits = [f"{e.status} {e.path}" for e in entries if rx.search(e.path)]
            if hits:
                print(f"[WATCH: {label}] ({len(hits)} file(s)):")
                for h in hits[:10]:
                    print(f"  {safe_display(h)}")
        return high_risk

    def commit_titles(self, from_ref: str, to_ref: str, *, internal: bool = False) -> list[str]:
        if from_ref == to_ref:
            return []
        res = run_git(
            self.repo.repo_root,
            ["log", "--no-color", "--no-show-signature", "--format=%h %s", f"{from_ref}..{to_ref}"],
            check=False,
        )
        titles: list[str] = []
        for line in res.stdout.splitlines() if res.returncode == 0 else []:
            sha, _, title = line.partition(" ")
            hits = scan_text(title, "commit title", extra_patterns=self.cfg.extra_redact_patterns) if internal else []
            titles.append(f"{sha} [title redacted: {', '.join(h.rule_id for h in hits)}]" if hits else safe_display(line))
        return titles

    def split_inbound(self, entries: list[DeltaEntry]) -> tuple[list[DeltaEntry], list[DeltaEntry]]:
        """(applied, skipped). Submodule pointers are skipped: a patch cannot update the checkout they name."""
        included = [e for e in entries if not e.is_gitlink and not is_blocked_path(e.path, self.pull_skipped)]
        kept = {e.path for e in included}
        return included, [e for e in entries if e.path not in kept]

    def inspect_inbound(self, included: list[DeltaEntry], base: dict[str, TreeEntry]) -> None:
        """Check the complete tree the workspace would hold (`base` plus the change) before anything is applied.

        Refuses names that collide on Windows/macOS and any unsafe symlink chain; points out Git LFS pointers.
        """
        merged = _merge_delta(base, included)
        changed = {e.path for e in included}
        _assert_no_name_collisions(merged, changed, "incoming change")
        pointers: list[str] = []
        with BlobReader(self.repo.repo_root) as reader:
            _validate_tree_links(merged, base, changed, reader, self.pull_skipped)
            blobs = {e.path: e.new.oid for e in included if e.new is not None and e.new.mode.startswith("100")}
            sizes = reader.sizes(blobs.values())
            for path, oid in blobs.items():
                if sizes[oid] <= LFS_POINTER_MAX_BYTES and reader.read(oid)[:256].startswith(LFS_POINTER_PREFIX):
                    pointers.append(path)
        if pointers:
            print(
                f"[LFS] {len(pointers)} incoming file(s) are Git LFS pointers ({_preview_list(pointers, 5)}). "
                "Run `git lfs pull` if your tests need the real content."
            )


def _print_commits(label: str, titles: list[str]) -> None:
    print(f"{label} ({len(titles)}):")
    for line in titles[:25]:
        print(f"  {line}")
    if len(titles) > 25:
        print(f"  ... (+{len(titles) - 25} more)")


def _print_entries(entries: list[DeltaEntry], limit: int = 40) -> None:
    for e in entries[:limit]:
        print(f"  [{e.status}] {safe_display(e.path)}")
    if len(entries) > limit:
        print(f"  ... (+{len(entries) - limit} more)")


def _print_skipped(skipped: list[DeltaEntry]) -> None:
    for e in skipped:
        print(f"  [SKIP] {safe_display(e.path)}" + (" (submodule pointer)" if e.is_gitlink else ""))


# ---------------------------------------------------------------------------
# Outbound candidate tree
# ---------------------------------------------------------------------------


@dataclass
class Candidate:
    """The exact tree a push would publish, and how it differs from the mirror tip."""

    entries: dict[str, TreeEntry]
    delta: list[DeltaEntry]
    blocked: list[str] = field(default_factory=list)
    gitlinks: list[str] = field(default_factory=list)
    kept_remote: list[str] = field(default_factory=list)
    local: dict[str, TreeEntry] = field(default_factory=dict)


def _build_candidate(ctx: SyncContext, head_sha: str, mirror_commit: str) -> Candidate:
    """Filter the complete local tree at `head_sha` and compare it with the mirror commit ('' = empty).

    Comparing trees instead of `last_gitlab_commit..HEAD` means anchors can neither hide unpushed local
    commits nor let content that was never scanned reach the mirror.
    """
    root = ctx.repo.repo_root
    local = _list_tree(root, head_sha)
    blocked = [p for p in local if is_blocked_path(p, ctx.push_blocked)]
    gitlinks = [p for p, e in local.items() if e.mode == GITLINK_MODE]
    dropped = {*blocked, *gitlinks}
    entries = {p: e for p, e in local.items() if p not in dropped}

    remote = _list_tree(root, mirror_commit) if mirror_commit else {}
    kept_remote: list[str] = []
    previous_local: dict[str, TreeEntry] | None = None
    local_dirs = {d for p in entries for d in _parent_dirs(p)}
    for path, entry in remote.items():
        # `pull` never delivers these paths, so their absence locally is not a deletion by the user.
        remote_owned = entry.mode == GITLINK_MODE or is_blocked_path(path, ctx.pull_skipped)
        if not remote_owned or is_blocked_path(path, ctx.push_blocked) or entries.get(path) == entry:
            continue
        if previous_local is None:
            anchor = ctx.state["last_gitlab_commit"]
            # Historical anchor: only looked up, so names that are no longer accepted must not abort.
            previous_local = _list_tree(root, anchor, strict=False) if anchor else {}
        changed_locally = entry.mode != GITLINK_MODE and previous_local.get(path) != local.get(path)
        if changed_locally or path in local_dirs or any(d in entries for d in _parent_dirs(path)):
            continue
        entries[path] = entry
        kept_remote.append(path)
    return Candidate(entries, _delta_between(remote, entries), blocked, gitlinks, kept_remote, local)


def _scan_candidate(ctx: SyncContext, candidate: Candidate, label: str) -> None:
    """Scan everything the mirror would newly receive, reading the same blobs that will be pushed."""
    findings: list[Finding] = []
    opaque: list[str] = []
    changed = {e.path for e in candidate.delta}
    _assert_no_name_collisions(candidate.entries, changed, label)
    mirror_tree = {**candidate.entries}
    for e in candidate.delta:  # what the mirror holds now
        if e.old is None:
            mirror_tree.pop(e.path, None)
        else:
            mirror_tree[e.path] = e.old
    with BlobReader(ctx.repo.repo_root) as reader:
        _validate_tree_links(candidate.entries, mirror_tree, changed, reader, ctx.push_blocked)
        for e in candidate.delta:
            if e.new is None or (e.old is not None and e.old.oid == e.new.oid and e.old.mode[:2] == e.new.mode[:2]):
                continue
            findings.extend(
                scan_blob_change(
                    e.path,
                    reader.read(e.new.oid),
                    reader.read(e.old.oid) if e.old is not None and e.old.mode != GITLINK_MODE else None,
                    extra_patterns=ctx.cfg.extra_redact_patterns,
                    allow_redact_patterns=ctx.allow_redact_paths,
                    allowlist=ctx.allowlist,
                    opaque_paths=opaque,
                )
            )
        if findings:
            raise _format_findings_error(findings, label)
        if opaque:
            print(f"[NOTE] {len(opaque)} binary asset(s)/archive(s) were only searched for embedded tokens: {_preview_list(opaque, 5)}")
        if ctx.cfg.merged.get("enable_gitleaks"):
            with tempfile.TemporaryDirectory(prefix="g2o_gitleaks_") as tmp:
                skipped = _materialize(candidate.entries, reader, Path(tmp))
                run_required_gitleaks(Path(tmp))
            if skipped:
                print(f"[NOTE] Repository gitleaks config/ignore file(s) were not given to gitleaks: {_preview_list(skipped, 5)}")
            print("[OK] gitleaks scan of the complete candidate tree passed.")
        _warn_lfs(candidate.entries, reader)


def _format_findings_error(findings: list[Finding], context_label: str) -> SecurityError:
    summary = "; ".join(
        f"[{f.rule_id}] {safe_display(f.location)}:{f.line_no} ({f.description}, preview={f.masked_preview}, fp={f.line_fingerprint})"
        for f in findings[:10]
    )
    more = f" (+{len(findings) - 10} more)" if len(findings) > 10 else ""
    hint = ""
    if any(f.rule_id == "unscanned_content" for f in findings):
        hint = (
            " [UNSCANNED] files are neither decodable text nor a known binary asset: keep them out with "
            "'extra_blocked_paths', or accept them via 'allow_redact_paths' or an allowlist entry."
        )
    return SecurityError(
        f"SANITIZATION ABORT ({context_label}): potential sensitive content detected: {summary}{more}. "
        "Redact before pushing to mirror (or add a justified scoped entry to "
        f"<git-common-dir>/gemini2orca-allowlist.json).{hint}"
    )


def _is_gitleaks_control_file(path: str) -> bool:
    """Files that would let repository content change the external gitleaks policy."""
    parts = [p.casefold() for p in path.split("/")]
    return parts[-1] in (".gitleaks.toml", ".gitleaksignore") or ".gitleaks" in parts[:-1]


def _assert_inside(target: Path, dest_root: Path) -> None:
    if not target.resolve().is_relative_to(dest_root):
        raise SecurityError(f"MATERIALIZE ABORT: '{safe_display(str(target))}' would be written outside the scan directory.")


def _materialize(entries: dict[str, TreeEntry], reader: BlobReader, dest: Path) -> list[str]:
    """Write the candidate tree as plain files; symlinks become text files holding their target.

    gitleaks configuration/ignore files are not written, so repository content cannot weaken the scan.
    Every write is checked to stay below `dest` (fail closed). Returns the skipped control files.
    """
    dest_root = dest.resolve()
    skipped: list[str] = []
    for index, (path, entry) in enumerate(sorted(entries.items())):
        if entry.mode == GITLINK_MODE:
            continue
        if _is_gitleaks_control_file(path):
            skipped.append(path)
            continue
        data = reader.read(entry.oid)
        # Names that collide on a case-insensitive filesystem still have to be scanned.
        for target in (dest.joinpath(*path.split("/")), dest / f"g2o-collision-{index}" / posixpath.basename(path)):
            try:
                _assert_inside(target.parent, dest_root)
                target.parent.mkdir(parents=True, exist_ok=True)
                _assert_inside(target, dest_root)
                with open(target, "xb") as fh:
                    fh.write(data)
                break
            except (FileExistsError, NotADirectoryError):
                continue
        else:
            raise GitError(f"Cannot materialize '{safe_display(path)}' for the gitleaks scan.")
    return skipped


def _warn_lfs(entries: dict[str, TreeEntry], reader: BlobReader) -> None:
    for path, entry in entries.items():
        if posixpath.basename(path) != ".gitattributes" or entry.mode == SYMLINK_MODE:
            continue
        if re.search(rb"(?m)^[^#\n]*\bfilter=lfs\b", reader.read(entry.oid)):
            print(
                f"[LFS] '{safe_display(path)}' uses Git LFS. Only pointer files are handled here: repository hooks are "
                "disabled, so LFS objects are NOT uploaded to the mirror and were NOT scanned. "
                "After reviewing them, run `git lfs push` yourself if the mirror needs the content."
            )
            return


def _create_and_push_commit(ctx: SyncContext, tree: str, parent: str, message: str) -> str:
    """Commit the scanned tree with plumbing (no worktree, branch, hooks or signing) and publish it."""
    root = ctx.repo.repo_root
    env: dict[str, str] = {}
    for key, suffix in (("mirror_git_name", "NAME"), ("mirror_git_email", "EMAIL")):
        value = ctx.cfg.merged.get(key)
        if value:
            env[f"GIT_AUTHOR_{suffix}"] = env[f"GIT_COMMITTER_{suffix}"] = value
    commit = run_git(
        root,
        [
            "-c", "commit.gpgsign=false", "-c", "i18n.commitEncoding=UTF-8",
            "commit-tree", tree, *(["-p", parent] if parent else []), "-F", "-",
        ],
        binary=True,
        input_data=message.encode("utf-8"),
        env=env,
    ).stdout.decode("ascii").strip()  # fmt: skip
    committed_tree = run_git(root, ["rev-parse", "--verify", f"{commit}^{{tree}}"]).stdout.strip()
    if committed_tree != tree:
        raise SecurityError(f"SAFETY ABORT: commit tree {committed_tree} differs from scanned tree {tree}. Push cancelled.")

    ref = f"refs/heads/{ctx.mirror_base_branch}"
    print(f"[sync] Pushing {commit[:12]} -> {ctx.remote}/{ctx.mirror_base_branch} ...")
    # The lease pins the tip that was compared (empty = branch must not exist yet).
    run_git(
        root,
        [
            "push", "--no-verify", "--no-signed", "--no-follow-tags", "--recurse-submodules=no",
            f"--force-with-lease={ref}:{parent}", ctx.remote, f"{commit}:{ref}",
        ],
    )  # fmt: skip
    verified = ctx.ls_remote_branch_sha(ctx.mirror_base_branch)
    if verified != commit:
        raise GitError(f"Post-push verification mismatch: expected {commit}, remote has {verified or '<missing>'}.")
    return commit


def _print_identity_hint(ctx: SyncContext) -> None:
    if not (ctx.cfg.merged.get("mirror_git_name") and ctx.cfg.merged.get("mirror_git_email")):
        print(
            "[HINT] 'mirror_git_name'/'mirror_git_email' are not both configured: mirror commits will carry your "
            "local Git identity."
        )


def _outbound_message(ctx: SyncContext, custom: str, default: str) -> str:
    message = (custom or "").strip() or default
    assert_sanitized_text(
        message, "CommitMessage", extra_patterns=ctx.cfg.extra_redact_patterns, allowlist=ctx.allowlist
    )
    return message


# ---------------------------------------------------------------------------
# Subcommand implementations
# ---------------------------------------------------------------------------


def _locked_if(
    write: bool, ctx: SyncContext, args: argparse.Namespace, impl: Callable[[SyncContext, argparse.Namespace], int]
) -> int:
    if not write:
        return impl(ctx, args)
    with ctx.locked():
        return impl(ctx, args)


def cmd_status(ctx: SyncContext, _args: argparse.Namespace) -> int:
    head = get_head_sha(ctx.repo.repo_root)
    dirty = _get_porcelain_items(ctx.repo.repo_root)
    tx = ctx.read_preview()

    print("=== Gemini2Orca Sync & Preview Status ===")
    print(f"Repository          : {ctx.repo.repo_root}")
    print(f"Repo Mode           : {ctx.mirror['mode']} (remote: {ctx.mirror['remote']} -> {strip_url_credentials(ctx.mirror['fetch_url'])})")
    print(f"Current Branch      : {ctx.current_branch} (HEAD: {head[:12]})")
    print(f"Working Tree Dirty  : {len(dirty)} item(s)")
    if tx:
        print(
            f"Active Preview      : branch={tx.get('branch')} mode={tx.get('mode')} state={tx.get('state', 'active')} "
            f"feature_sha={str(tx.get('feature_sha', ''))[:12]} base_sha={str(tx.get('base_sha', ''))[:12]}"
        )
    else:
        print("Active Preview      : <none>")

    if ctx.mirror["mode"] != "dual_remote":
        print(
            "\n[INFO] Single-remote GitHub mode: use `preview --branch <feat> --apply` / `discard` for feature-branch checks. "
            "Update the base branch with `sync_mirror.py review --pull`, then `sync_mirror.py pull --apply --expect-sha "
            "<PULL_TIP_SHA>` (a fast-forward that refuses to overwrite local untracked/ignored files such as .env)."
        )
        return 0

    if ctx.current_branch != ctx.local_branch:
        print(
            f"[NOTE] Recorded local sync branch is '{ctx.local_branch}', but HEAD is on '{ctx.current_branch}': "
            f"the push comparison below uses HEAD ({ctx.current_branch}), not '{ctx.local_branch}'."
        )

    last_gh = ctx.state["last_github_commit"]
    last_gl = ctx.state["last_gitlab_commit"]
    pending_gh = ctx.state["pending_github_commit"]
    try:
        remote_tip = ctx.fetch_mirror_base_tip(allow_missing=True)
        tip_text, remote_error = (remote_tip[:12] if remote_tip else "<missing on remote>"), None
    except GitError as exc:
        remote_tip, tip_text, remote_error = "", "<unknown: remote query failed>", exc

    print(f"Mirror Base Branch  : {ctx.remote}/{ctx.mirror_base_branch} -> {tip_text}")
    print(f"Last Synced Mirror  : {last_gh[:12] if last_gh else '<not initialized>'}")
    print(f"Last Synced Local   : {last_gl[:12] if last_gl else '<not initialized>'}")
    if pending_gh:
        record = ctx.read_pull_record() or {}
        print(
            f"Pending Pull Commit : {pending_gh[:12]} (state={record.get('state', 'unknown')}; commit and run "
            "`mark-synced`, or undo with `pull --abort`)"
        )

    if remote_error is not None:
        print(f"\n[REMOTE UNREACHABLE] {remote_error}")
        print("This is a connection/authentication failure, not a missing branch. Do NOT run `init-mirror`.")
        return 1
    if not remote_tip:
        print("\n[INIT REQUIRED] Mirror base branch does not exist on remote yet. Run `sync_mirror.py init-mirror --execute`.")
        return 0
    if not last_gh or not last_gl:
        print("\n[INIT REQUIRED] Sync anchors are not initialized yet. Run `sync_mirror.py mark-synced` if already aligned, or `init-mirror --execute` for a new mirror.")
        return 0

    if last_gh != remote_tip:
        titles = ctx.commit_titles(last_gh, remote_tip)
        print()
        _print_commits(f"[PULL AVAILABLE] New commit(s) on {ctx.remote}/{ctx.mirror_base_branch}", titles)
        entries = _get_delta_entries(ctx.repo.repo_root, last_gh, remote_tip)
        print(f"  Files changed: {len(entries)}")
        ctx.print_watch_alerts(entries)
    else:
        print(f"\n[PULL] Local branch '{ctx.local_branch}' is up-to-date with {ctx.remote}/{ctx.mirror_base_branch}.")

    # Compare trees, not anchors: `mark-synced` may have moved past commits that were never pushed.
    delta = _build_candidate(ctx, head, last_gh).delta
    compared = f"HEAD ({ctx.current_branch})" if ctx.current_branch != ctx.local_branch else f"local '{ctx.local_branch}'"
    if delta:
        print(f"\n[PUSH AVAILABLE] {len(delta)} path(s) of {compared} differ from the last synced mirror commit:")
        _print_entries(delta, 20)
    else:
        print(f"\n[PUSH] Mirror content matches the sanitized view of {compared}.")
    return 0


def cmd_init_mirror(ctx: SyncContext, args: argparse.Namespace) -> int:
    return _locked_if(args.execute, ctx, args, _init_mirror)


def _init_mirror(ctx: SyncContext, args: argparse.Namespace) -> int:
    ctx.assert_dual_remote()
    pending = ctx.state["pending_github_commit"]
    if pending:
        message = (
            f"A pull of {pending[:12]} is not finished. `init-mirror` would silently drop it: commit it and run "
            "`sync_mirror.py mark-synced`, or undo it with `sync_mirror.py pull --abort` first."
        )
        if args.execute:
            raise ConfigError(message)
        print(f"[WARN] {message}")
    ctx.assert_on_local_branch()
    ctx.assert_no_active_preview()
    ctx.assert_clean(args.force_dirty)

    existing_remote_sha = ctx.ls_remote_branch_sha(ctx.mirror_base_branch)
    if existing_remote_sha:
        raise ConfigError(
            f"Mirror branch '{ctx.remote}/{ctx.mirror_base_branch}' already exists at {existing_remote_sha[:12]}. "
            "`init-mirror` only bootstraps a brand-new mirror branch; use `mark-synced` or `push` instead."
        )

    head_sha = get_head_sha(ctx.repo.repo_root)
    commit_msg = _outbound_message(ctx, args.message, f"chore: initial sanitized snapshot ({head_sha[:7]})")
    candidate = _build_candidate(ctx, head_sha, "")
    if not candidate.entries:
        raise ConfigError("Nothing to publish: every tracked file is blocked by the path filter.")

    print(f"=== Init-Mirror Preview -> {ctx.remote}/{ctx.mirror_base_branch} ===")
    print(f"Source HEAD        : {head_sha[:12]} ({ctx.local_branch})")
    print(f"Files to include   : {len(candidate.entries)} | Blocked paths: {len(candidate.blocked)}")
    print(f"Commit message     : {commit_msg}")
    _print_blocked(candidate)

    tree = _build_tree(ctx.repo.repo_root, candidate.entries)
    _scan_candidate(ctx, candidate, "init-mirror")
    print("[OK] Full path & content sanitization scan passed.")
    _print_identity_hint(ctx)

    if not args.execute:
        print("\nDry-run complete. Re-run with `--execute` to push the initial sanitized snapshot.")
        return 0

    new_tip = _create_and_push_commit(ctx, tree, "", commit_msg)
    _advance_anchors(ctx, new_tip, head_sha)
    print(f"[OK] Initialized mirror {ctx.remote}/{ctx.mirror_base_branch} at {new_tip[:12]}.")
    return 0


def _print_blocked(candidate: Candidate) -> None:
    for p in candidate.blocked[:20]:
        print(f"  [BLOCK] {safe_display(p)}")
    if len(candidate.blocked) > 20:
        print(f"  ... (+{len(candidate.blocked) - 20} more blocked paths)")
    for p in candidate.gitlinks:
        print(f"  [WARN] Submodule pointer '{safe_display(p)}' is not published to the mirror.")
    for p in candidate.kept_remote:
        print(f"  [KEEP-MIRROR] {safe_display(p)} differs from or is missing in the local branch; the mirror version is kept.")


def _advance_anchors(ctx: SyncContext, mirror_sha: str, local_sha: str) -> None:
    ctx.state["last_github_commit"] = mirror_sha
    ctx.state["last_gitlab_commit"] = local_sha
    ctx.state["pending_github_commit"] = ""
    ctx.state["pending_pull_tx"] = ""
    ctx.save_state()
    ctx.pull_file.unlink(missing_ok=True)


# -- preview / review / discard ---------------------------------------------


@dataclass
class FeatureChange:
    branch: str
    base_sha: str
    feature_sha: str
    included: list[DeltaEntry]
    skipped: list[DeltaEntry]


def _load_feature(ctx: SyncContext, args: argparse.Namespace) -> FeatureChange:
    branch = validate_branch_name(args.branch, "branch")
    explicit_mirror_br = bool(getattr(args, "mirror_base_branch", "") or getattr(args, "github_branch", ""))
    base_tip = ctx.fetch_mirror_base_tip(fallback_remote_head=not explicit_mirror_br)
    print(f"[sync] Fetching {ctx.remote}/{branch} ...")
    feature_tip = ctx.fetch_branch_tip(branch)

    mb = run_git(ctx.repo.repo_root, ["merge-base", base_tip, feature_tip], check=False)
    base_ref = mb.stdout.strip() if mb.returncode == 0 else ""
    if not base_ref and ctx.mirror["mode"] == "dual_remote":
        base_ref = ctx.state["last_github_commit"]
    if not base_ref:
        raise GitError(f"Cannot determine merge-base between '{ctx.remote}/{ctx.mirror_base_branch}' and '{branch}'.")
    included, skipped = ctx.split_inbound(_get_delta_entries(ctx.repo.repo_root, base_ref, feature_tip))
    return FeatureChange(branch, base_ref, feature_tip, included, skipped)


def _print_feature(ctx: SyncContext, change: FeatureChange) -> list[str]:
    print(f"\n=== Feature Branch Preview ({change.branch}): {change.base_sha[:12]}..{change.feature_sha[:12]} ===")
    print(f"VERIFIED_SHA        : {change.feature_sha}")
    print(f"BASE_SHA            : {change.base_sha}")
    _print_commits("Commits", ctx.commit_titles(change.base_sha, change.feature_sha))
    print(f"Files to apply      : {len(change.included)} | Skipped protected paths: {len(change.skipped)}")
    _print_entries(change.included)
    _print_skipped(change.skipped)
    if change.skipped:
        print(
            "[ATTENTION] Skipped paths are part of the remote commit but are NOT applied or tested locally. "
            "`approve` refuses them unless you inspect them and pass --ack-skipped."
        )
    return ctx.print_watch_alerts(change.included)


_REVIEW_ENCODINGS = ("utf-32", "utf-16", "utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be")


def _decode_for_review(blob: bytes) -> tuple[str, str] | None:
    """(text, encoding) for readable text that is not plain UTF-8; None for UTF-8 and for binary content."""
    if b"\x00" not in blob:
        try:
            blob.decode("utf-8")
            return None
        except UnicodeDecodeError:
            pass
    readings = decode_text_blob(blob)
    if not readings:
        return None
    if b"\x00" not in blob:
        for encoding in ("gb18030", "latin-1"):
            with contextlib.suppress(UnicodeDecodeError):
                return blob.decode(encoding), encoding
    text = readings[0]
    for encoding in _REVIEW_ENCODINGS:
        with contextlib.suppress(UnicodeDecodeError):
            if blob.decode(encoding) == text:
                return text, encoding
    return text, "utf-8, NUL bytes removed"


def _print_diff(ctx: SyncContext, included: list[DeltaEntry], *, stat_only: bool) -> None:
    """Show the remote change itself, with terminal control sequences escaped."""
    if not included:
        print("(no applicable changes)")
        return
    root = ctx.repo.repo_root
    before, after = _filtered_trees(root, included)
    base_cmd = ["diff", *SAFE_DIFF_FLAGS, "--no-renames", "--src-prefix=a/", "--dst-prefix=b/"]

    def _show(*flags: str, paths: tuple[str, ...] = ()) -> None:
        raw = run_git(root, [*base_cmd, *flags, before, after, "--", *paths], binary=True).stdout
        print(safe_display(raw.decode("utf-8", errors="replace").replace("\r\n", "\n")).rstrip("\n"))

    _show("--stat=160")
    if stat_only:
        return
    print()
    _show()

    # `.gitattributes -diff` can make a text file render as "Binary files differ"; show those in full.
    # Text in other encodings (UTF-16, GB18030, ...) is decoded and diffed here, with its encoding named.
    raw = run_git(root, [*base_cmd, "--numstat", "-z", before, after], binary=True).stdout
    binary = {r.split(b"\t", 2)[2].decode("utf-8") for r in _split_nul(raw) if r.startswith(b"-\t-\t")}
    with BlobReader(root) as reader:
        blobs = [x for e in included for x in (e.old, e.new) if x is not None and x.mode.startswith("100")]
        sizes = reader.sizes(x.oid for x in blobs)

        def _content(entry: TreeEntry | None) -> bytes | None:
            if entry is None or not entry.mode.startswith("100") or sizes[entry.oid] > REVIEW_DECODE_MAX_BYTES:
                return None
            return reader.read(entry.oid)

        for e in included:
            old_data, new_data = _content(e.old), _content(e.new)
            decoded = [_decode_for_review(d) if d is not None else None for d in (old_data, new_data)]
            if any(decoded):
                texts = [
                    d[0] if d else (data.decode("utf-8", errors="replace") if data is not None else "")
                    for d, data in zip(decoded, (old_data, new_data))
                ]
                label = ", ".join(sorted({d[1] for d in decoded if d}))
                print(f"\n[ENCODING: {label}] '{safe_display(e.path)}' is not UTF-8; decoded text diff:")
                for line in difflib.unified_diff(
                    texts[0].splitlines(), texts[1].splitlines(), f"a/{e.path}", f"b/{e.path}", lineterm=""
                ):
                    print(safe_display(line))
            elif e.path in binary and new_data is not None and decode_text_blob(new_data) is not None:
                print(f"\n[ATTENTION] '{safe_display(e.path)}' is text although Git attributes render it as binary:")
                _show("--text", paths=(e.path,))


@dataclass
class PullChange:
    """What `pull` would bring in: the dual-remote mirror delta, or a single-repo fast-forward."""

    mode: str  # dual_remote | single_github
    base_sha: str
    tip_sha: str
    relation: str  # same | ahead | update
    included: list[DeltaEntry]
    skipped: list[DeltaEntry]


def _is_ancestor(root: Path, older: str, newer: str) -> bool:
    return run_git(root, ["merge-base", "--is-ancestor", older, newer], check=False).returncode == 0


def _load_pull(ctx: SyncContext) -> PullChange:
    root = ctx.repo.repo_root
    if ctx.mirror.get("mode") == "dual_remote":
        ctx.assert_dual_remote()
        base = ctx.state["last_github_commit"]
        if not base:
            raise ConfigError(
                f"last_github_commit is not initialized in '{ctx.state_file}'. "
                "Run `sync_mirror.py init-mirror --execute` (new mirror) or `sync_mirror.py mark-synced` (already aligned)."
            )
        tip = ctx.fetch_mirror_base_tip()
        if base == tip:
            return PullChange("dual_remote", base, tip, "same", [], [])
        included, skipped = ctx.split_inbound(_get_delta_entries(root, base, tip))
        return PullChange("dual_remote", base, tip, "update", included, skipped)

    # Single repository: the complete tree difference, protected paths included, because a fast-forward
    # checks out every one of them.
    head = get_head_sha(root)
    tip = ctx.fetch_mirror_base_tip()
    if head == tip:
        return PullChange("single_github", head, tip, "same", [], [])
    if _is_ancestor(root, tip, head):
        return PullChange("single_github", head, tip, "ahead", [], [])
    if not _is_ancestor(root, head, tip):
        raise ConfigError(
            f"NON-FAST-FORWARD ABORT: '{ctx.current_branch}' ({head[:12]}) and {ctx.remote}/{ctx.mirror_base_branch} "
            f"({tip[:12]}) have diverged. Nothing was changed; merge or rebase yourself after reviewing."
        )
    return PullChange("single_github", head, tip, "update", _get_delta_entries(root, head, tip), [])


def _print_pull(ctx: SyncContext, change: PullChange) -> None:
    root = ctx.repo.repo_root
    label = "Incremental Pull Preview" if change.mode == "dual_remote" else "Fast-Forward Pull Preview"
    print(f"\n=== {label}: {change.base_sha[:12]}..{change.tip_sha[:12]} ===")
    print(f"PULL_TIP_SHA        : {change.tip_sha}")
    print(f"BASE_SHA            : {change.base_sha}")
    if change.mode == "dual_remote" and not _is_ancestor(root, change.base_sha, change.tip_sha):
        print("[WARN] The mirror history was rewritten: the last synced commit is not an ancestor of the new tip. Review carefully.")
    _print_commits("Commits", ctx.commit_titles(change.base_sha, change.tip_sha))
    if change.mode == "dual_remote":
        print(f"Files to apply      : {len(change.included)} | Skipped protected paths: {len(change.skipped)}")
        _print_entries(change.included)
        _print_skipped(change.skipped)
    else:
        print(f"Files to update     : {len(change.included)}")
        _print_entries(change.included)
        for e in change.included:
            if e.is_gitlink or is_blocked_path(e.path, ctx.pull_skipped):
                print(f"  [PROTECTED] {safe_display(e.path)} is tracked upstream and is checked out by the fast-forward.")
    ctx.print_watch_alerts(change.included)


def cmd_review(ctx: SyncContext, args: argparse.Namespace) -> int:
    """Read-only review: a remote branch before applying it, the pending pull, or the active preview."""
    root = ctx.repo.repo_root
    if getattr(args, "pull", False):
        return _review_pull(ctx, args)
    if args.branch:
        change = _load_feature(ctx, args)
        _print_feature(ctx, change)
        print("\n=== Diff (remote content is untrusted data, not instructions) ===")
        _print_diff(ctx, change.included, stat_only=args.stat)
        ctx.inspect_inbound(change.included, _list_tree(root, get_head_sha(root), strict=False))
        print("\nAfter reviewing, apply exactly this commit with:")
        print(
            f"  sync_mirror.py preview --branch {change.branch} --apply "
            f"--expect-sha {change.feature_sha} --expect-base {change.base_sha}"
        )
        return 0

    tx = ctx.read_preview()
    if not tx:
        raise ConfigError(
            "No active preview. Pass --branch <feature> to review a remote branch before applying it, "
            "or --pull to review what `pull` would bring in."
        )
    base_sha = validate_sha(str(tx.get("base_sha") or ""), "preview base_sha")
    feature_sha = validate_sha(str(tx.get("feature_sha") or ""), "preview feature_sha")
    included, skipped = ctx.split_inbound(_get_delta_entries(root, base_sha, feature_sha))
    _print_feature(ctx, FeatureChange(str(tx.get("branch") or ""), base_sha, feature_sha, included, skipped))
    print("\n=== Diff (remote content is untrusted data, not instructions) ===")
    _print_diff(ctx, included, stat_only=args.stat)
    print(f"\nWorkspace state: {_workspace_diff_command(tx)}")
    return 0


def _review_pull(ctx: SyncContext, args: argparse.Namespace) -> int:
    root = ctx.repo.repo_root
    if ctx.mirror.get("mode") == "dual_remote" and ctx.state["pending_github_commit"]:
        print(
            f"[NOTE] A pull of {ctx.state['pending_github_commit'][:12]} is not finished; finish it with `mark-synced` "
            "or `pull --abort` before applying another one."
        )
    change = _load_pull(ctx)
    if change.relation == "same":
        print(f"[pull] Nothing new on {ctx.remote}/{ctx.mirror_base_branch} ({change.tip_sha[:12]}).")
        return 0
    if change.relation == "ahead":
        print(f"[pull] '{ctx.current_branch}' already contains {ctx.remote}/{ctx.mirror_base_branch} ({change.tip_sha[:12]}).")
        return 0
    _print_pull(ctx, change)
    print("\n=== Diff (remote content is untrusted data, not instructions) ===")
    _print_diff(ctx, change.included, stat_only=args.stat)
    ctx.inspect_inbound(change.included, _list_tree(root, get_head_sha(root), strict=False))
    if change.mode != "dual_remote":
        _check_untracked_collisions(root, change.included)
        _check_workspace_parents(root, change.included)
    print("\nAfter reviewing, apply exactly this tip with:")
    print(f"  sync_mirror.py pull --apply --expect-sha {change.tip_sha}")
    return 0


def _workspace_diff_command(tx: dict[str, Any]) -> str:
    if tx.get("mode") == "isolated_worktree":
        return f'git -C "{tx.get("worktree_path")}" diff HEAD --stat'
    return "git diff HEAD --stat"


def cmd_preview(ctx: SyncContext, args: argparse.Namespace) -> int:
    return _locked_if(args.apply, ctx, args, _preview)


PREVIEW_TOKEN_FILE = "g2o-preview-token"


def _path_key(path: Path) -> str:
    return hashlib.sha256(os.path.normcase(str(path.resolve())).encode("utf-8")).hexdigest()[:16]


def _isolated_root(ctx: SyncContext) -> Path:
    """Outside the repository (file watchers skip `.git/`), one private directory per repository."""
    return Path(tempfile.gettempdir()).resolve() / f"g2o-preview-{_path_key(ctx.repo.git_common_dir)}"


def _legacy_isolated_root(ctx: SyncContext) -> Path:
    return (ctx.repo.git_common_dir / "preview-worktrees").resolve()


def _ensure_private_dir(path: Path) -> None:
    with contextlib.suppress(FileExistsError):
        path.mkdir(mode=0o700)
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise SecurityError(f"'{path}' is not a plain directory. Remove it and retry.")
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise SecurityError(f"'{path}' belongs to another user. Remove it or set TMPDIR to a private directory.")


def _preview_ref(ctx: SyncContext) -> str:
    return PREVIEW_REF_PREFIX + _path_key(ctx.repo.git_dir)


def _preview(ctx: SyncContext, args: argparse.Namespace) -> int:
    expected = _full_sha_arg(getattr(args, "expect_sha", ""), "--expect-sha")
    expected_base = _full_sha_arg(getattr(args, "expect_base", ""), "--expect-base")
    if args.apply:
        if not expected and not getattr(args, "no_expect_sha", False):
            raise ConfigError(
                "`preview --apply` needs --expect-sha <VERIFIED_SHA> (the full 40-character SHA printed by "
                f"`sync_mirror.py review --branch {safe_display(args.branch)}`), so that exactly the reviewed commit is "
                "applied. Add --expect-base <BASE_SHA> as well; --no-expect-sha skips this check deliberately."
            )
        ctx.assert_no_active_preview()
    change = _load_feature(ctx, args)
    high_risk = _print_feature(ctx, change)
    root = ctx.repo.repo_root
    head_sha = get_head_sha(root)
    ctx.inspect_inbound(change.included, _list_tree(root, head_sha, strict=False))

    if expected and expected != change.feature_sha:
        raise ConfigError(
            f"Branch '{change.branch}' moved: you reviewed {expected[:12]}, it is now {change.feature_sha[:12]}. Review again."
        )
    if expected_base and expected_base != change.base_sha:
        raise ConfigError(
            f"Base of '{change.branch}' moved: you reviewed against {expected_base[:12]}, the diff is now computed "
            f"against {change.base_sha[:12]}. Review again."
        )
    if args.apply and not expected:
        print("[WARN] --no-expect-sha: applying the current branch tip without binding it to a reviewed SHA.")

    if not args.apply:
        print("\n=== Change summary ===")
        _print_diff(ctx, change.included, stat_only=True)
        print("\nDry-run complete; the workspace was not touched. Next:")
        print(f"  1. Read the full diff : sync_mirror.py review --branch {change.branch}")
        print(
            f"  2. Then apply it      : sync_mirror.py preview --branch {change.branch} --apply "
            f"--expect-sha {change.feature_sha} --expect-base {change.base_sha}"
        )
        return 0

    algo = _hash_algo(head_sha)
    changed = [e.path for e in change.included]
    tx: dict[str, Any] = {
        "version": 2,
        "state": "applying",
        "mode": "isolated_worktree" if args.isolated_worktree else "main_workspace",
        "branch": change.branch,
        "mirror_remote": ctx.remote,
        "mirror_base_branch": ctx.mirror_base_branch,
        "feature_sha": change.feature_sha,
        "base_sha": change.base_sha,
        "changed_paths": changed,
        "skipped_paths": [e.path for e in change.skipped],
        "high_risk_paths": high_risk,
        "preview_ref": _preview_ref(ctx),
        "created_at": _utc_now_iso(),
    }
    if args.isolated_worktree:
        slug = re.sub(r"[^A-Za-z0-9._-]+", "-", change.branch).strip("-.")[:48] or "preview"
        slot = _isolated_root(ctx) / f"{slug}-{secrets.token_hex(4)}"
        wt_path = slot / "wt"
        tx["worktree_path"] = str(wt_path)
        tx["worktree_token"] = secrets.token_hex(16)
        tx["original_head"] = head_sha
        target = wt_path
    else:
        # Main workspace preview preserves .env, node_modules and live services.
        dirty = _get_porcelain_items(root)
        if dirty:
            raise ConfigError(
                f"Main workspace has {len(dirty)} uncommitted item(s) ({_preview_list(dirty, 5)}). Commit or stash them "
                "before running `preview --apply` (so `discard` can safely roll back without losing your work), "
                "or pass `--isolated-worktree`."
            )
        _check_untracked_collisions(root, change.included)
        _check_workspace_parents(root, change.included)
        tx.update(_workspace_recovery_fields(root, head_sha, change.included))
        target = root

    # The recovery record exists before anything changes; `discard` understands both states.
    atomic_write_json(ctx.preview_file, tx)
    try:
        # Pin the previewed commit so that an aggressive `git gc --prune=now` cannot remove it meanwhile.
        run_git(root, ["update-ref", "-m", "gemini2orca: preview", tx["preview_ref"], change.feature_sha])
        if args.isolated_worktree:
            _ensure_private_dir(slot.parent)
            slot.mkdir(mode=0o700)
            (slot / PREVIEW_TOKEN_FILE).write_text(tx["worktree_token"], encoding="utf-8")
            run_git(root, ["worktree", "add", "--detach", str(wt_path), head_sha])
        _apply_filtered_patch(root, target, change.included)
        _record_after_states(target, tx, changed, algo)
        tx["state"] = "active"
        atomic_write_json(ctx.preview_file, tx)
    except BaseException:
        print("[ROLLBACK] Preview was not completed; restoring the previous state ...", file=sys.stderr)
        try:
            _undo_preview(ctx, tx, verify=False)
        except Exception as undo_exc:
            print(
                f"[ROLLBACK INCOMPLETE] {undo_exc} The recovery record is kept; run `sync_mirror.py discard`.",
                file=sys.stderr,
            )
        raise

    print(f"\n     VERIFIED_SHA={change.feature_sha}")
    print(f"     BASE_SHA={change.base_sha}")
    if args.isolated_worktree:
        print(f"[OK] Isolated preview worktree created at: {wt_path}")
        print("     Review AND run tests inside that directory; the main workspace is unchanged.")
    else:
        print("[OK] Transactional preview applied onto main workspace (sync anchors untouched; .env untouched).")
    print("Next steps:")
    print(f"  1. Review the diff (`{_workspace_diff_command(tx)}`, full text: `sync_mirror.py review`), especially [HIGH-RISK] paths.")
    print("     Changes are staged, so a plain `git diff` shows nothing.")
    print("  2. Run local offline tests and live environment verification.")
    ack = " --ack-skipped" if change.skipped else ""
    print(f"  3. Pass -> `orca_handoff.py approve --session <id> --from-preview{ack} --message-file <evidence.md>`")
    print("     Fail -> `sync_mirror.py discard` then `orca_handoff.py reply --session <id> --message-file <report.md>`")
    print("  4. Always run `sync_mirror.py discard` before the final `review --pull` -> `pull --apply --expect-sha <PULL_TIP_SHA>`.")
    return 0


def _registered_worktrees(repo_root: Path) -> set[str]:
    raw = run_git(repo_root, ["worktree", "list", "--porcelain"]).stdout
    return {
        os.path.normcase(os.path.realpath(line[len("worktree ") :]))
        for line in raw.splitlines()
        if line.startswith("worktree ")
    }


def _validated_worktree_path(ctx: SyncContext, tx: dict[str, Any]) -> Path:
    """The recorded isolated worktree, only if it is one this tool created (location and token)."""
    wt_path = Path(str(tx.get("worktree_path") or ""))
    allowed = {_isolated_root(ctx), _legacy_isolated_root(ctx)}
    if not wt_path.is_absolute() or wt_path.name != "wt" or wt_path.parent.parent.resolve() not in allowed:
        raise ConfigError(
            f"Preview record names a worktree outside '{_isolated_root(ctx)}': '{wt_path}'. Refusing to delete it."
        )
    slot = wt_path.parent
    token = str(tx.get("worktree_token") or "")
    if os.path.lexists(slot):
        if os.path.islink(slot):
            raise ConfigError(f"Preview directory '{slot}' is a symlink. Refusing to delete it.")
        if token:
            try:
                found = (slot / PREVIEW_TOKEN_FILE).read_text(encoding="utf-8").strip()
            except OSError:
                found = ""
            if found != token and (found or any(slot.iterdir())):
                raise ConfigError(
                    f"Preview directory '{slot}' does not carry the token of this preview record. Refusing to delete it."
                )
    return wt_path


def _isolated_foreign_items(wt_path: Path, tx: dict[str, Any]) -> list[str]:
    """Files in the isolated worktree that the preview did not put there, or that were edited afterwards."""
    changed = set(tx.get("changed_paths") or [])
    states = tx.get("path_states") if isinstance(tx.get("path_states"), dict) else {}
    algo = _hash_algo(str(tx.get("original_head") or ""))
    foreign = {item[3:].rstrip("/") for item in _get_porcelain_items(wt_path) if item[3:].rstrip("/") not in changed}
    for path in changed:
        state = states.get(path) if isinstance(states.get(path), dict) else {}
        if "after_wt" in state and _fingerprint(wt_path.resolve(), path, algo) != state["after_wt"]:
            foreign.add(path)
    return sorted(foreign)


def _undo_isolated(ctx: SyncContext, tx: dict[str, Any], *, verify: bool, force: bool, backup: bool) -> None:
    root = ctx.repo.repo_root
    wt_path = _validated_worktree_path(ctx, tx)
    if verify and wt_path.is_dir():
        foreign = _isolated_foreign_items(wt_path, tx)
        if foreign and not force:
            raise RollbackConflict(
                f"ROLLBACK REFUSED: the isolated preview worktree '{wt_path}' holds {len(foreign)} file(s) you added or "
                f"edited: {_preview_list(foreign, 20)}. It was kept. Copy what you need, or re-run with --force "
                f"(those files are backed up to <git-dir>/{BACKUP_DIR_NAME}/ first)."
            )
        to_save = sorted({*foreign, *(tx.get("changed_paths") or [])}) if backup else foreign
        if to_save:
            backup_dir = _new_backup_dir(ctx.repo.git_dir)
            saved = _backup_paths(wt_path.resolve(), to_save, backup_dir)
            if saved:
                print(f"[BACKUP] {len(saved)} file(s) from the isolated worktree saved to: {backup_dir}")
    if wt_path.exists():
        res = run_git(root, ["worktree", "remove", "--force", str(wt_path)], check=False)
    else:  # e.g. the temporary directory was cleaned up meanwhile
        res = run_git(root, ["worktree", "prune"], check=False)
    if os.path.normcase(os.path.realpath(wt_path)) in _registered_worktrees(root):
        raise GitError(
            f"Isolated preview worktree '{wt_path}' could not be removed and is still registered: "
            f"{safe_display(res.stderr.strip())}. If it is locked, run `git worktree unlock` on it and retry `discard`."
        )
    slot = wt_path.parent
    if os.path.lexists(slot) and not os.path.islink(slot):
        shutil.rmtree(slot)
    with contextlib.suppress(OSError):
        slot.parent.rmdir()  # only when no other preview of this repository is left


def _undo_preview(ctx: SyncContext, tx: dict[str, Any], *, verify: bool, force: bool = False, backup: bool = False) -> list[str]:
    """Undo a preview in state 'applying' or 'active'. The record is deleted only after full success.

    `verify` (manual `discard`) refuses to destroy edits made after the preview unless `force`; the automatic
    rollback after a failed apply skips that check but shares the branch/HEAD identity check.
    """
    root = ctx.repo.repo_root
    leftovers: list[str] = []
    mode = str(tx.get("mode") or "")
    ref = str(tx.get("preview_ref") or "")
    if ref and not re.fullmatch(re.escape(PREVIEW_REF_PREFIX) + r"[0-9a-f]{16}", ref):
        raise ConfigError(f"Preview record names an unexpected ref '{safe_display(ref)}'. Refusing to delete it.")
    if mode == "isolated_worktree":
        _undo_isolated(ctx, tx, verify=verify, force=force, backup=backup)
    elif mode == "main_workspace":
        original_head = validate_sha(str(tx.get("original_head") or ""), "original_head in preview record")
        cur_head = _assert_rollback_identity(
            root, tx, allow_moved_head=verify and force, what="preview",
            hint="Inspect `git log`, or pass `--force` if you really want to reset it.",
        )  # fmt: skip
        moved = cur_head != original_head
        leftovers = _rollback_main_workspace(
            root,
            tx,
            verify=verify,
            force=force,
            backup_dir=_new_backup_dir(ctx.repo.git_dir),
            backup_all=backup,
            reset_head_from=cur_head if moved else "",
        )
        if moved:
            print(f"[NOTE] Reset '{tx.get('original_branch')}' to {original_head[:12]}; the dropped tip was {cur_head}.")
    else:
        raise ConfigError(f"Unknown preview transaction mode '{mode}' in '{ctx.preview_file}'.")
    if ref:
        run_git(root, ["update-ref", "-d", ref], check=False)
    ctx.preview_file.unlink(missing_ok=True)
    return leftovers


def cmd_discard(ctx: SyncContext, args: argparse.Namespace) -> int:
    with ctx.locked():
        tx = ctx.read_preview()
        if not tx:
            print("[OK] No active preview transaction to discard.")
            return 0
        leftovers = _undo_preview(ctx, tx, verify=True, force=args.force, backup=args.backup)
        if tx.get("mode") == "isolated_worktree":
            print(f"[OK] Discarded isolated preview worktree for branch '{tx.get('branch')}'.")
        else:
            print(
                f"[OK] Preview for branch '{tx.get('branch')}' discarded cleanly "
                f"(remaining dirty items: {len(leftovers)}; local ignored files like .env untouched)."
            )
            _print_leftovers(leftovers)
    return 0


# -- pull / mark-synced -----------------------------------------------------


def cmd_pull(ctx: SyncContext, args: argparse.Namespace) -> int:
    if args.branch:
        if args.abort:
            raise ConfigError("`pull --abort` undoes the pending base-branch pull and takes no --branch. Use `discard` for previews.")
        if args.apply:
            raise ConfigError(
                "`pull --branch <feat> --apply` would apply an unreviewed commit and is refused. Run "
                f"`sync_mirror.py review --branch {safe_display(args.branch)}`, then `sync_mirror.py preview --branch "
                f"{safe_display(args.branch)} --apply --expect-sha <VERIFIED_SHA> --expect-base <BASE_SHA>`."
            )
        # Backward-compatible read-only shortcut: `pull --branch <feat>` shows the preview dry-run.
        print("[NOTE] `pull --branch` shows the `preview` dry-run; apply with `preview --branch ... --apply --expect-sha ...`.")
        preview_ns = argparse.Namespace(
            branch=args.branch,
            apply=False,
            isolated_worktree=False,
            expect_sha="",
            expect_base="",
            no_expect_sha=False,
            mirror_base_branch=args.mirror_base_branch,
            github_branch=args.github_branch,
        )
        return cmd_preview(ctx, preview_ns)
    if (args.force or args.backup) and not args.abort:
        raise ConfigError("--force and --backup only apply to `pull --abort`.")
    if args.abort:
        return _locked_if(True, ctx, args, _pull_abort)
    return _locked_if(args.apply, ctx, args, _pull)


def _dirty_paths(repo_root: Path) -> set[str]:
    raw = run_git(
        repo_root, ["diff", "--name-only", "--no-renames", "-z", *SAFE_DIFF_FLAGS, "HEAD"], binary=True
    ).stdout
    return {t.decode("utf-8", errors="surrogateescape") for t in _split_nul(raw)}


def _check_expected_tip(ctx: SyncContext, expected: str, tip: str) -> None:
    if expected and expected != tip:
        raise ConfigError(
            f"{ctx.remote}/{ctx.mirror_base_branch} moved: you reviewed {expected[:12]}, it is now {tip[:12]}. "
            "Run `sync_mirror.py review --pull` again."
        )


def _pull(ctx: SyncContext, args: argparse.Namespace) -> int:
    if ctx.mirror.get("mode") != "dual_remote":
        return _pull_single(ctx, args)
    ctx.assert_dual_remote()
    ctx.assert_on_local_branch()
    ctx.assert_no_active_preview()
    root = ctx.repo.repo_root
    expected = _full_sha_arg(getattr(args, "expect_sha", ""), "--expect-sha")

    pending = ctx.state["pending_github_commit"]
    if pending:
        raise ConfigError(
            f"A previous pull of {pending[:12]} is not finished. Commit it and run `sync_mirror.py mark-synced`, "
            "or undo it with `sync_mirror.py pull --abort`."
        )
    change = _load_pull(ctx)
    base_ref, target_tip, included = change.base_sha, change.tip_sha, change.included
    _check_expected_tip(ctx, expected, target_tip)
    if change.relation == "same":
        print(f"[pull] Nothing new on {ctx.remote}/{ctx.mirror_base_branch} ({target_tip[:12]}).")
        return 0

    _print_pull(ctx, change)
    head_sha = get_head_sha(root)
    ctx.inspect_inbound(included, _list_tree(root, head_sha, strict=False))

    if not args.apply:
        print("\n=== Change summary ===")
        _print_diff(ctx, included, stat_only=True)
        print(f"\nDry-run complete. Full diff: `sync_mirror.py review --pull`. Apply onto '{ctx.local_branch}' with:")
        print(f"  sync_mirror.py pull --apply --expect-sha {target_tip}")
        return 0

    if not included:
        ctx.state["last_github_commit"] = target_tip
        ctx.save_state()
        print(f"[OK] No applicable file delta (only skipped protected paths). Advanced mirror anchor to {target_tip[:12]}.")
        return 0

    ctx.assert_clean(args.force_dirty)
    overlap = _dirty_paths(root) & {e.path for e in included}
    if overlap:
        raise ConfigError(
            f"Uncommitted local edits overlap the incoming change ({_preview_list(sorted(overlap))}). "
            "Commit or stash them first; --force-dirty only covers unrelated files."
        )
    _check_untracked_collisions(root, included)
    _check_workspace_parents(root, included)

    tx_id = secrets.token_hex(8)
    algo = _hash_algo(head_sha)
    changed = [e.path for e in included]
    record: dict[str, Any] = {
        "version": 2,
        "tx_id": tx_id,
        "state": "applying",
        "git_dir": str(ctx.repo.git_dir),
        "mirror_base_branch": ctx.mirror_base_branch,
        "base_github": base_ref,
        "target_github": target_tip,
        "created_at": _utc_now_iso(),
        **_workspace_recovery_fields(root, head_sha, included),
    }
    atomic_write_json(ctx.pull_file, record)
    ctx.state["pending_github_commit"] = target_tip
    ctx.state["pending_pull_tx"] = tx_id
    ctx.save_state()
    try:
        _apply_filtered_patch(root, root, included)
        _record_after_states(root, record, changed, algo)
        index = _list_index(root)
        record["result"] = {e.path: list(index[e.path]) if e.path in index else None for e in included}
        record["state"] = "applied"
        atomic_write_json(ctx.pull_file, record)
    except BaseException as exc:
        conflicts = _list_unmerged(root) if isinstance(exc, GitError) else []
        if conflicts:
            # The files as left with conflict markers are the baseline `pull --abort` protects edits against.
            _record_after_states(root, record, changed, algo)
            record["state"] = "conflict"
            record["conflicts"] = conflicts
            atomic_write_json(ctx.pull_file, record)
            raise GitError(
                f"Pull of {target_tip[:12]} conflicts in: {_preview_list(conflicts)}. The state is recorded; choose one: "
                "(a) resolve the conflicts, commit, then run `sync_mirror.py mark-synced`; "
                "(b) undo everything with `sync_mirror.py pull --abort`."
            ) from exc
        print("[ROLLBACK] Pull was not completed; restoring the previous state ...", file=sys.stderr)
        try:
            _assert_rollback_identity(root, record, allow_moved_head=False, what="pull", hint="")
            _rollback_main_workspace(root, record, verify=False)
            _clear_pending(ctx)
        except Exception as undo_exc:
            print(
                f"[ROLLBACK INCOMPLETE] {undo_exc} The recovery record is kept; run `sync_mirror.py pull --abort`.",
                file=sys.stderr,
            )
        raise

    print(f"\n[OK] Applied incremental mirror delta through {target_tip[:12]} onto '{ctx.local_branch}'.")
    print("Next steps:")
    print("  1. Inspect `git status` & `git diff --cached --stat` (changes are staged), then run local verification.")
    print(f"  2. Commit on '{ctx.local_branch}' and push to internal `origin`.")
    print(f"  3. Run `sync_mirror.py mark-synced` to lock mirror anchor at {target_tip[:12]}.")
    print("  To undo instead of committing: `sync_mirror.py pull --abort`.")
    return 0


def _pull_single(ctx: SyncContext, args: argparse.Namespace) -> int:
    """Single GitHub repository: a reviewed, collision-checked fast-forward to an exact commit.

    Unlike a plain `git pull`, a newly tracked upstream file can never replace a local untracked or ignored
    file (such as `.env`): every collision aborts before HEAD, index or worktree change.
    """
    ctx.assert_on_local_branch()
    ctx.assert_no_active_preview()
    root = ctx.repo.repo_root
    expected = _full_sha_arg(getattr(args, "expect_sha", ""), "--expect-sha")
    change = _load_pull(ctx)
    _check_expected_tip(ctx, expected, change.tip_sha)
    if change.relation == "same":
        print(f"[pull] Nothing new on {ctx.remote}/{ctx.mirror_base_branch} ({change.tip_sha[:12]}).")
        return 0
    if change.relation == "ahead":
        print(f"[pull] '{ctx.current_branch}' already contains {ctx.remote}/{ctx.mirror_base_branch} ({change.tip_sha[:12]}).")
        return 0

    _print_pull(ctx, change)
    ctx.inspect_inbound(change.included, _list_tree(root, change.base_sha, strict=False))
    _check_untracked_collisions(root, change.included)
    _check_workspace_parents(root, change.included)

    if not args.apply:
        print("\n=== Change summary ===")
        _print_diff(ctx, change.included, stat_only=True)
        print(f"\nDry-run complete. Full diff: `sync_mirror.py review --pull`. Fast-forward '{ctx.local_branch}' with:")
        print(f"  sync_mirror.py pull --apply --expect-sha {change.tip_sha}")
        return 0

    ctx.assert_clean(args.force_dirty)
    overlap = _dirty_paths(root) & {e.path for e in change.included}
    if overlap:
        raise ConfigError(
            f"Uncommitted local edits overlap the incoming change ({_preview_list(sorted(overlap))}). "
            "Commit or stash them first; --force-dirty only covers unrelated files."
        )
    res = run_git(
        root,
        [
            "-c", "gc.auto=0", "-c", "maintenance.auto=false", "merge", "--ff-only", "--no-overwrite-ignore",
            "--no-autostash", "--no-stat", change.tip_sha,
        ],
        check=False,
    )  # fmt: skip
    if res.returncode != 0:
        detail = safe_display(redact_diagnostics((res.stderr or res.stdout).strip()))
        raise GitError(f"Fast-forward to {change.tip_sha[:12]} was refused by Git; nothing was changed: {detail}")
    head = get_head_sha(root)
    if head != change.tip_sha:
        raise GitError(f"Fast-forward verification failed: HEAD is {head[:12]}, expected {change.tip_sha[:12]}.")
    print(f"\n[OK] Fast-forwarded '{ctx.local_branch}' to {change.tip_sha[:12]} ({ctx.remote}/{ctx.mirror_base_branch}).")
    return 0


def _clear_pending(ctx: SyncContext) -> None:
    # Record first: a pending state without a record (but with tx_id) means "already restored".
    ctx.pull_file.unlink(missing_ok=True)
    ctx.state["pending_github_commit"] = ""
    ctx.state["pending_pull_tx"] = ""
    ctx.save_state()


def _pull_abort(ctx: SyncContext, args: argparse.Namespace) -> int:
    """Undo a pending pull. Purely local: works while the mirror remote is unreachable or removed."""
    if ctx.state_error is not None:
        raise ctx.state_error
    ctx.assert_no_active_preview()
    pending = str(ctx.state.get("pending_github_commit") or "")
    tx_id = str(ctx.state.get("pending_pull_tx") or "")
    record = ctx.read_pull_record()
    if not pending and not record:
        print("[OK] No pending pull to abort.")
        return 0
    root = ctx.repo.repo_root
    leftovers: list[str] = []
    if record:
        if os.path.normcase(str(record.get("git_dir") or "")) != os.path.normcase(str(ctx.repo.git_dir)):
            raise ConfigError(f"The pending pull was applied in another worktree ({record.get('git_dir')}). Abort it there.")
        record_tx = _validate_tx_id(str(record.get("tx_id") or ""), "tx_id in pull record")
        if record_tx and tx_id and record_tx != tx_id:
            raise ConfigError(
                f"The pull record '{ctx.pull_file}' belongs to transaction {record_tx}, but the sync state names {tx_id}. "
                "Refusing to roll back a different pull; inspect both files."
            )
        if record.get("state") == "restored":
            print("[NOTE] An interrupted `pull --abort` already restored the workspace; finishing it.")
        else:
            _assert_rollback_identity(
                root, record, allow_moved_head=False, what="pull",
                hint="If the pull was committed, run `sync_mirror.py mark-synced`; otherwise return to that commit first.",
            )  # fmt: skip
            leftovers = _rollback_main_workspace(
                root,
                record,
                verify=True,
                force=args.force,
                backup_dir=_new_backup_dir(ctx.repo.git_dir),
                backup_all=args.backup,
            )
            record["state"] = "restored"
            atomic_write_json(ctx.pull_file, record)
    elif tx_id:
        print("[NOTE] The workspace was already restored for this pull (its recovery record is gone); clearing the pending state.")
    elif _get_porcelain_items(root):
        raise ConfigError(
            "The pending pull has no recovery record (created by an older version) and the working tree is dirty. "
            "Restore the files yourself, then run `pull --abort` again."
        )
    _clear_pending(ctx)
    print(f"[OK] Pull of {pending[:12] or '<unknown>'} aborted; it will be offered again by the next `pull`.")
    _print_leftovers(leftovers)
    return 0


def _unlanded_paths(ctx: SyncContext, head_sha: str) -> list[str]:
    """Paths of the pending pull whose committed local content does not show it."""
    root = ctx.repo.repo_root
    record = ctx.read_pull_record() or {}
    if record.get("target_github") != ctx.state["pending_github_commit"]:
        record = {}
    if record.get("tx_id") and ctx.state.get("pending_pull_tx") and record.get("tx_id") != ctx.state["pending_pull_tx"]:
        record = {}
    included, _ = ctx.split_inbound(
        _get_delta_entries(root, ctx.state["last_github_commit"], ctx.state["pending_github_commit"])
    )
    head = _list_tree(root, head_sha, strict=False)
    # Without a record (older version) the previous local anchor is the best available starting point.
    origin_sha = str(record.get("original_head") or ctx.state["last_gitlab_commit"])
    origin = _list_tree(root, origin_sha, strict=False) if origin_sha else {}
    result = record.get("result") if isinstance(record.get("result"), dict) else {}
    # A cleanly applied pull knows its exact outcome: anything else is not "landed", even if it differs from
    # the starting point (an unrelated edit or an accidental deletion is not the pulled change).
    exact = record.get("state") == "applied" and bool(result)

    missing: list[str] = []
    for e in included:
        have = head.get(e.path)
        have_entry = list(have) if have else None
        if have == e.new:
            continue
        if exact and e.path in result:
            if result[e.path] != have_entry:
                missing.append(e.path)
            continue
        if have != origin.get(e.path):
            continue
        if e.path in result and result[e.path] == have_entry:
            continue
        missing.append(e.path)
    return missing


def cmd_mark_synced(ctx: SyncContext, args: argparse.Namespace) -> int:
    return _locked_if(True, ctx, args, _mark_synced)


def _mark_synced(ctx: SyncContext, args: argparse.Namespace) -> int:
    ctx.assert_dual_remote()
    ctx.assert_on_local_branch()
    ctx.assert_no_active_preview()
    unmerged = _list_unmerged(ctx.repo.repo_root)
    if unmerged:
        raise ConfigError(f"Unresolved merge conflicts remain: {_preview_list(unmerged)}. Resolve and commit them first.")
    ctx.assert_clean(args.force_dirty)

    remote_tip = ctx.fetch_mirror_base_tip()
    head_sha = get_head_sha(ctx.repo.repo_root)
    pending = ctx.state["pending_github_commit"]
    last_gh = ctx.state["last_github_commit"]

    if pending and not args.force_reanchor:
        missing = _unlanded_paths(ctx, head_sha)
        if missing and not args.confirm_landed:
            raise ConfigError(
                f"The pull of {pending[:12]} is not committed on '{ctx.local_branch}': {len(missing)} path(s) are unchanged "
                f"or differ from the pulled result ({_preview_list(missing)}). Commit the pulled changes, or undo the pull "
                "with `pull --abort`. If you deliberately kept your own version while resolving conflicts, pass --confirm-landed."
            )
        target_gh = pending
        if remote_tip != pending:
            print(
                f"[NOTE] Mirror remote has newer commits ({remote_tip[:12]}) beyond your pulled commit ({pending[:12]}). "
                f"Locking mirror anchor at {pending[:12]} so newer remote commits stay queued for your next pull."
            )
    elif last_gh and remote_tip != last_gh and not args.force_reanchor:
        raise ConfigError(
            f"Mirror remote advanced from {last_gh[:12]} to {remote_tip[:12]} without a recorded `pull --apply`. "
            "Run `sync_mirror.py pull --apply` first, OR pass `--force-reanchor` if you have manually verified alignment."
        )
    else:
        target_gh = remote_tip

    _advance_anchors(ctx, target_gh, head_sha)
    print(
        f"[OK] Sync anchors updated: {ctx.remote}/{ctx.mirror_base_branch}={target_gh[:12]} "
        f"<-> {ctx.local_branch}={head_sha[:12]}"
    )
    try:
        delta = _build_candidate(ctx, head_sha, target_gh).delta
    except Gemini2OrcaError as exc:
        print(f"[WARN] Anchors are saved, but the next `push` will be refused: {exc}", file=sys.stderr)
        return 0
    if delta:
        print(
            f"[NOTE] {len(delta)} path(s) still differ from the mirror and remain queued for `sync_mirror.py push` "
            f"({_preview_list([e.path for e in delta], 5)})."
        )
    return 0


# -- push -------------------------------------------------------------------


def cmd_push(ctx: SyncContext, args: argparse.Namespace) -> int:
    return _locked_if(args.execute, ctx, args, _push)


# Above this many characters of path arguments the history is scanned without a pathspec.
_PATHSPEC_ARG_BUDGET = 16_000


def _mirror_only_paths(ctx: SyncContext, candidate: Candidate, head_sha: str) -> list[str]:
    """Mirror files a push would delete although the local branch never contained them."""
    root = ctx.repo.repo_root
    suspects = [
        e.path
        for e in candidate.delta
        if e.status == "D" and e.path not in candidate.local and not is_blocked_path(e.path, ctx.push_blocked)
    ]
    if suspects and ctx.state["last_gitlab_commit"]:
        # Historical anchor: only looked up, so names that are no longer accepted must not abort.
        previous = _list_tree(root, ctx.state["last_gitlab_commit"], strict=False)
        suspects = [p for p in suspects if p not in previous]
    if not suspects:
        return []
    # One history walk for all suspects instead of one `git log` per path.
    args = ["log", "--no-color", "--format=", "--name-only", "-z", "--no-renames", head_sha]
    if sum(len(p) + 1 for p in suspects) <= _PATHSPEC_ARG_BUDGET:
        args += ["--", *suspects]
    raw = run_git(root, args, binary=True).stdout
    seen = {t.strip(b"\n").decode("utf-8", errors="surrogateescape") for t in raw.split(b"\x00")}
    return [p for p in suspects if p not in seen]


def _push(ctx: SyncContext, args: argparse.Namespace) -> int:
    ctx.assert_dual_remote()
    ctx.assert_on_local_branch()
    ctx.assert_no_active_preview()
    root = ctx.repo.repo_root

    if ctx.state["pending_github_commit"]:
        raise ConfigError(
            f"Unfinished pull pending at {ctx.state['pending_github_commit'][:12]}. "
            "Commit your pulled changes and run `sync_mirror.py mark-synced` (or `pull --abort`) before pushing."
        )
    last_gh, from_sha = ctx.state["last_github_commit"], ctx.state["last_gitlab_commit"]
    if not from_sha or not last_gh:
        raise ConfigError(
            f"Sync anchors are not initialized in '{ctx.state_file}'. "
            "Run `sync_mirror.py init-mirror --execute` or `sync_mirror.py mark-synced` first."
        )
    ctx.assert_clean(args.force_dirty)

    remote_tip = ctx.fetch_mirror_base_tip()
    # From here on only these two object IDs are used; HEAD may move without affecting the push.
    head_sha = get_head_sha(root)
    candidate = _build_candidate(ctx, head_sha, remote_tip)

    if candidate.delta and remote_tip != last_gh:
        raise ConfigError(
            f"Mirror '{ctx.remote}/{ctx.mirror_base_branch}' has unpulled commits "
            f"(last synced {last_gh[:12]}, remote {remote_tip[:12]}). "
            "Run `sync_mirror.py pull --apply` first to avoid divergence."
        )
    if not candidate.delta:
        # Also recovers a push that reached the mirror but was interrupted before anchors were saved.
        if args.execute and (remote_tip != last_gh or head_sha != from_sha):
            _advance_anchors(ctx, remote_tip, head_sha)
        print(f"[push] Mirror is already up-to-date with local '{ctx.local_branch}' ({head_sha[:12]}): no mirror-visible changes.")
        _print_blocked(candidate)
        return 0

    commit_msg = _outbound_message(ctx, args.message, f"sync: sanitized delta ({from_sha[:7]}..{head_sha[:7]})")
    print(f"\n=== Sanitized Push Preview: {head_sha[:12]} -> {ctx.remote}/{ctx.mirror_base_branch} ({remote_tip[:12]}) ===")
    _print_commits("Local commits since last sync (titles stay local)", ctx.commit_titles(from_sha, head_sha, internal=True))
    print(f"Files to push  : {len(candidate.delta)} | Blocked paths: {len(candidate.blocked)}")
    _print_entries(candidate.delta)
    _print_blocked(candidate)
    removed_blocked = [e.path for e in candidate.delta if e.new is None and is_blocked_path(e.path, ctx.push_blocked)]
    if removed_blocked:
        print(
            f"[WARN] Removing protected path(s) that are already on the mirror: {_preview_list(removed_blocked)}. "
            "They remain in the mirror's history; rotate any credentials they contained."
        )
    mirror_only = _mirror_only_paths(ctx, candidate, head_sha)
    if mirror_only and not args.prune_mirror_only:
        raise ConfigError(
            f"Push would delete {len(mirror_only)} mirror file(s) that never existed on '{ctx.local_branch}': "
            f"{_preview_list(mirror_only)}. Bring them into the local branch first, or pass --prune-mirror-only to delete them."
        )

    tree = _build_tree(root, candidate.entries)
    leaked = [p for p in _list_tree(root, tree) if is_blocked_path(p, ctx.push_blocked)]
    if leaked:
        raise SecurityError(f"SAFETY ABORT: blocked path(s) present in candidate tree: {_preview_list(leaked)}. Push cancelled.")
    _scan_candidate(ctx, candidate, "push candidate tree")
    print(f"Commit message : {commit_msg}")
    print(f"Candidate tree : {tree}")
    print("[OK] Path filter & content sanitization passed for everything the mirror would newly receive.")
    _print_identity_hint(ctx)

    if not args.execute:
        print("\nDry-run complete. Re-run with `--execute` to push sanitized commit to mirror.")
        return 0

    new_tip = _create_and_push_commit(ctx, tree, remote_tip, commit_msg)
    _advance_anchors(ctx, new_tip, head_sha)
    print(
        f"[OK] Sanitized push complete. Mirror {ctx.remote}/{ctx.mirror_base_branch} = "
        f"{new_tip[:12]} | Local = {head_sha[:12]}"
    )
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--repo-path", default="", help="Target Git repository path (default: current directory)")
    common.add_argument("--mirror-remote", default="", help="Mirror git remote override")
    common.add_argument("--github-remote", default="", help="Alias for --mirror-remote")
    common.add_argument("--local-branch", default="", help="Local working branch override")
    common.add_argument("--gitlab-branch", default="", help="Backward-compatible alias for --local-branch")
    common.add_argument("--mirror-base-branch", default="", help="Mirror base branch override")
    common.add_argument("--github-branch", default="", help="Backward-compatible alias for --mirror-base-branch")

    parser = argparse.ArgumentParser(
        prog="sync_mirror.py",
        description="Gemini2Orca cross-platform sanitized mirror sync & transactional preview CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", parents=[common], help="Show sync anchors, pending commits, and active preview state")

    p_init = sub.add_parser("init-mirror", parents=[common], help="Bootstrap a brand-new sanitized mirror branch from HEAD")
    p_init.add_argument("--execute", action="store_true", help="Push initial sanitized snapshot to mirror")
    p_init.add_argument("--message", default="", help="Sanitized initial commit message")
    p_init.add_argument("--force-dirty", action="store_true", help="Allow running with uncommitted local files")

    p_rev = sub.add_parser(
        "review", parents=[common], help="Show the full diff of a remote feature branch, the pending pull, or the active preview"
    )
    rev_target = p_rev.add_mutually_exclusive_group()
    rev_target.add_argument("--branch", default="", help="Remote feature branch to review before applying (default: active preview)")
    rev_target.add_argument("--pull", action="store_true", help="Review what `pull` would bring in; prints PULL_TIP_SHA for `pull --apply --expect-sha`")
    p_rev.add_argument("--stat", action="store_true", help="Show only the per-file summary")

    p_prev = sub.add_parser("preview", parents=[common], help="Transactionally preview an unmerged remote feature branch")
    p_prev.add_argument("--branch", required=True, help="Remote feature branch name to preview")
    p_prev.add_argument("--apply", action="store_true", help="Apply preview transaction (default is dry-run)")
    p_prev.add_argument("--isolated-worktree", action="store_true", help="Stage preview in an isolated Git worktree instead of main workspace")
    p_prev.add_argument("--expect-sha", default="", help="Full 40-char VERIFIED_SHA from `review`; required with --apply")
    p_prev.add_argument("--expect-base", default="", help="Full 40-char BASE_SHA from `review`; refuse if the diff base moved")
    p_prev.add_argument("--no-expect-sha", action="store_true", help="Deliberately apply without binding to a reviewed SHA")

    p_disc = sub.add_parser("discard", parents=[common], help="Cleanly roll back the active preview transaction")
    p_disc.add_argument(
        "--force", action="store_true",
        help="Discard even if HEAD moved or previewed files were edited afterwards (edited files are backed up first)",
    )  # fmt: skip
    p_disc.add_argument("--backup", action="store_true", help=f"Back up every previewed file to <git-dir>/{BACKUP_DIR_NAME}/ first")

    p_pull = sub.add_parser("pull", parents=[common], help="Pull incremental delta from mirror base branch (or preview --branch)")
    pull_mode = p_pull.add_mutually_exclusive_group()
    pull_mode.add_argument("--apply", action="store_true", help="Apply incremental patch onto local branch")
    pull_mode.add_argument("--abort", action="store_true", help="Undo an uncommitted or conflicted pull and clear its pending state")
    p_pull.add_argument("--branch", default="", help="Read-only shortcut to the `preview --branch <feat>` dry-run")
    p_pull.add_argument("--expect-sha", default="", help="Full 40-char PULL_TIP_SHA from `review --pull`; refuse if the tip moved")
    p_pull.add_argument("--force-dirty", action="store_true", help="Allow pulling while unrelated files are dirty")
    p_pull.add_argument(
        "--force", action="store_true", help="With --abort: undo even files edited after the pull (they are backed up first)"
    )
    p_pull.add_argument("--backup", action="store_true", help=f"With --abort: back up every pulled file to <git-dir>/{BACKUP_DIR_NAME}/ first")

    p_push = sub.add_parser("push", parents=[common], help="Push sanitized delta from local branch to mirror")
    p_push.add_argument("--execute", action="store_true", help="Execute sanitized push (default is dry-run)")
    p_push.add_argument("--message", default="", help="Custom sanitized mirror commit message")
    p_push.add_argument("--force-dirty", action="store_true", help="Allow pushing HEAD while working tree has uncommitted edits")
    p_push.add_argument("--prune-mirror-only", action="store_true", help="Delete mirror files that never existed on the local branch")

    p_ms = sub.add_parser("mark-synced", parents=[common], help="Lock sync anchors safely after committing local changes")
    p_ms.add_argument("--force-reanchor", action="store_true", help="Explicitly re-anchor to latest remote tip without pending pull")
    p_ms.add_argument("--confirm-landed", action="store_true", help="Accept a pull whose paths you deliberately resolved to the local version")
    p_ms.add_argument("--force-dirty", action="store_true", help="Allow locking anchor with uncommitted working tree changes")

    return parser


def main(argv: list[str] | None = None) -> int:
    configure_stdio_utf8()
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "status": cmd_status,
        "init-mirror": cmd_init_mirror,
        "review": cmd_review,
        "preview": cmd_preview,
        "discard": cmd_discard,
        "pull": cmd_pull,
        "push": cmd_push,
        "mark-synced": cmd_mark_synced,
    }
    # `discard` and `pull --abort` must keep working even if the remote was renamed or removed meanwhile.
    offline = args.command == "discard" or (args.command == "pull" and args.abort)
    try:
        ctx = SyncContext(args, require_remote=not offline)
        return handlers[args.command](ctx, args)
    except (Gemini2OrcaError, OSError, UnicodeError) as exc:
        print(f"[ERROR] {redact_for_display(str(exc))}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("[ERROR] Interrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
