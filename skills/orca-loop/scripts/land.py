"""Land the verified preview commit with a local fast-forward push (decision 2A), and fast-forward pulls.

`land` pushes exactly the commit F that was previewed and verified, and only while the remote base is still the
B it was previewed on and no previewed file was edited locally. Nothing is ever force-pushed.
"""

from __future__ import annotations

import sys

import cfg
import gitx
import orca
import preview
import scan
from gitx import ConfigError, LoopError


def _ff_merge(repo: gitx.Repo, sha: str) -> None:
    gitx.git(repo.root, "merge", "--ff-only", "--no-overwrite-ignore", "--no-autostash", "--quiet", sha)
    if gitx.head(repo) != sha:
        raise gitx.GitError(f"After the fast-forward HEAD is {gitx.head(repo)}, not {sha}; inspect the repository.")


def land(repo: gitx.Repo, conf, targets, args) -> int:
    if not args.from_preview:
        raise ConfigError("land needs --from-preview: only the verified preview commit can land.")
    state = preview.load_preview(repo)
    if not state:
        raise LoopError("No active preview: run `review --branch` and `preview --apply` first.")
    evidence = orca.read_text_file(args.message_file, "--message-file")
    remote, base = targets.remote, targets.base_branch
    base_sha, feat_sha, feat = state["base_sha"], state["feature_sha"], state["branch"]
    notice = f"Verified commit {feat_sha} landed on {base}; you may close this session.\n\nEvidence:\n{evidence}"
    if args.notify_session:
        orca.token(args.notify_session, "--notify-session")
        if len(notice) > orca.MAX_MESSAGE:
            raise ConfigError(f"The evidence is too long to send (limit {orca.MAX_MESSAGE} characters).")
        scan.check_text(notice, "land notice", conf)
    with gitx.lock(repo, "land"):
        preview.check_owner(repo, state)
        if gitx.ls_remote(repo, remote, base) != base_sha:
            raise LoopError(f"{remote}/{base} is no longer {base_sha}. Discard, review and preview again.")
        if gitx.ls_remote(repo, remote, feat) != feat_sha:
            raise LoopError(f"{remote}/{feat} is no longer the previewed {feat_sha}. Discard, review and preview again.")
        edited = preview.owned_edits(repo, state)
        if edited:
            raise LoopError(
                f"You edited previewed file(s) {', '.join(map(gitx.clean, edited[:20]))}: the commit that would land "
                "is not what you are running. Ask Orca to include the change, or `discard`."
            )
        if args.dry_run:
            print(f"[DRY-RUN] Would discard the preview, push {feat_sha} to {remote}/{base} (fast-forward from {base_sha})"
                  + (f", delete {remote}/{feat}" if args.delete_branch else "")
                  + (f", notify {args.notify_session}" if args.notify_session else "") + ". Nothing was changed.")
            return 0
        preview.discard_locked(repo, state)
        push = gitx.git(repo.root, "push", "--porcelain", remote, f"{feat_sha}:refs/heads/{base}", check=False)
        if push.returncode != 0:
            detail = gitx.clean(gitx.mask_url(gitx.text(push.stderr or push.stdout).strip()))[-600:]
            print(f"[REJECTED] {detail}", file=sys.stderr)
            print("[NEXT] The preview was discarded cleanly. If the branch is protected, open a pull request:\n"
                  f"  gh pr create --head {feat} --base {base} --title \"Land {feat} ({feat_sha[:12]})\" "
                  f"--body-file {args.message_file}", file=sys.stderr)
            raise LoopError(f"Push of {feat_sha} to {remote}/{base} was rejected; nothing landed.")
        if gitx.ls_remote(repo, remote, base) != feat_sha:
            raise LoopError(f"The push reported success but {remote}/{base} is not {feat_sha}; inspect the remote.")
        print(f"[OK] Landed {feat_sha} on {remote}/{base}.")
        if targets.mode == "dual_remote":
            print(f"[NEXT] Bring it into the internal repository: {gitx.command('mirror', 'pull', '--expect-sha', feat_sha)}")
        else:
            _ff_merge(repo, feat_sha)
            print(f"[OK] Local HEAD fast-forwarded to {feat_sha}.")
        if args.delete_branch:
            deleted = gitx.git(repo.root, "push", "--porcelain", remote, "--delete", feat, check=False)
            print(f"[OK] Deleted {remote}/{feat}." if deleted.returncode == 0 else f"[WARN] Could not delete {remote}/{feat}.")
    if args.notify_session:
        try:
            orca.send(orca.connect(conf, args.orca_env), args.notify_session, notice)
            print(f"[OK] Notified {args.notify_session}.")
        except LoopError as exc:
            print(f"[WARN] Landed, but the completion notice was not sent: {exc}", file=sys.stderr)
    return 0


def pull(repo: gitx.Repo, conf, targets, args) -> int:
    if not args.apply:
        raise ConfigError("Inspect with `review --pull` first, then run `pull --apply --expect-sha <PULL_TIP_SHA>`.")
    sha = gitx.full_sha(args.expect_sha, "--expect-sha")
    if targets.mode == "dual_remote":
        raise LoopError(f"Dual-remote repository: use {gitx.command('mirror', 'pull', '--expect-sha', sha)}")
    with gitx.lock(repo, "pull"):
        cfg.refuse_busy(repo)
        tip = gitx.fetch(repo, targets.remote, targets.base_branch)
        if tip != sha:
            raise LoopError(f"{targets.remote}/{targets.base_branch} is {tip}, not the reviewed {sha}. Review again.")
        head = gitx.head(repo)
        if head == sha:
            print("Already up to date.")
            return 0
        if not gitx.is_ancestor(repo, head, sha):
            raise LoopError(f"Local HEAD {head} is not an ancestor of {sha}: no fast-forward is possible.")
        paths = [entry[3] for entry in gitx.diff_entries(repo, head, sha)]
        clashes = gitx.overlaps(paths, gitx.local_entries(repo))
        if clashes:
            raise LoopError(f"Incoming path(s) collide with local, untracked or ignored files: {', '.join(map(gitx.clean, clashes[:20]))}.")
        _ff_merge(repo, sha)
    print(f"[OK] Fast-forwarded to {sha}.")
    return 0
