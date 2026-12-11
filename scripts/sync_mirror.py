#!/usr/bin/env python3
"""Gemini2Orca: Cross-platform sanitized mirror sync & transactional preview CLI.

Pure Python 3 standard library only (Windows / macOS / Linux).
Supports:
- Transactional feature-branch `preview` / `discard` for BOTH single-remote GitHub
  and dual-remote sanitized mirror repositories (preserving .env & live services,
  with optional `--isolated-worktree`).
- Dual-remote sanitized `init-mirror`, incremental `pull`, detached-worktree `push`
  (with case-insensitive path blocking + incremental diff secret scanning), and
  concurrency-safe `mark-synced`.
"""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Ensure sibling modules resolve cleanly even under `python -I` (isolated mode).
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from common import (  # noqa: E402
    ConfigError,
    Gemini2OrcaError,
    GitError,
    LoadedConfig,
    RepoContext,
    RepoLock,
    SecurityError,
    atomic_write_json,
    configure_stdio_utf8,
    discover_mirror_remote,
    ensure_trusted_python,
    get_current_branch,
    get_head_sha,
    load_config,
    resolve_repo_context,
    run_git,
    strip_url_credentials,
    validate_branch_name,
)
from sanitize import (  # noqa: E402
    Finding,
    assert_sanitized_text,
    compile_path_patterns,
    is_blocked_path,
    is_high_risk_preview_path,
    load_allowlist,
    run_optional_gitleaks,
    scan_blob_content,
    scan_unified_diff_added_lines,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _pick_first(*values: Any) -> str:
    for v in values:
        if v is not None and str(v).strip():
            return str(v).strip()
    return ""


def _validate_rel_repo_path(rel_path: str) -> str:
    norm = rel_path.replace("\\", "/")
    if not norm or norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        raise SecurityError(f"Unsafe absolute path in Git tree/delta: '{rel_path}'")
    parts = norm.split("/")
    if any(p in ("..", "") for p in parts):
        raise SecurityError(f"Unsafe relative path traversal in Git tree/delta: '{rel_path}'")
    return norm


def _resolve_inside(root: Path, rel_path: str) -> Path:
    norm = _validate_rel_repo_path(rel_path)
    root_res = root.resolve()
    target = (root_res / norm).resolve()
    try:
        target.relative_to(root_res)
    except ValueError as exc:
        raise SecurityError(f"Path '{rel_path}' escapes repository root '{root_res}'.") from exc
    return target


def _get_porcelain_items(repo_root: Path) -> list[str]:
    proc = run_git(repo_root, ["status", "--porcelain", "-z"], binary=True, check=True)
    raw = proc.stdout
    if not raw:
        return []
    tokens = [t for t in raw.split(b"\x00") if t]
    items: list[str] = []
    i = 0
    while i < len(tokens):
        entry = tokens[i].decode("utf-8", errors="replace")
        items.append(entry)
        # Rename/copy entries consume an extra NUL-terminated path
        if len(entry) >= 2 and (entry[0] in ("R", "C") or entry[1] in ("R", "C")):
            i += 2
        else:
            i += 1
    return items


def _get_untracked_files(repo_root: Path) -> list[str]:
    proc = run_git(repo_root, ["ls-files", "--others", "--exclude-standard", "-z"], binary=True, check=True)
    if not proc.stdout:
        return []
    return sorted(
        t.decode("utf-8", errors="replace").replace("\\", "/")
        for t in proc.stdout.split(b"\x00")
        if t
    )


def _get_delta_entries(repo_root: Path, from_ref: str, to_ref: str) -> list[tuple[str, str]]:
    """Return [(status, rel_path), ...] using NUL-delimited Git output."""
    proc = run_git(
        repo_root,
        ["diff", "--name-status", "--no-renames", "-z", from_ref, to_ref],
        binary=True,
        check=True,
    )
    if not proc.stdout:
        return []
    tokens = [t for t in proc.stdout.split(b"\x00") if t]
    out: list[tuple[str, str]] = []
    for i in range(0, len(tokens) - 1, 2):
        status = tokens[i].decode("utf-8", errors="replace").strip()
        rel_path = tokens[i + 1].decode("utf-8", errors="replace").replace("\\", "/")
        out.append((status, _validate_rel_repo_path(rel_path)))
    return out


def _list_tree_entries(repo_root: Path, ref: str) -> list[tuple[str, str]]:
    """Return [(mode, rel_path), ...] from `git ls-tree -r -z <ref>`."""
    proc = run_git(repo_root, ["ls-tree", "-r", "-z", ref], binary=True, check=True)
    if not proc.stdout:
        return []
    out: list[tuple[str, str]] = []
    for rec in proc.stdout.split(b"\x00"):
        if not rec:
            continue
        meta, _, path_bytes = rec.partition(b"\t")
        if not path_bytes:
            continue
        parts = meta.decode("utf-8", errors="replace").split()
        mode = parts[0] if parts else "100644"
        rel_path = path_bytes.decode("utf-8", errors="replace").replace("\\", "/")
        out.append((mode, _validate_rel_repo_path(rel_path)))
    return out


def _get_tree_entry_mode(repo_root: Path, ref: str, rel_path: str) -> str:
    proc = run_git(repo_root, ["ls-tree", "-z", ref, "--", rel_path], binary=True, check=True)
    for rec in proc.stdout.split(b"\x00"):
        if not rec:
            continue
        meta, _, _ = rec.partition(b"\t")
        parts = meta.decode("utf-8", errors="replace").split()
        if parts:
            return parts[0]
    return "100644"


def _list_staged_paths(worktree_dir: Path) -> list[str]:
    proc = run_git(worktree_dir, ["ls-files", "-z"], binary=True, check=True)
    if not proc.stdout:
        return []
    return [
        t.decode("utf-8", errors="replace").replace("\\", "/")
        for t in proc.stdout.split(b"\x00")
        if t
    ]


def _is_tracked_in_head(repo_root: Path, rel_path: str) -> bool:
    res = run_git(repo_root, ["ls-files", "--error-unmatch", "--", rel_path], check=False)
    return res.returncode == 0


def _check_untracked_collisions(repo_root: Path, entries: list[tuple[str, str]]) -> None:
    """Abort before applying patch if any incoming file collides with a local untracked/ignored file."""
    collisions: list[str] = []
    for status, rel_path in entries:
        if status == "D":
            continue
        target = _resolve_inside(repo_root, rel_path)
        if target.exists() and not _is_tracked_in_head(repo_root, rel_path):
            collisions.append(rel_path)
    if collisions:
        listed = ", ".join(collisions[:10])
        more = f" (+{len(collisions) - 10} more)" if len(collisions) > 10 else ""
        raise SecurityError(
            f"COLLISION ABORT: Incoming patch would overwrite existing local untracked/ignored file(s): "
            f"{listed}{more}. Back up or move those files before applying."
        )


def _format_findings_error(findings: list[Finding], context_label: str) -> SecurityError:
    summary = "; ".join(
        f"[{f.rule_id}] {f.location}:{f.line_no} ({f.description}, preview={f.masked_preview}, fp={f.line_fingerprint})"
        for f in findings[:10]
    )
    more = f" (+{len(findings) - 10} more)" if len(findings) > 10 else ""
    return SecurityError(
        f"SANITIZATION ABORT ({context_label}): potential sensitive content detected: {summary}{more}. "
        "Redact before pushing to mirror (or add a justified scoped entry to .git/gemini2orca-allowlist.json)."
    )


def _validate_symlink_target(
    rel_path: str,
    target_raw: str,
    blocked_patterns: list[re.Pattern[str]],
) -> None:
    target = target_raw.strip()
    if not target:
        raise SecurityError(f"SYMLINK ABORT: Empty symlink target for '{rel_path}'.")
    if target.startswith("/") or target.startswith("\\") or re.match(r"^[A-Za-z]:", target):
        raise SecurityError(f"SYMLINK ABORT: Absolute symlink target forbidden for '{rel_path}'.")
    parent = posixpath.dirname(rel_path)
    joined = posixpath.normpath(posixpath.join(parent, target.replace("\\", "/")))
    if joined == ".." or joined.startswith("../") or joined.startswith("/"):
        raise SecurityError(f"SYMLINK ABORT: Symlink '{rel_path}' escapes repository root.")
    if is_blocked_path(joined, blocked_patterns):
        raise SecurityError(f"SYMLINK ABORT: Symlink '{rel_path}' points to blocked path '{joined}'.")


def _stage_entry_from_head(
    source_repo: Path,
    dest_wt: Path,
    rel_path: str,
    mode: str,
    blocked_patterns: list[re.Pattern[str]],
) -> None:
    """Copy a single file/symlink from source_repo HEAD into dest_wt preserving mode."""
    if mode == "160000":
        print(f"  [WARN] Skipping submodule gitlink '{rel_path}' (not materialized in mirror).")
        return
    blob_proc = run_git(source_repo, ["show", f"HEAD:{rel_path}"], binary=True, check=True)
    blob = blob_proc.stdout
    if mode == "120000":
        link_target = blob.decode("utf-8", errors="strict")
        _validate_symlink_target(rel_path, link_target, blocked_patterns)
        ho = run_git(dest_wt, ["hash-object", "-w", "--stdin"], binary=True, input_data=blob, check=True)
        oid = ho.stdout.decode("ascii").strip()
        run_git(dest_wt, ["update-index", "--add", "--cacheinfo", f"120000,{oid},{rel_path}"], check=True)
        return

    dest_file = _resolve_inside(dest_wt, rel_path)
    dest_file.parent.mkdir(parents=True, exist_ok=True)
    dest_file.write_bytes(blob)
    # Use -f so tracked-but-gitignored files in the source repo are staged cleanly
    run_git(dest_wt, ["add", "-f", "--", rel_path], check=True)
    if mode == "100755":
        run_git(dest_wt, ["update-index", "--chmod=+x", "--", rel_path], check=True)


def _prune_empty_parents(path: Path, stop_at: Path) -> None:
    stop_res = stop_at.resolve()
    cur = path.parent.resolve()
    while cur != stop_res:
        try:
            cur.relative_to(stop_res)
        except ValueError:
            break
        try:
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


def _rollback_main_workspace(
    repo_root: Path,
    original_head: str,
    pre_untracked: set[str],
    added_paths: list[str] | None = None,
) -> None:
    """Restore main workspace to exact pre-preview state without ever touching .env / ignored files."""
    run_git(repo_root, ["reset", "--mixed", original_head], check=True)
    run_git(repo_root, ["checkout", "--", "."], check=True)
    cur_untracked = set(_get_untracked_files(repo_root))
    to_remove = set(cur_untracked - pre_untracked)
    for rel in (added_paths or []):
        norm = _validate_rel_repo_path(rel)
        if not _is_tracked_in_head(repo_root, norm):
            to_remove.add(norm)
    for rel in sorted(to_remove, reverse=True):
        target = _resolve_inside(repo_root, rel)
        if target.is_file() or target.is_symlink():
            target.unlink(missing_ok=True)
            _prune_empty_parents(target, repo_root)


class SyncContext:
    def __init__(self, args: argparse.Namespace) -> None:
        self.repo: RepoContext = resolve_repo_context(getattr(args, "repo_path", "") or "")
        ensure_trusted_python(self.repo.repo_root)
        self.cfg: LoadedConfig = load_config(self.repo.git_common_dir)
        self.allowlist = load_allowlist(self.repo.git_common_dir)

        self.state_file = self.repo.git_common_dir / "github-sync-state.json"
        self.preview_file = self.repo.git_dir / "gemini2orca-preview.json"

        self.push_blocked = compile_path_patterns(
            for_pull=False, extra_patterns=self.cfg.extra_blocked_paths
        )
        self.pull_skipped = compile_path_patterns(
            for_pull=True, extra_patterns=self.cfg.extra_blocked_paths
        )
        self.allow_redact_paths = [re.compile(p, re.IGNORECASE) for p in self.cfg.allow_redact_paths]

        existing_state = self._read_raw_state()
        preferred_remote = _pick_first(
            getattr(args, "mirror_remote", ""),
            getattr(args, "github_remote", ""),
            self.cfg.merged.get("mirror_remote"),
            self.cfg.merged.get("github_remote"),
            existing_state.get("github_remote"),
        )
        self.mirror = discover_mirror_remote(self.repo.repo_root, preferred_remote)
        if not self.mirror.get("remote"):
            avail = self.mirror.get("available", "")
            raise ConfigError(
                f"Cannot unambiguously determine mirror remote (mode={self.mirror.get('mode')}, available={avail}). "
                f"Pass --mirror-remote or set 'mirror_remote' in {self.cfg.project_path}."
            )

        self.current_branch = get_current_branch(self.repo.repo_root)
        detected_br = "" if self.current_branch == "HEAD" else self.current_branch

        self.local_branch = validate_branch_name(
            _pick_first(
                getattr(args, "local_branch", ""),
                getattr(args, "gitlab_branch", ""),
                self.cfg.merged.get("local_branch"),
                self.cfg.merged.get("base_branch"),
                existing_state.get("gitlab_branch"),
                detected_br,
                "main",
            ),
            "local_branch",
        )
        self.mirror_base_branch = validate_branch_name(
            _pick_first(
                getattr(args, "mirror_base_branch", ""),
                getattr(args, "github_branch", ""),
                self.cfg.merged.get("mirror_base_branch"),
                self.cfg.merged.get("github_branch"),
                self.cfg.merged.get("base_branch"),
                existing_state.get("github_branch"),
                self.local_branch,
            ),
            "mirror_base_branch",
        )
        self.state: dict[str, Any] = {
            "github_remote": self.mirror["remote"],
            "github_branch": self.mirror_base_branch,
            "mirror_branch": _pick_first(
                existing_state.get("mirror_branch"),
                self.cfg.merged.get("mirror_branch"),
                f"gh-{self.mirror_base_branch}",
            ),
            "gitlab_branch": self.local_branch,
            "last_github_commit": str(existing_state.get("last_github_commit") or "").strip(),
            "last_gitlab_commit": str(existing_state.get("last_gitlab_commit") or "").strip(),
            "pending_github_commit": str(existing_state.get("pending_github_commit") or "").strip(),
            "updated_at": str(existing_state.get("updated_at") or "").strip(),
        }

    def _read_raw_state(self) -> dict[str, Any]:
        if not self.state_file.is_file():
            return {}
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ConfigError(f"FAIL-CLOSED: Cannot parse sync state '{self.state_file}': {exc}") from exc
        if not isinstance(data, dict):
            raise ConfigError(f"FAIL-CLOSED: Sync state '{self.state_file}' must be a JSON object.")
        return data

    def save_state(self) -> None:
        self.state["updated_at"] = _utc_now_iso()
        atomic_write_json(self.state_file, self.state)

    def read_preview(self) -> dict[str, Any] | None:
        if not self.preview_file.is_file():
            return None
        try:
            data = json.loads(self.preview_file.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ConfigError(f"Cannot parse preview transaction '{self.preview_file}': {exc}") from exc
        if not isinstance(data, dict):
            raise ConfigError(f"Preview transaction '{self.preview_file}' must be a JSON object.")
        return data

    def assert_dual_remote(self) -> None:
        if self.mirror.get("mode") != "dual_remote":
            raise ConfigError(
                f"This command requires dual-remote sanitized mirror mode (current mode: {self.mirror.get('mode')}, "
                f"remote: {self.mirror.get('remote')}). For single-remote GitHub repos, use "
                "`sync_mirror.py preview` / `discard` for feature-branch verification and standard `git pull` / `git push`."
            )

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
                f"(sha={str(tx.get('feature_sha', ''))[:12]}). Run `sync_mirror.py discard` first."
            )

    def detect_remote_default_branch(self) -> str:
        rem = self.state["github_remote"]
        sym = run_git(self.repo.repo_root, ["symbolic-ref", "--short", f"refs/remotes/{rem}/HEAD"], check=False)
        if sym.returncode == 0 and sym.stdout.strip().startswith(f"{rem}/"):
            return sym.stdout.strip()[len(rem) + 1 :]
        ls = run_git(self.repo.repo_root, ["ls-remote", "--symref", rem, "HEAD"], check=False)
        if ls.returncode == 0:
            for line in ls.stdout.splitlines():
                m = re.match(r"^ref:\s+refs/heads/(\S+)\s+HEAD$", line.strip())
                if m:
                    return m.group(1)
        return ""

    def fetch_mirror_base_tip(self, *, allow_missing: bool = False, fallback_remote_head: bool = False) -> str:
        rem = self.state["github_remote"]
        br = self.state["github_branch"]
        print(f"[sync] Fetching {rem}/{br} ...")
        res = run_git(self.repo.repo_root, ["fetch", rem, br], check=False)
        if res.returncode != 0 and fallback_remote_head:
            default_br = self.detect_remote_default_branch()
            if default_br and default_br != br:
                print(f"[sync] Branch '{rem}/{br}' not found; falling back to remote default '{rem}/{default_br}' ...")
                res = run_git(self.repo.repo_root, ["fetch", rem, default_br], check=False)
                if res.returncode == 0:
                    self.mirror_base_branch = default_br
                    self.state["github_branch"] = default_br
        if res.returncode != 0:
            if allow_missing:
                return ""
            raise GitError(
                f"Failed to fetch {rem}/{br}: {(res.stderr or res.stdout).strip()}. "
                "If this is a brand-new mirror branch, run `sync_mirror.py init-mirror --execute` first."
            )
        tip = run_git(self.repo.repo_root, ["rev-parse", "FETCH_HEAD"], check=True).stdout.strip()
        return tip

    def ls_remote_branch_sha(self, branch: str) -> str:
        rem = self.state["github_remote"]
        res = run_git(self.repo.repo_root, ["ls-remote", rem, f"refs/heads/{branch}"], check=True)
        for line in res.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1] == f"refs/heads/{branch}":
                return parts[0].strip()
        return ""

    def print_watch_alerts(self, entries: list[tuple[str, str]]) -> list[str]:
        high_risk = [p for _, p in entries if is_high_risk_preview_path(p)]
        if high_risk:
            print(f"[REVIEW REQUIRED] High-risk paths changed ({len(high_risk)}) — review diff carefully before running local tests:")
            for p in high_risk[:20]:
                print(f"  [HIGH-RISK] {p}")
            if len(high_risk) > 20:
                print(f"  ... (+{len(high_risk) - 20} more)")
        watch_cfg = self.cfg.merged.get("watch_paths")
        if isinstance(watch_cfg, dict):
            for label, pat in watch_cfg.items():
                try:
                    rx = re.compile(str(pat), re.IGNORECASE)
                except re.error:
                    continue
                hits = [f"{s} {p}" for s, p in entries if rx.search(p)]
                if hits:
                    print(f"[WATCH: {label}] ({len(hits)} file(s)):")
                    for h in hits[:10]:
                        print(f"  {h}")
        return high_risk


# ---------------------------------------------------------------------------
# Subcommand implementations
# ---------------------------------------------------------------------------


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
            f"Active Preview      : branch={tx.get('branch')} mode={tx.get('mode')} "
            f"feature_sha={str(tx.get('feature_sha', ''))[:12]} base_sha={str(tx.get('base_sha', ''))[:12]}"
        )
    else:
        print("Active Preview      : <none>")

    if ctx.mirror["mode"] != "dual_remote":
        print("\n[INFO] Single-remote GitHub mode: use `preview --branch <feat> --apply` / `discard` for feature-branch checks, and standard `git pull` / `git push` for normal sync.")
        return 0

    if ctx.current_branch != ctx.local_branch:
        print(
            f"[NOTE] Recorded local sync branch is '{ctx.local_branch}', while HEAD is on '{ctx.current_branch}'."
        )

    remote_tip = ctx.fetch_mirror_base_tip(allow_missing=True)
    last_gh = ctx.state["last_github_commit"]
    last_gl = ctx.state["last_gitlab_commit"]
    pending_gh = ctx.state["pending_github_commit"]

    print(f"Mirror Base Branch  : {ctx.state['github_remote']}/{ctx.state['github_branch']} -> {remote_tip[:12] if remote_tip else '<missing on remote>'}")
    print(f"Last Synced Mirror  : {last_gh[:12] if last_gh else '<not initialized>'}")
    print(f"Last Synced Local   : {last_gl[:12] if last_gl else '<not initialized>'}")
    if pending_gh:
        print(f"Pending Pull Commit : {pending_gh[:12]} (commit your local branch and run `mark-synced`)")

    if not remote_tip:
        print("\n[INIT REQUIRED] Mirror base branch does not exist on remote yet. Run `sync_mirror.py init-mirror --execute`.")
        return 0

    if not last_gh or not last_gl:
        print("\n[INIT REQUIRED] Sync anchors are not initialized yet. Run `sync_mirror.py mark-synced` if already aligned, or `init-mirror --execute` for a new mirror.")
        return 0

    if last_gh != remote_tip:
        logs = run_git(ctx.repo.repo_root, ["log", "--oneline", f"{last_gh}..{remote_tip}"], check=False).stdout.splitlines()
        print(f"\n[PULL AVAILABLE] {len(logs)} new commit(s) on {ctx.state['github_remote']}/{ctx.state['github_branch']}:")
        for line in logs[:20]:
            print(f"  {line}")
        entries = _get_delta_entries(ctx.repo.repo_root, last_gh, remote_tip)
        print(f"  Files changed: {len(entries)}")
        ctx.print_watch_alerts(entries)
    else:
        print(f"\n[PULL] Local branch '{ctx.local_branch}' is up-to-date with {ctx.state['github_remote']}/{ctx.state['github_branch']}.")

    if last_gl != head:
        logs = run_git(ctx.repo.repo_root, ["log", "--oneline", f"{last_gl}..{head}"], check=False).stdout.splitlines()
        print(f"\n[PUSH AVAILABLE] {len(logs)} new local commit(s) pending sanitized push:")
        for line in logs[:20]:
            print(f"  {line}")
    else:
        print(f"\n[PUSH] Mirror remote is up-to-date with local '{ctx.local_branch}'.")
    return 0


def cmd_init_mirror(ctx: SyncContext, args: argparse.Namespace) -> int:
    ctx.assert_dual_remote()
    ctx.assert_on_local_branch()
    ctx.assert_no_active_preview()

    dirty = _get_porcelain_items(ctx.repo.repo_root)
    if dirty and not args.force_dirty:
        raise ConfigError(
            f"Working tree on '{ctx.local_branch}' has {len(dirty)} uncommitted item(s). Commit/stash first or pass --force-dirty."
        )

    existing_remote_sha = ctx.ls_remote_branch_sha(ctx.mirror_base_branch)
    if existing_remote_sha:
        raise ConfigError(
            f"Mirror branch '{ctx.state['github_remote']}/{ctx.mirror_base_branch}' already exists at {existing_remote_sha[:12]}. "
            "`init-mirror` only bootstraps a brand-new mirror branch; use `mark-synced` or `push` instead."
        )

    head_sha = get_head_sha(ctx.repo.repo_root)
    commit_msg = (args.message or "").strip() or f"chore: initial sanitized snapshot ({head_sha[:7]})"
    assert_sanitized_text(commit_msg, "CommitMessage", extra_patterns=ctx.cfg.extra_redact_patterns, allowlist=ctx.allowlist)

    tree_entries = _list_tree_entries(ctx.repo.repo_root, "HEAD")
    included: list[tuple[str, str]] = []
    blocked: list[str] = []
    for mode, rel_path in tree_entries:
        if is_blocked_path(rel_path, ctx.push_blocked):
            blocked.append(rel_path)
        else:
            included.append((mode, rel_path))

    # Full content scan of every included blob (runs even during dry-run!)
    findings: list[Finding] = []
    for mode, rel_path in included:
        if mode == "160000":
            continue
        blob = run_git(ctx.repo.repo_root, ["show", f"HEAD:{rel_path}"], binary=True, check=True).stdout
        if mode == "120000":
            _validate_symlink_target(rel_path, blob.decode("utf-8", errors="strict"), ctx.push_blocked)
            continue
        findings.extend(
            scan_blob_content(
                rel_path,
                blob,
                extra_patterns=ctx.cfg.extra_redact_patterns,
                allow_redact_patterns=ctx.allow_redact_paths,
                allowlist=ctx.allowlist,
            )
        )
    if findings:
        raise _format_findings_error(findings, "init-mirror")

    print(f"=== Init-Mirror Preview -> {ctx.state['github_remote']}/{ctx.mirror_base_branch} ===")
    print(f"Source HEAD        : {head_sha[:12]} ({ctx.local_branch})")
    print(f"Files to include   : {len(included)} | Blocked paths: {len(blocked)}")
    print(f"Commit message     : {commit_msg}")
    for bp in blocked[:20]:
        print(f"  [BLOCK] {bp}")
    if len(blocked) > 20:
        print(f"  ... (+{len(blocked) - 20} more blocked paths)")
    print("[OK] Full path & content sanitization scan passed.")

    if not args.execute:
        print("\nDry-run complete. Re-run with `--execute` to push the initial sanitized snapshot.")
        return 0

    with RepoLock(ctx.repo.git_common_dir):
        tmp_parent = Path(tempfile.mkdtemp(prefix="g2o_init_", dir=str(ctx.repo.git_common_dir)))
        wt_dir = tmp_parent / "wt"
        orphan_branch = f"g2o-init-{os.getpid()}"
        try:
            run_git(ctx.repo.repo_root, ["worktree", "add", "--detach", str(wt_dir), "HEAD"], check=True)
            run_git(wt_dir, ["checkout", "--orphan", orphan_branch], check=True)
            run_git(wt_dir, ["rm", "-rf", "--quiet", "--ignore-unmatch", "."], check=True)
            # Clean any leftover empty dirs/files inside detached worktree (except .git)
            for child in list(wt_dir.iterdir()):
                if child.name == ".git":
                    continue
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child)
                else:
                    child.unlink(missing_ok=True)

            for mode, rel_path in included:
                _stage_entry_from_head(ctx.repo.repo_root, wt_dir, rel_path, mode, ctx.push_blocked)

            # Final full-tree path safety audit
            staged_paths = _list_staged_paths(wt_dir)
            leaked_paths = [p for p in staged_paths if is_blocked_path(p, ctx.push_blocked)]
            if leaked_paths:
                raise SecurityError(f"SAFETY ABORT: blocked path(s) present in staged init-mirror tree: {', '.join(leaked_paths[:10])}")

            if ctx.cfg.merged.get("enable_gitleaks"):
                run_optional_gitleaks(wt_dir)

            commit_args: list[str] = []
            if ctx.cfg.merged.get("mirror_git_name"):
                commit_args.extend(["-c", f"user.name={ctx.cfg.merged['mirror_git_name']}"])
            if ctx.cfg.merged.get("mirror_git_email"):
                commit_args.extend(["-c", f"user.email={ctx.cfg.merged['mirror_git_email']}"])
            commit_args.extend(["commit", "-m", commit_msg])
            run_git(wt_dir, commit_args, check=True)
            new_mirror_tip = get_head_sha(wt_dir)

            print(f"[sync] Pushing initial sanitized snapshot {new_mirror_tip[:12]} -> {ctx.state['github_remote']}/{ctx.mirror_base_branch} ...")
            run_git(wt_dir, ["push", ctx.state["github_remote"], f"HEAD:refs/heads/{ctx.mirror_base_branch}"], check=True)

            verified_remote = ctx.ls_remote_branch_sha(ctx.mirror_base_branch)
            if verified_remote != new_mirror_tip:
                raise GitError(
                    f"Post-push verification mismatch: expected {new_mirror_tip}, remote has {verified_remote}."
                )

            ctx.state["last_github_commit"] = new_mirror_tip
            ctx.state["last_gitlab_commit"] = head_sha
            ctx.state["pending_github_commit"] = ""
            ctx.save_state()
            print(f"[OK] Initialized mirror {ctx.state['github_remote']}/{ctx.mirror_base_branch} at {new_mirror_tip[:12]}.")
        finally:
            run_git(ctx.repo.repo_root, ["worktree", "remove", "--force", str(wt_dir)], check=False)
            run_git(ctx.repo.repo_root, ["branch", "-D", orphan_branch], check=False)
            shutil.rmtree(tmp_parent, ignore_errors=True)
            run_git(ctx.repo.repo_root, ["worktree", "prune"], check=False)
    return 0


def cmd_preview(ctx: SyncContext, args: argparse.Namespace) -> int:
    feat_branch = validate_branch_name(args.branch, "branch")
    rem = ctx.state["github_remote"]

    explicit_mirror_br = bool(getattr(args, "mirror_base_branch", "") or getattr(args, "github_branch", ""))
    base_tip = ctx.fetch_mirror_base_tip(allow_missing=False, fallback_remote_head=not explicit_mirror_br)
    print(f"[sync] Fetching {rem}/{feat_branch} for transactional preview ...")
    run_git(ctx.repo.repo_root, ["fetch", rem, feat_branch], check=True)
    feature_tip = run_git(ctx.repo.repo_root, ["rev-parse", "FETCH_HEAD"], check=True).stdout.strip()

    mb_res = run_git(ctx.repo.repo_root, ["merge-base", base_tip, feature_tip], check=False)
    base_ref = mb_res.stdout.strip() if mb_res.returncode == 0 else ""
    if not base_ref and ctx.mirror["mode"] == "dual_remote" and ctx.state["last_github_commit"]:
        base_ref = ctx.state["last_github_commit"]
    if not base_ref:
        raise GitError(f"Cannot determine merge-base between '{rem}/{ctx.mirror_base_branch}' and '{feat_branch}'.")

    logs = (
        run_git(ctx.repo.repo_root, ["log", "--oneline", f"{base_ref}..{feature_tip}"], check=True).stdout.splitlines()
        if base_ref != feature_tip
        else []
    )
    all_entries = _get_delta_entries(ctx.repo.repo_root, base_ref, feature_tip) if base_ref != feature_tip else []
    included = [(s, p) for s, p in all_entries if not is_blocked_path(p, ctx.pull_skipped)]
    skipped = [(s, p) for s, p in all_entries if is_blocked_path(p, ctx.pull_skipped)]

    print(f"\n=== Feature Branch Preview ({feat_branch}): {base_ref[:12]}..{feature_tip[:12]} ===")
    print(f"VERIFIED_SHA        : {feature_tip}")
    print(f"BASE_SHA            : {base_ref}")
    print(f"Commits ({len(logs)}) :")
    for line in logs[:25]:
        print(f"  {line}")
    print(f"Files to apply      : {len(included)} | Skipped protected paths: {len(skipped)}")
    for s, p in included[:40]:
        print(f"  [{s}] {p}")
    if len(included) > 40:
        print(f"  ... (+{len(included) - 40} more)")
    for _, p in skipped:
        print(f"  [SKIP] {p}")
    high_risk = ctx.print_watch_alerts(included)

    if not args.apply:
        print("\nDry-run complete. Re-run with `--apply` to stage this preview transaction locally (anchors untouched).")
        return 0

    with RepoLock(ctx.repo.git_common_dir):
        ctx.assert_no_active_preview()

        if args.isolated_worktree:
            safe_slug = re.sub(r"[^A-Za-z0-9._-]+", "-", feat_branch).strip("-")[:48] or "preview"
            wt_root = ctx.repo.git_common_dir / "preview-worktrees"
            wt_root.mkdir(parents=True, exist_ok=True)
            wt_path = Path(tempfile.mkdtemp(prefix=f"{safe_slug}-", dir=str(wt_root))) / "wt"
            run_git(ctx.repo.repo_root, ["worktree", "add", "--detach", str(wt_path), "HEAD"], check=True)
            try:
                _apply_filtered_patch(ctx.repo.repo_root, wt_path, base_ref, feature_tip, included)
            except Exception:
                run_git(ctx.repo.repo_root, ["worktree", "remove", "--force", str(wt_path)], check=False)
                shutil.rmtree(wt_path.parent, ignore_errors=True)
                run_git(ctx.repo.repo_root, ["worktree", "prune"], check=False)
                raise

            tx = {
                "version": 1,
                "mode": "isolated_worktree",
                "branch": feat_branch,
                "mirror_remote": rem,
                "feature_sha": feature_tip,
                "base_sha": base_ref,
                "worktree_path": str(wt_path),
                "changed_paths": [p for _, p in included],
                "high_risk_paths": high_risk,
                "created_at": _utc_now_iso(),
            }
            atomic_write_json(ctx.preview_file, tx)
            print(f"\n[OK] Isolated preview worktree created at: {wt_path}")
            print(f"     VERIFIED_SHA={feature_tip}")
            print("     After verification, run `sync_mirror.py discard` to remove the preview worktree.")
            return 0

        # Scheme A: Main workspace transactional preview (preserves .env, node_modules, live services)
        dirty = _get_porcelain_items(ctx.repo.repo_root)
        if dirty:
            raise ConfigError(
                f"Main workspace has {len(dirty)} uncommitted item(s). Commit or stash them before running "
                "`preview --apply` (so `discard` can safely roll back without losing your work), "
                "or pass `--isolated-worktree`."
            )
        _check_untracked_collisions(ctx.repo.repo_root, included)

        original_head = get_head_sha(ctx.repo.repo_root)
        original_branch = get_current_branch(ctx.repo.repo_root)
        pre_untracked = _get_untracked_files(ctx.repo.repo_root)

        added_paths = [p for s, p in included if s == "A"]
        try:
            _apply_filtered_patch(ctx.repo.repo_root, ctx.repo.repo_root, base_ref, feature_tip, included)
        except Exception:
            print("[ROLLBACK] Patch application failed; restoring main workspace cleanly ...", file=sys.stderr)
            _rollback_main_workspace(ctx.repo.repo_root, original_head, set(pre_untracked), added_paths)
            raise

        tx = {
            "version": 1,
            "mode": "main_workspace",
            "branch": feat_branch,
            "mirror_remote": rem,
            "feature_sha": feature_tip,
            "base_sha": base_ref,
            "original_head": original_head,
            "original_branch": original_branch,
            "pre_untracked": pre_untracked,
            "added_paths": added_paths,
            "changed_paths": [p for _, p in included],
            "high_risk_paths": high_risk,
            "created_at": _utc_now_iso(),
        }
        atomic_write_json(ctx.preview_file, tx)

        print(f"\n[OK] Transactional preview applied onto main workspace (sync anchors untouched; .env untouched).")
        print(f"     VERIFIED_SHA={feature_tip}")
        print(f"     BASE_SHA={base_ref}")
        print("Next steps:")
        print("  1. Review the diff (`git diff --stat`) especially any [HIGH-RISK] paths above.")
        print("  2. Run local offline tests and live environment verification.")
        print("  3. Pass -> `orca_handoff.py approve --session <id> --from-preview --message-file <evidence.md>`")
        print("     Fail -> `sync_mirror.py discard` then `orca_handoff.py reply --session <id> --message-file <report.md>`")
        print("  4. Always run `sync_mirror.py discard` before final `pull --apply` / `git pull`.")
    return 0


def _apply_filtered_patch(
    source_repo: Path,
    target_dir: Path,
    base_ref: str,
    target_ref: str,
    included: list[tuple[str, str]],
) -> bool:
    """Apply binary patch for `included` paths from base_ref..target_ref onto target_dir.

    Returns True if a non-empty patch was applied, False if clean no-op.
    """
    if not included:
        return False
    paths = [p for _, p in included]
    diff_proc = run_git(
        source_repo,
        ["diff", "--binary", base_ref, target_ref, "--", *paths],
        binary=True,
        check=True,
    )
    patch_bytes = diff_proc.stdout
    if not patch_bytes or not patch_bytes.strip():
        return False

    fd, tmp_name = tempfile.mkstemp(prefix="g2o_patch_", suffix=".patch")
    patch_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(patch_bytes)
        res = run_git(
            target_dir,
            ["apply", "--3way", "--whitespace=nowarn", str(patch_path)],
            check=False,
        )
        if res.returncode != 0:
            detail = (res.stderr or res.stdout).strip()
            raise GitError(f"git apply --3way failed (exit {res.returncode}): {detail}")
        return True
    finally:
        patch_path.unlink(missing_ok=True)


def cmd_discard(ctx: SyncContext, args: argparse.Namespace) -> int:
    with RepoLock(ctx.repo.git_common_dir):
        tx = ctx.read_preview()
        if not tx:
            print("[OK] No active preview transaction to discard.")
            return 0

        mode = str(tx.get("mode") or "")
        if mode == "isolated_worktree":
            wt_path_str = str(tx.get("worktree_path") or "")
            if wt_path_str:
                wt_path = Path(wt_path_str)
                run_git(ctx.repo.repo_root, ["worktree", "remove", "--force", str(wt_path)], check=False)
                if wt_path.parent.exists() and wt_path.parent.parent.resolve() == (ctx.repo.git_common_dir / "preview-worktrees").resolve():
                    shutil.rmtree(wt_path.parent, ignore_errors=True)
                run_git(ctx.repo.repo_root, ["worktree", "prune"], check=False)
            ctx.preview_file.unlink(missing_ok=True)
            print(f"[OK] Discarded isolated preview worktree for branch '{tx.get('branch')}'.")
            return 0

        if mode == "main_workspace":
            original_head = str(tx.get("original_head") or "")
            cur_head = get_head_sha(ctx.repo.repo_root)
            if original_head and cur_head != original_head and not args.force:
                raise ConfigError(
                    f"HEAD moved since preview started ({original_head[:12]} -> {cur_head[:12]}). "
                    "Refusing to silently reset new commits. Inspect `git log` or pass `--force` if you really want to reset."
                )
            pre_untracked = set(tx.get("pre_untracked") or [])
            added_paths = list(tx.get("added_paths") or [])
            _rollback_main_workspace(ctx.repo.repo_root, original_head or cur_head, pre_untracked, added_paths)
            ctx.preview_file.unlink(missing_ok=True)
            remaining = _get_porcelain_items(ctx.repo.repo_root)
            print(
                f"[OK] Preview for branch '{tx.get('branch')}' discarded cleanly "
                f"(remaining dirty items: {len(remaining)}; local ignored files like .env untouched)."
            )
            return 0

        raise ConfigError(f"Unknown preview transaction mode '{mode}' in '{ctx.preview_file}'.")


def cmd_pull(ctx: SyncContext, args: argparse.Namespace) -> int:
    # Backward-compatible shortcut: `pull --branch <feat>` routes to transactional `preview`
    if args.branch:
        print("[NOTE] `pull --branch` routes to transactional `preview` (run `discard` after verification).")
        preview_ns = argparse.Namespace(
            branch=args.branch,
            apply=args.apply,
            isolated_worktree=False,
        )
        return cmd_preview(ctx, preview_ns)

    ctx.assert_dual_remote()
    ctx.assert_on_local_branch()
    ctx.assert_no_active_preview()

    if not ctx.state["last_github_commit"]:
        raise ConfigError(
            f"last_github_commit is not initialized in '{ctx.state_file}'. "
            "Run `sync_mirror.py init-mirror --execute` (new mirror) or `sync_mirror.py mark-synced` (already aligned)."
        )

    base_ref = ctx.state["last_github_commit"]
    target_tip = ctx.fetch_mirror_base_tip(allow_missing=False)
    if base_ref == target_tip:
        print(f"[pull] Nothing new on {ctx.state['github_remote']}/{ctx.state['github_branch']} ({target_tip[:12]}).")
        return 0

    logs = run_git(ctx.repo.repo_root, ["log", "--oneline", f"{base_ref}..{target_tip}"], check=True).stdout.splitlines()
    all_entries = _get_delta_entries(ctx.repo.repo_root, base_ref, target_tip)
    included = [(s, p) for s, p in all_entries if not is_blocked_path(p, ctx.pull_skipped)]
    skipped = [(s, p) for s, p in all_entries if is_blocked_path(p, ctx.pull_skipped)]

    print(f"\n=== Incremental Pull Preview: {base_ref[:12]}..{target_tip[:12]} ===")
    print(f"Commits ({len(logs)}):")
    for line in logs[:25]:
        print(f"  {line}")
    print(f"Files to apply : {len(included)} | Skipped protected paths: {len(skipped)}")
    for s, p in included[:40]:
        print(f"  [{s}] {p}")
    for _, p in skipped:
        print(f"  [SKIP] {p}")
    ctx.print_watch_alerts(included)

    if not args.apply:
        print(f"\nDry-run complete. Re-run with `--apply` to apply onto '{ctx.local_branch}'.")
        return 0

    with RepoLock(ctx.repo.git_common_dir):
        dirty = _get_porcelain_items(ctx.repo.repo_root)
        if dirty and not args.force_dirty:
            raise ConfigError(
                f"Working tree on '{ctx.local_branch}' is dirty ({len(dirty)} item(s)). Commit/stash first or pass --force-dirty."
            )
        _check_untracked_collisions(ctx.repo.repo_root, included)

        applied = _apply_filtered_patch(ctx.repo.repo_root, ctx.repo.repo_root, base_ref, target_tip, included)
        if not applied:
            # Clean no-op (only skipped protected paths or zero content delta)
            ctx.state["last_github_commit"] = target_tip
            ctx.state["pending_github_commit"] = ""
            ctx.save_state()
            print(f"[OK] No applicable file delta (clean no-op). Advanced mirror anchor to {target_tip[:12]}.")
            return 0

        # Record exact pulled commit as pending so mark-synced never swallows concurrent newer remote commits
        ctx.state["pending_github_commit"] = target_tip
        ctx.save_state()

        print(f"\n[OK] Applied incremental mirror delta through {target_tip[:12]} onto '{ctx.local_branch}'.")
        print("Next steps:")
        print("  1. Inspect `git status` & `git diff`, then run local verification.")
        print(f"  2. Commit on '{ctx.local_branch}' and push to internal `origin`.")
        print(f"  3. Run `sync_mirror.py mark-synced` to lock mirror anchor at {target_tip[:12]}.")
    return 0


def cmd_push(ctx: SyncContext, args: argparse.Namespace) -> int:
    ctx.assert_dual_remote()
    ctx.assert_on_local_branch()
    ctx.assert_no_active_preview()

    if ctx.state["pending_github_commit"]:
        raise ConfigError(
            f"Unfinished pull pending at {ctx.state['pending_github_commit'][:12]}. "
            "Commit your pulled changes and run `sync_mirror.py mark-synced` before pushing."
        )
    if not ctx.state["last_gitlab_commit"] or not ctx.state["last_github_commit"]:
        raise ConfigError(
            f"Sync anchors are not initialized in '{ctx.state_file}'. "
            "Run `sync_mirror.py init-mirror --execute` or `sync_mirror.py mark-synced` first."
        )

    remote_tip = ctx.fetch_mirror_base_tip(allow_missing=False)
    if remote_tip != ctx.state["last_github_commit"]:
        raise ConfigError(
            f"Mirror '{ctx.state['github_remote']}/{ctx.state['github_branch']}' has unpulled commits "
            f"(last synced {ctx.state['last_github_commit'][:12]}, remote {remote_tip[:12]}). "
            "Run `sync_mirror.py pull --apply` first to avoid divergence."
        )

    dirty = _get_porcelain_items(ctx.repo.repo_root)
    if dirty and not args.force_dirty:
        raise ConfigError(
            f"Working tree on '{ctx.local_branch}' has {len(dirty)} uncommitted item(s). Commit/stash first or pass --force-dirty."
        )

    head_sha = get_head_sha(ctx.repo.repo_root)
    from_sha = ctx.state["last_gitlab_commit"]
    if from_sha == head_sha:
        print(f"[push] Mirror is already up-to-date with local '{ctx.local_branch}' ({head_sha[:12]}).")
        return 0

    logs = run_git(ctx.repo.repo_root, ["log", "--oneline", f"{from_sha}..{head_sha}"], check=True).stdout.splitlines()
    all_entries = _get_delta_entries(ctx.repo.repo_root, from_sha, head_sha)
    included = [(s, p) for s, p in all_entries if not is_blocked_path(p, ctx.push_blocked)]
    blocked = [(s, p) for s, p in all_entries if is_blocked_path(p, ctx.push_blocked)]

    # Clean commit message without leaking internal branch names
    commit_msg = (args.message or "").strip() or f"sync: sanitized delta ({from_sha[:7]}..{head_sha[:7]})"
    assert_sanitized_text(commit_msg, "CommitMessage", extra_patterns=ctx.cfg.extra_redact_patterns, allowlist=ctx.allowlist)

    # Incremental diff added-line content scan (runs EVEN in dry-run!)
    findings: list[Finding] = []
    for status, rel_path in included:
        if status == "D":
            continue
        mode = _get_tree_entry_mode(ctx.repo.repo_root, "HEAD", rel_path)
        if mode == "160000":
            continue
        if mode == "120000":
            blob = run_git(ctx.repo.repo_root, ["show", f"HEAD:{rel_path}"], binary=True, check=True).stdout
            _validate_symlink_target(rel_path, blob.decode("utf-8", errors="strict"), ctx.push_blocked)
            continue
        diff_res = run_git(
            ctx.repo.repo_root,
            ["diff", "-U0", from_sha, head_sha, "--", rel_path],
            check=True,
        )
        findings.extend(
            scan_unified_diff_added_lines(
                rel_path,
                diff_res.stdout,
                extra_patterns=ctx.cfg.extra_redact_patterns,
                allow_redact_patterns=ctx.allow_redact_paths,
                allowlist=ctx.allowlist,
            )
        )
    if findings:
        raise _format_findings_error(findings, "push incremental diff")

    print(f"\n=== Sanitized Push Preview: {from_sha[:12]}..{head_sha[:12]} -> {ctx.state['github_remote']}/{ctx.mirror_base_branch} ===")
    print(f"Local commits ({len(logs)}):")
    for line in logs[:25]:
        print(f"  {line}")
    print(f"Files to push  : {len(included)} | Blocked paths: {len(blocked)}")
    for s, p in included[:40]:
        print(f"  [{s}] {p}")
    for s, p in blocked:
        print(f"  [BLOCK] ({s}) {p}")
    print(f"Commit message : {commit_msg}")
    print("[OK] Path filter & incremental content sanitization passed.")

    if not args.execute:
        print("\nDry-run complete. Re-run with `--execute` to push sanitized commit to mirror.")
        return 0

    with RepoLock(ctx.repo.git_common_dir):
        tmp_parent = Path(tempfile.mkdtemp(prefix="g2o_push_", dir=str(ctx.repo.git_common_dir)))
        wt_dir = tmp_parent / "wt"
        try:
            # Always detach directly from freshly verified remote_tip (never trusts stray local gh-* branch!)
            run_git(ctx.repo.repo_root, ["worktree", "add", "--detach", str(wt_dir), remote_tip], check=True)

            for status, rel_path in included:
                if status == "D":
                    run_git(wt_dir, ["rm", "-f", "--ignore-unmatch", "--", rel_path], check=True)
                else:
                    mode = _get_tree_entry_mode(ctx.repo.repo_root, "HEAD", rel_path)
                    _stage_entry_from_head(ctx.repo.repo_root, wt_dir, rel_path, mode, ctx.push_blocked)

            # Full staged mirror tree path safety audit (case-insensitive)
            staged_paths = _list_staged_paths(wt_dir)
            leaked_paths = [p for p in staged_paths if is_blocked_path(p, ctx.push_blocked)]
            if leaked_paths:
                raise SecurityError(
                    f"SAFETY ABORT: blocked path(s) present in mirror index: {', '.join(leaked_paths[:10])}. Push cancelled."
                )

            if ctx.cfg.merged.get("enable_gitleaks"):
                run_optional_gitleaks(wt_dir)

            cached_diff = run_git(wt_dir, ["diff", "--cached", "--quiet"], check=False)
            if cached_diff.returncode == 0:
                ctx.state["last_gitlab_commit"] = head_sha
                ctx.save_state()
                print(f"[OK] No mirror-visible changes after sanitization; updated local anchor to {head_sha[:12]}.")
                return 0

            commit_args: list[str] = []
            if ctx.cfg.merged.get("mirror_git_name"):
                commit_args.extend(["-c", f"user.name={ctx.cfg.merged['mirror_git_name']}"])
            if ctx.cfg.merged.get("mirror_git_email"):
                commit_args.extend(["-c", f"user.email={ctx.cfg.merged['mirror_git_email']}"])
            commit_args.extend(["commit", "-m", commit_msg])
            run_git(wt_dir, commit_args, check=True)
            new_mirror_tip = get_head_sha(wt_dir)

            print(f"[sync] Pushing {new_mirror_tip[:12]} -> {ctx.state['github_remote']}/{ctx.mirror_base_branch} ...")
            run_git(wt_dir, ["push", ctx.state["github_remote"], f"HEAD:refs/heads/{ctx.mirror_base_branch}"], check=True)

            # Verify remote ref actually matches pushed commit BEFORE advancing sync state
            verified_remote = ctx.ls_remote_branch_sha(ctx.mirror_base_branch)
            if verified_remote != new_mirror_tip:
                raise GitError(
                    f"Post-push verification mismatch: expected {new_mirror_tip}, remote has {verified_remote}."
                )

            ctx.state["last_github_commit"] = new_mirror_tip
            ctx.state["last_gitlab_commit"] = head_sha
            ctx.state["pending_github_commit"] = ""
            ctx.save_state()
            print(
                f"[OK] Sanitized push complete. Mirror {ctx.state['github_remote']}/{ctx.mirror_base_branch} = "
                f"{new_mirror_tip[:12]} | Local = {head_sha[:12]}"
            )
        finally:
            run_git(ctx.repo.repo_root, ["worktree", "remove", "--force", str(wt_dir)], check=False)
            shutil.rmtree(tmp_parent, ignore_errors=True)
            run_git(ctx.repo.repo_root, ["worktree", "prune"], check=False)
    return 0


def cmd_mark_synced(ctx: SyncContext, args: argparse.Namespace) -> int:
    ctx.assert_dual_remote()
    ctx.assert_on_local_branch()
    ctx.assert_no_active_preview()

    dirty = _get_porcelain_items(ctx.repo.repo_root)
    if dirty and not args.force_dirty:
        raise ConfigError(
            f"Working tree on '{ctx.local_branch}' has {len(dirty)} uncommitted item(s). "
            "Commit your changes first (or pass --force-dirty) before locking sync anchors."
        )

    with RepoLock(ctx.repo.git_common_dir):
        remote_tip = ctx.fetch_mirror_base_tip(allow_missing=False)
        head_sha = get_head_sha(ctx.repo.repo_root)
        pending = ctx.state["pending_github_commit"]
        last_gh = ctx.state["last_github_commit"]

        if pending and not args.force_reanchor:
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

        ctx.state["last_github_commit"] = target_gh
        ctx.state["last_gitlab_commit"] = head_sha
        ctx.state["pending_github_commit"] = ""
        ctx.save_state()

        print(
            f"[OK] Sync anchors updated: {ctx.state['github_remote']}/{ctx.mirror_base_branch}={target_gh[:12]} "
            f"<-> {ctx.local_branch}={head_sha[:12]}"
        )
    return 0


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

    p_prev = sub.add_parser("preview", parents=[common], help="Transactionally preview an unmerged remote feature branch")
    p_prev.add_argument("--branch", required=True, help="Remote feature branch name to preview")
    p_prev.add_argument("--apply", action="store_true", help="Apply preview transaction (default is dry-run)")
    p_prev.add_argument("--isolated-worktree", action="store_true", help="Stage preview in an isolated Git worktree instead of main workspace")

    p_disc = sub.add_parser("discard", parents=[common], help="Cleanly roll back the active preview transaction")
    p_disc.add_argument("--force", action="store_true", help="Force discard even if HEAD moved since preview started")

    p_pull = sub.add_parser("pull", parents=[common], help="Pull incremental delta from mirror base branch (or preview --branch)")
    p_pull.add_argument("--apply", action="store_true", help="Apply incremental patch onto local branch")
    p_pull.add_argument("--branch", default="", help="Shortcut to `preview --branch <feat>`")
    p_pull.add_argument("--force-dirty", action="store_true", help="Allow pulling onto dirty working tree")

    p_push = sub.add_parser("push", parents=[common], help="Push sanitized delta from local branch to mirror")
    p_push.add_argument("--execute", action="store_true", help="Execute sanitized push (default is dry-run)")
    p_push.add_argument("--message", default="", help="Custom sanitized mirror commit message")
    p_push.add_argument("--force-dirty", action="store_true", help="Allow pushing HEAD while working tree has uncommitted edits")

    p_ms = sub.add_parser("mark-synced", parents=[common], help="Lock sync anchors safely after committing local changes")
    p_ms.add_argument("--force-reanchor", action="store_true", help="Explicitly re-anchor to latest remote tip without pending pull")
    p_ms.add_argument("--force-dirty", action="store_true", help="Allow locking anchor with uncommitted working tree changes")

    return parser


def main(argv: list[str] | None = None) -> int:
    configure_stdio_utf8()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        ctx = SyncContext(args)
        handlers = {
            "status": cmd_status,
            "init-mirror": cmd_init_mirror,
            "preview": cmd_preview,
            "discard": cmd_discard,
            "pull": cmd_pull,
            "push": cmd_push,
            "mark-synced": cmd_mark_synced,
        }
        return handlers[args.command](ctx, args)
    except (ConfigError, SecurityError, GitError, Gemini2OrcaError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
