"""Optional dual-remote mirror: one sanitized branch on an external remote kept in step with an internal repository.

Only `orca_loop.py mirror ...` imports this module; the core never does. The mirror branch has its own clean history:
the first push is a parentless commit of the filtered HEAD tree, each later push a child of the recorded anchor.
Remote commits (e.g. landed Orca work) come back with `mirror pull`, are committed internally by the user and
confirmed with `mirror mark-synced`, which advances the anchor to exactly the pulled commit.

State: <git-common-dir>/orca-loop-mirror.json = {remote, base_branch, anchor, pending_anchor, pre_pull_head,
expected_tree} plus, while a pull is pending, the patch record used by `mirror abort`.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import cfg
import gitx
import preview
import scan
from gitx import ConfigError, LoopError, SecurityError

DEFAULT_MESSAGE = "Sync from the internal repository"
NEUTRAL_AUTHOR = {
    "GIT_AUTHOR_NAME": "orca-loop mirror", "GIT_AUTHOR_EMAIL": "mirror@orca-loop.invalid",
    "GIT_COMMITTER_NAME": "orca-loop mirror", "GIT_COMMITTER_EMAIL": "mirror@orca-loop.invalid",
}
KEEP_KEYS = ("remote", "base_branch", "anchor")


def run(repo: gitx.Repo, conf, targets, args) -> int:
    handlers = {"status": status, "push": push, "pull": pull, "mark-synced": mark_synced, "abort": abort}
    return handlers[args.mirror_command](repo, conf, targets, args)


def _state_path(repo: gitx.Repo) -> Path:
    return repo.common_dir / cfg.MIRROR_FILE


def _load(repo: gitx.Repo, targets) -> dict:
    """The mirror state, which must belong to the resolved remote and base branch and hold full SHAs."""
    state = cfg.mirror_state(repo)
    recorded = (state.get("remote"), state.get("base_branch"))
    if state and recorded != (targets.remote, targets.base_branch):
        raise ConfigError(
            f"The mirror state belongs to {recorded[0]}/{recorded[1]}, not {targets.remote}/{targets.base_branch}; "
            "pass matching --remote / --base-branch."
        )
    for key in ("anchor", "pending_anchor", "pre_pull_head"):
        if state.get(key) and not gitx.SHA_RE.fullmatch(str(state[key])):
            raise ConfigError(f"Mirror state {_state_path(repo)} is corrupt ({key}); inspect it by hand.")
    return state


def _save(repo: gitx.Repo, state: dict) -> None:
    gitx.write_json(_state_path(repo), state)


def _push_url(repo: gitx.Repo, remote: str) -> str:
    """The one push URL of `remote`: several would let a single push fan out to unverified places."""
    urls = gitx.out(repo.root, "remote", "get-url", "--push", "--all", remote).splitlines()
    if len(urls) != 1:
        raise ConfigError(f"Remote '{remote}' has {len(urls)} push URLs; the mirror needs exactly one.")
    return urls[0]


def status(repo: gitx.Repo, conf, targets, args) -> int:
    state = _load(repo, targets)
    anchor = state.get("anchor", "")
    print(f"Mirror : {targets.remote}/{targets.base_branch} ({gitx.mask_url(_push_url(repo, targets.remote))})")
    print(f"Anchor : {anchor or 'none (the first `mirror push --execute` creates it)'}")
    if anchor:
        local = gitx.diff_entries(repo, gitx.tree_of(repo, anchor), preview.filtered_tree(repo, conf, "HEAD")[0])
        print(f"Local changes not on the mirror: {len(local)}")
        for entry in local:
            print(f"  {entry[0]} {gitx.clean(entry[3])}")
    tip = gitx.ls_remote(repo, targets.remote, targets.base_branch)
    if tip and not anchor:
        print("[WARN] The remote branch exists but there is no anchor; orca-loop will not guess which commit matches.")
    elif anchor and tip != anchor:
        if tip and gitx.fetch(repo, targets.remote, targets.base_branch) and gitx.is_ancestor(repo, anchor, tip):
            count = gitx.out(repo.root, "rev-list", "--count", f"{anchor}..{tip}")
            print(f"Remote is {count} commit(s) ahead (tip {tip}): `review --pull`, then `mirror pull --expect-sha {tip}`.")
        else:
            print(f"[WARN] The remote branch ({tip or 'deleted'}) no longer descends from the anchor.")
    if state.get("pending_anchor"):
        print(f"Pending pull of {state['pending_anchor']}: commit it, then `mirror mark-synced` (or `mirror abort`).")
    return 0


def _materialize(repo: gitx.Repo, entries: dict[str, tuple[str, str]], dest: Path) -> None:
    """Write the exact blobs of `entries` under `dest` with their original file names (decision 3B)."""
    request = "".join(f"{oid}\n" for _mode, oid in entries.values()).encode()
    data = gitx.git(repo.root, "cat-file", "--batch", data=request).stdout if entries else b""
    pos = 0
    root = dest.resolve()
    for rel in entries:
        header_end = data.index(b"\n", pos)
        size = int(data[pos:header_end].split()[2])
        target = dest.joinpath(*rel.split("/"))
        if root not in target.resolve().parents:
            raise SecurityError(f"Refusing to materialize a path outside the scan directory: {gitx.clean(rel)}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data[header_end + 1:header_end + 1 + size])
        pos = header_end + 1 + size + 1


def push(repo: gitx.Repo, conf, targets, args) -> int:
    base = targets.base_branch
    with gitx.lock(repo, "mirror push"):
        cfg.refuse_busy(repo)
        state = _load(repo, targets)
        anchor = state.get("anchor", "")
        url = _push_url(repo, targets.remote)
        tip = gitx.ls_remote(repo, url, base)
        if anchor and tip != anchor:
            raise LoopError(
                f"The mirror moved to {tip or '(deleted)'} but the anchor is {anchor}. Run `review --pull` and "
                "`mirror pull --expect-sha <tip>` first; orca-loop never overwrites remote commits."
            )
        if tip and not anchor:
            raise LoopError(
                f"{targets.remote}/{base} already exists but this repository has no mirror anchor; orca-loop will not guess "
                "which commit matches. Push to a new branch name, or set up the anchor by hand."
            )
        tree, entries = preview.filtered_tree(repo, conf, "HEAD")
        links = sorted(gitx.clean(p) for p, (mode, _oid) in entries.items() if mode in (gitx.SYMLINK, gitx.GITLINK))
        if links:
            raise SecurityError(f"The mirror tree would contain symlinks or submodules: {', '.join(links[:20])}.")
        if anchor and gitx.tree_of(repo, anchor) == tree:
            print("Nothing to push: the mirror already holds this tree.")
            return 0
        with tempfile.TemporaryDirectory(prefix="orca_loop_mirror_") as tmp:
            _materialize(repo, entries, Path(tmp))
            scan.check_tree(Path(tmp), conf, "mirror push")
        message = args.message.strip() or DEFAULT_MESSAGE
        if args.message.strip():
            scan.check_text(message, "mirror commit message", conf)
        changes = gitx.diff_entries(repo, gitx.tree_of(repo, anchor), tree) if anchor else None
        scan_note = "scan passed" if getattr(conf, "secret_scan", True) else "scan skipped (secret_scan=false)"
        print(f"{'Initial parentless commit' if not anchor else 'Commit on top of ' + anchor}: "
              f"{len(entries) if changes is None else len(changes)} path(s), {scan_note}.")
        for entry in changes or []:
            print(f"  {entry[0]} {gitx.clean(entry[3])}")
        if not args.execute:
            print("[DRY-RUN] Nothing was pushed; re-run with --execute.")
            return 0
        parents = ["-p", anchor] if anchor else []
        commit = gitx.out(repo.root, "commit-tree", tree, *parents, "-m", message, env=NEUTRAL_AUTHOR)
        lease = f"--force-with-lease=refs/heads/{base}:{anchor}"
        gitx.git(repo.root, "push", "--porcelain", lease, url, f"{commit}:refs/heads/{base}")
        if gitx.ls_remote(repo, url, base) != commit:
            raise LoopError(f"The push reported success but {targets.remote}/{base} is not {commit}; the anchor was kept.")
        _save(repo, {**state, "remote": targets.remote, "base_branch": base, "anchor": commit})
    print(f"[OK] {targets.remote}/{base} is now {commit} (anchor updated).")
    return 0


def pull(repo: gitx.Repo, conf, targets, args) -> int:
    sha = gitx.full_sha(args.expect_sha, "--expect-sha")
    with gitx.lock(repo, "mirror pull"):
        cfg.refuse_busy(repo)
        state = _load(repo, targets)
        anchor = state.get("anchor", "")
        if not anchor:
            raise LoopError("No mirror anchor yet: the first `mirror push --execute` creates it.")
        tip = gitx.fetch(repo, targets.remote, targets.base_branch)
        if tip != sha:
            raise LoopError(f"{targets.remote}/{targets.base_branch} is {tip}, not the reviewed {sha}. Review again.")
        if tip == anchor:
            print("Already in sync.")
            return 0
        if not gitx.is_ancestor(repo, anchor, tip):
            raise LoopError(f"The mirror history no longer contains the anchor {anchor}; resolve it by hand.")
        head = gitx.head(repo)
        record = preview.apply_patch(repo, conf, anchor, tip)
        try:
            expected = preview.filtered_tree(repo, conf, record["index_tree"])[0]
            _save(repo, {**state, **record, "pending_anchor": tip, "pre_pull_head": head, "expected_tree": expected,
                         "pull_branch": gitx.current_branch(repo)})
        except BaseException:
            preview.restore(repo, record)
            raise
    print(f"[OK] Applied {anchor[:12]}..{tip[:12]} to the index and work tree.")
    print("[NEXT] Verify, `git commit`, push to your internal remote, then `mirror mark-synced` (undo: `mirror abort`).")
    return 0


def mark_synced(repo: gitx.Repo, conf, targets, args) -> int:
    with gitx.lock(repo, "mirror mark-synced"):
        state = _load(repo, targets)
        pending = state.get("pending_anchor", "")
        if not pending:
            raise LoopError("No pending mirror pull to confirm.")
        if gitx.out(repo.root, "status", "--porcelain", "--untracked-files=no"):
            raise LoopError("The work tree has uncommitted changes: commit the pulled changes first.")
        head, before = gitx.head(repo), state["pre_pull_head"]
        if head == before or not gitx.is_ancestor(repo, before, head):
            raise LoopError(f"HEAD has not advanced from {before}: commit the pulled changes on top of it first.")
        tree = preview.filtered_tree(repo, conf, head)[0]
        if tree not in (state.get("expected_tree"), gitx.tree_of(repo, pending)):
            raise LoopError("HEAD (without blocked paths) does not match what the mirror pull produced; nothing was marked.")
        _save(repo, {**{k: state[k] for k in KEEP_KEYS}, "anchor": pending})
    print(f"[OK] Mirror anchor advanced to {pending}.")
    return 0


def abort(repo: gitx.Repo, conf, targets, args) -> int:
    with gitx.lock(repo, "mirror abort"):
        state = _load(repo, targets)
        if not state.get("pending_anchor"):
            print("No pending mirror pull.")
            return 0
        if gitx.head(repo) != state["pre_pull_head"] or gitx.current_branch(repo) != state.get("pull_branch"):
            raise LoopError("HEAD moved since the mirror pull (committed? then use `mirror mark-synced`). Nothing was touched.")
        preview.revert(repo, state, force=args.force, backup=args.backup, label="mirror abort")
        _save(repo, {k: state[k] for k in KEEP_KEYS})
    print(f"[OK] Mirror pull of {state['pending_anchor']} undone.")
    return 0
