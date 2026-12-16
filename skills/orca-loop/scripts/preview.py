"""Read-only review, the in-place preview of one reviewed commit, discard, and the shared patch transaction.

A preview applies exactly the reviewed change set B..F to the main work tree and index (so `.env`, dependencies and
running dev servers are reused) and records a hash of every file it touched. Discard restores only those files and
refuses, leaving everything untouched, when the user edited one of them, unless --force backs them up first.
"""

from __future__ import annotations

import shutil
import tempfile
import time
from pathlib import Path

import cfg
import gitx
import scan
from gitx import ConfigError, LoopError, SecurityError

LIST_KEYS = ("changed_paths", "created_paths", "deleted_paths")


def classify(repo: gitx.Repo, conf, a: str, b: str, *, strict: bool = True) -> list[tuple[str, str, str, str]]:
    """Print every path of a..b with its flags; with `strict`, refuse blocked paths, symlinks and submodules."""
    entries = gitx.diff_entries(repo, a, b)
    problems = []
    for status, old_mode, new_mode, path in entries:
        flags = []
        if scan.is_blocked_path(path, conf.extra_blocked_paths):
            flags.append("BLOCKED")
        if gitx.SYMLINK in (old_mode, new_mode):
            flags.append("SYMLINK")
        if gitx.GITLINK in (old_mode, new_mode):
            flags.append("SUBMODULE")
        if flags:
            problems.append(gitx.clean(path))
        if scan.is_high_risk(path):
            flags.append("HIGH-RISK")
        print(f"  {status} {gitx.clean(path)}" + "".join(f" [{flag}]" for flag in flags))
    if strict and problems:
        raise SecurityError(
            f"{len(problems)} path(s) are blocked, symlinks or submodules, which orca-loop never applies: "
            f"{', '.join(problems[:20])}. Ask Orca to drop them, or handle them by hand."
        )
    return entries


def _print_diff(repo: gitx.Repo, a: str, b: str, stat: bool) -> None:
    args = ["diff", "--no-color", "--no-ext-diff", "--no-textconv", *(["--stat"] if stat else []), a, b]
    print(gitx.clean(gitx.text(gitx.git(repo.root, *args).stdout)).rstrip("\n"))


def _tips(repo: gitx.Repo, targets, feat: str) -> tuple[str, str]:
    """Fetch the remote base tip B and feature tip F; B must be an ancestor of F."""
    base_sha = gitx.fetch(repo, targets.remote, targets.base_branch)
    feat_sha = gitx.fetch(repo, targets.remote, feat)
    if feat_sha == base_sha:
        raise LoopError(f"'{feat}' has no commits on top of {targets.remote}/{targets.base_branch} ({base_sha}).")
    if not gitx.is_ancestor(repo, base_sha, feat_sha):
        raise LoopError(
            f"{targets.remote}/{targets.base_branch} ({base_sha}) is not an ancestor of '{feat}' ({feat_sha}). "
            f"Ask Orca to rebase '{feat}' onto {base_sha} and push again, then review again."
        )
    return base_sha, feat_sha


def review_branch(repo: gitx.Repo, conf, targets, feat: str, stat: bool) -> int:
    feat = gitx.branch_name(feat, "--branch")
    base_sha, feat_sha = _tips(repo, targets, feat)
    print(f"Changed files {targets.base_branch}..{feat}:")
    classify(repo, conf, base_sha, feat_sha)
    _print_diff(repo, base_sha, feat_sha, stat)
    print(f"BASE_SHA={base_sha}")
    print(f"VERIFIED_SHA={feat_sha}")
    print(f"[NEXT] {gitx.command('preview', '--branch', feat, '--apply', '--expect-base', base_sha, '--expect-sha', feat_sha)}")
    return 0


def review_pull(repo: gitx.Repo, conf, targets, stat: bool) -> int:
    tip = gitx.fetch(repo, targets.remote, targets.base_branch)
    if targets.mode == "dual_remote":
        start = str(cfg.mirror_state(repo).get("anchor") or "")
        if not start:
            raise LoopError("No mirror anchor yet: see `mirror status`.")
        next_args = ("mirror", "pull", "--expect-sha", tip)
    else:
        start = gitx.head(repo)
        next_args = ("pull", "--apply", "--expect-sha", tip)
    if start != tip:
        if not gitx.is_ancestor(repo, start, tip):
            raise LoopError(f"{start} is not an ancestor of {targets.remote}/{targets.base_branch} ({tip}): no fast-forward is possible.")
        print(f"Incoming changes {start}..{tip}:")
        classify(repo, conf, start, tip, strict=False)
        _print_diff(repo, start, tip, stat)
    else:
        print("Already up to date.")
    print(f"PULL_TIP_SHA={tip}")
    if start != tip:
        print(f"[NEXT] {gitx.command(*next_args)}")
    return 0


def filtered_tree(repo: gitx.Repo, conf, treeish: str) -> tuple[str, dict[str, tuple[str, str]]]:
    """Tree of `treeish` without blocked paths (what an external mirror may hold), and its entries."""
    entries = {
        path: value for path, value in gitx.ls_tree(repo, treeish).items()
        if not scan.is_blocked_path(path, conf.extra_blocked_paths)
    }
    records = b"".join(f"{mode} {oid}\t".encode() + _encode(path) + b"\0" for path, (mode, oid) in entries.items())
    with tempfile.TemporaryDirectory(prefix="orca_loop_idx_") as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        gitx.git(repo.root, "update-index", "-z", "--index-info", data=records, env=env)
        tree = gitx.out(repo.root, "write-tree", env=env)
    return tree, entries


def apply_patch(repo: gitx.Repo, conf, a: str, b: str) -> dict:
    """Apply a..b to the index and work tree in place; return the record that `revert` needs."""
    entries = classify(repo, conf, a, b)
    paths = [entry[3] for entry in entries]
    if not paths:
        raise LoopError(f"Nothing to apply: {a} and {b} have identical trees.")
    clashes = gitx.overlaps(paths, gitx.local_entries(repo))
    if clashes:
        raise LoopError(
            f"Refusing to touch path(s) with local, untracked or ignored content: {', '.join(map(gitx.clean, clashes[:20]))}. "
            "Commit, move or remove them first; nothing was changed."
        )
    diff = ("diff", "--binary", "--full-index", "--no-renames", "--no-ext-diff", "--no-textconv", "--no-color", a, b)
    patch = gitx.git(repo.root, *diff).stdout
    gitx.git(repo.root, "apply", "--index", "--whitespace=nowarn", "--check", data=patch)
    gitx.git(repo.root, "apply", "--index", "--whitespace=nowarn", data=patch)
    record = {
        "changed_paths": [p for s, _o, _n, p in entries if s not in ("A", "D")],
        "created_paths": [p for s, _o, _n, p in entries if s == "A"],
        "deleted_paths": [p for s, _o, _n, p in entries if s == "D"],
    }
    try:
        record["after_hashes"] = {path: gitx.file_state(repo.root, path) for path in paths}
        record["index_tree"] = gitx.out(repo.root, "write-tree")
    except BaseException:
        restore(repo, record)
        raise
    return record


def _encode(path: str) -> bytes:
    return path.encode("utf-8", "surrogateescape")


def _nul(paths: list[str]) -> bytes:
    return b"".join(_encode(path) + b"\0" for path in paths)


def restore(repo: gitx.Repo, record: dict) -> None:
    """Put the record's paths back to HEAD in index and work tree; remove created files and emptied folders."""
    tracked = record["changed_paths"] + record["deleted_paths"]
    from_file = ("--pathspec-from-file=-", "--pathspec-file-nul")
    if tracked:
        gitx.git(repo.root, "restore", "--source=HEAD", "--staged", "--worktree", *from_file, data=_nul(tracked))
    if record["created_paths"]:
        # --force: a created file the user edited (and --force backed up) still leaves the index cleanly.
        untrack = ("rm", "--cached", "--force", "--quiet", "--ignore-unmatch", *from_file)
        gitx.git(repo.root, *untrack, data=_nul(record["created_paths"]))
    for rel in record["created_paths"]:
        path = repo.root / rel
        if path.is_file() or path.is_symlink():
            path.unlink()
        folder = path.parent
        while folder != repo.root and repo.root in folder.parents:
            try:
                folder.rmdir()
            except OSError:
                break
            folder = folder.parent


def owned_edits(repo: gitx.Repo, record: dict) -> list[str]:
    """Patch paths whose current state differs from what the patch left (including re-created deletions)."""
    return sorted(p for p, digest in record["after_hashes"].items() if gitx.file_state(repo.root, p) != digest)


def revert(repo: gitx.Repo, record: dict, *, force: bool = False, backup: bool = False, label: str = "discard") -> None:
    edited = owned_edits(repo, record)
    if edited and not force:
        raise LoopError(
            f"{label} refused: you changed {len(edited)} file(s) the patch owns: {', '.join(map(gitx.clean, edited[:20]))}. "
            "Nothing was touched. Keep your work, or re-run with --force (backs them up first)."
        )
    to_copy = list(record["after_hashes"]) if backup else edited
    if to_copy:
        print(f"[backup] {len(to_copy)} file(s) copied to {_backup(repo, to_copy)}")
    restore(repo, record)


def _backup(repo: gitx.Repo, paths: list[str]) -> Path:
    folder = repo.git_dir / "orca-loop-backup"
    folder.mkdir(exist_ok=True)
    dest = Path(tempfile.mkdtemp(dir=folder, prefix=time.strftime("%Y%m%d-%H%M%S-")))
    for rel in paths:
        source = repo.root / rel
        if source.is_file() and not source.is_symlink():
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, dest / rel)
    return dest


def load_preview(repo: gitx.Repo) -> dict | None:
    state = cfg.preview_state(repo)
    if state is None:
        return None
    shas = [state.get(k) for k in ("base_sha", "feature_sha", "original_head")]
    valid = all(isinstance(state.get(k), list) for k in LIST_KEYS) and isinstance(state.get("after_hashes"), dict)
    if not valid or not all(isinstance(s, str) and gitx.SHA_RE.fullmatch(s) for s in shas):
        raise ConfigError(f"Preview state {repo.git_dir / cfg.PREVIEW_FILE} is corrupt; inspect it and restore by hand.")
    return state


def check_owner(repo: gitx.Repo, state: dict) -> None:
    """The preview belongs to this work tree, branch and HEAD; otherwise nothing is touched."""
    if Path(state.get("repo_root", "")) != repo.root:
        raise LoopError(f"The preview was recorded for {state.get('repo_root')}, not {repo.root}.")
    if gitx.current_branch(repo) != state.get("original_branch") or gitx.head(repo) != state["original_head"]:
        raise LoopError(
            f"Branch or HEAD changed since the preview was applied (expected {state.get('original_branch') or 'detached'} "
            f"at {state['original_head']}). Nothing was touched; switch back first."
        )


def preview(repo: gitx.Repo, conf, targets, args) -> int:
    feat = gitx.branch_name(args.branch, "--branch")
    if not args.apply:
        base_sha, feat_sha = _tips(repo, targets, feat)
        print(f"[DRY-RUN] {feat} ({feat_sha}) on {targets.base_branch} ({base_sha}) would change:")
        classify(repo, conf, base_sha, feat_sha)
        print(f"[NEXT] Review the full diff first: {gitx.command('review', '--branch', feat)}")
        return 0
    if not (args.expect_base and args.expect_sha):
        raise ConfigError("--apply requires both --expect-base and --expect-sha (the full SHAs printed by `review`).")
    expect_base = gitx.full_sha(args.expect_base, "--expect-base")
    expect_sha = gitx.full_sha(args.expect_sha, "--expect-sha")
    with gitx.lock(repo, "preview"):
        cfg.refuse_busy(repo)
        base_sha, feat_sha = _tips(repo, targets, feat)
        if (base_sha, feat_sha) != (expect_base, expect_sha):
            raise LoopError(f"The remote moved since review (base {base_sha}, feature {feat_sha}). Review again.")
        head = gitx.head(repo)
        if targets.mode == "dual_remote":
            if filtered_tree(repo, conf, head)[0] != gitx.tree_of(repo, base_sha):
                raise LoopError("Your HEAD (without blocked paths) differs from the base tip; bring the mirror in sync first.")
        elif head != base_sha:
            raise LoopError(f"Local HEAD {head} must equal the base tip {base_sha}; align with `review --pull` and `pull` first.")
        record = apply_patch(repo, conf, base_sha, feat_sha)
        state = {
            "repo_root": str(repo.root), "branch": feat, "original_branch": gitx.current_branch(repo),
            "original_head": head, "base_sha": base_sha, "feature_sha": feat_sha, **record,
        }
        try:
            gitx.write_json(repo.git_dir / cfg.PREVIEW_FILE, state)
        except BaseException:
            restore(repo, record)
            raise
    print(f"[OK] Preview of {feat} ({feat_sha}) applied in place ({len(record['after_hashes'])} path(s)).")
    print("[NEXT] Verify in the real environment, then `land --from-preview --message-file <evidence>` or `discard`.")
    return 0


def discard_locked(repo: gitx.Repo, state: dict, *, force: bool = False, backup: bool = False) -> None:
    check_owner(repo, state)
    revert(repo, state, force=force, backup=backup)
    (repo.git_dir / cfg.PREVIEW_FILE).unlink()


def discard(repo: gitx.Repo, args) -> int:
    state = load_preview(repo)
    if not state:
        print("No active preview.")
        return 0
    with gitx.lock(repo, "discard"):
        discard_locked(repo, state, force=args.force, backup=args.backup)
    print(f"[OK] Preview of {state['branch']} discarded; the work tree is back at {state['original_head']}.")
    return 0
