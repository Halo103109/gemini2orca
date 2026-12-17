#!/usr/bin/env python3
"""orca-loop: the Orca Loop command line (pure Python 3.10+ standard library).

    python3 -I -B skills/orca-loop/scripts/orca_loop.py <subcommand> [options]   (Windows: py -3 -I -B ...)

Flow: doctor -> dispatch -> wait/read/reply -> review --branch -> preview --apply -> verify -> land (or discard)
-> review --pull / pull. The optional `mirror` subcommands live in mirror.py, imported only when used.
"""

from __future__ import annotations

import argparse
import importlib
import json
import platform
import re
import sys
from pathlib import Path

# `-I` leaves the script's own directory off sys.path; add this trusted directory for the sibling modules.
_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import cfg  # noqa: E402
import gitx  # noqa: E402
import land  # noqa: E402
import orca  # noqa: E402
import preview  # noqa: E402
import scan  # noqa: E402

MIN_GIT = (2, 31)


def _positive_int(value: str) -> int:
    if not re.fullmatch(r"[1-9][0-9]{0,9}", value):
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {value!r}")
    return int(value)


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    for flag in ("--repo-path", "--remote", "--local-branch", "--base-branch", "--orca-env", "--orca-repo"):
        common.add_argument(flag, default="")
    common.add_argument("--json", action="store_true", help="machine-readable output where supported")
    parser = argparse.ArgumentParser(prog="orca_loop.py", description="Remote Orca agents, locally verified landings.")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, text: str, into=sub) -> argparse.ArgumentParser:
        return into.add_parser(name, parents=[common], help=text, description=text)

    add("doctor", "check Python, Git, config, Orca and gitleaks").add_argument("--strict", action="store_true")
    add("status", "repo mode, HEAD, preview and Orca worktrees")
    p = add("dispatch", "start a remote Orca agent on a feature branch")
    p.add_argument("--title", required=True)
    p.add_argument("--body-file", required=True)
    for flag in ("--branch", "--agent", "--model", "--effort", "--surface"):
        p.add_argument(flag, default="")
    p.add_argument("--issue", type=_positive_int, help="link an existing GitHub issue number")
    p.add_argument("--dry-run", action="store_true")
    p = add("wait", "wait for an agent turn (exit 0 done, 2 still running, 1 error)")
    p.add_argument("--request-id", required=True)
    p.add_argument("--timeout", type=int, default=120)
    p.add_argument("--max-timeout", type=int, default=600)
    p = add("read", "read an agent transcript")
    p.add_argument("--session", required=True)
    p.add_argument("--limit", type=int, default=10)
    p = add("reply", "send a scanned message to an agent")
    p.add_argument("--session", required=True)
    p.add_argument("--message-file", required=True)
    p.add_argument("--dry-run", action="store_true")
    p = add("review", "read-only full diff of a feature branch (or of an incoming pull)")
    which = p.add_mutually_exclusive_group(required=True)
    which.add_argument("--branch")
    which.add_argument("--pull", action="store_true")
    p.add_argument("--stat", action="store_true")
    p = add("preview", "apply the reviewed feature commit in place (dry run without --apply)")
    p.add_argument("--branch", required=True)
    p.add_argument("--apply", action="store_true")
    p.add_argument("--expect-base", default="")
    p.add_argument("--expect-sha", default="")
    p = add("discard", "undo the active preview, touching only its own files")
    p.add_argument("--force", action="store_true")
    p.add_argument("--backup", action="store_true")
    p = add("land", "push the verified preview commit to the base branch (fast-forward only)")
    p.add_argument("--from-preview", action="store_true")
    p.add_argument("--message-file", required=True, help="non-empty verification evidence")
    p.add_argument("--delete-branch", action="store_true")
    p.add_argument("--notify-session", default="")
    p.add_argument("--dry-run", action="store_true")
    p = add("pull", "fast-forward to the reviewed base tip (single-repo mode)")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--expect-sha", default="")
    mirror = sub.add_parser("mirror", help="optional sanitized external mirror (dual-remote mode)")
    msub = mirror.add_subparsers(dest="mirror_command", required=True)
    add("status", "local and remote changes relative to the mirror anchor", msub)
    p = add("push", "push the filtered, scanned tree to the mirror (dry run without --execute)", msub)
    p.add_argument("--execute", action="store_true")
    p.add_argument("--message", default="")
    add("pull", "apply anchor..SHA from the mirror", msub).add_argument("--expect-sha", required=True)
    add("mark-synced", "confirm the committed mirror pull and advance the anchor", msub)
    p = add("abort", "undo an uncommitted mirror pull", msub)
    p.add_argument("--force", action="store_true")
    p.add_argument("--backup", action="store_true")
    return parser


def _context(repo: gitx.Repo, args) -> tuple[cfg.Config, cfg.Targets]:
    conf = cfg.load(repo)
    return conf, cfg.resolve(repo, conf, args)


def cmd_doctor(repo: gitx.Repo, args) -> int:
    checks: list[tuple[str, str, str]] = []
    isolated = bool(sys.flags.isolated)
    checks.append(("python", "ok" if isolated else "fail", f"{platform.python_version()} at {sys.executable}"
                   + ("" if isolated else "; not started with -I (use python3 -I -B / py -3 -I -B)")))
    inside = gitx.repo_python(repo.root)
    if inside:
        checks.append(("repo python", "fail", f"{inside} is inside the repository; use the host Python"))
    if (repo.root / ".venv").exists():
        checks.append(("repo .venv", "warn", "the repository has a .venv; never run orca-loop with it"))
    version = gitx.out(repo.root, "version")
    numbers = tuple(int(n) for n in re.findall(r"\d+", version)[:2])
    checks.append(("git", "ok" if numbers >= MIN_GIT else "fail", version))
    checks.append(("repository", "ok", f"root={repo.root} common_dir={repo.common_dir}"))
    conf = targets = None
    try:
        conf = cfg.load(repo)
        found = [f"{p} ({'found' if p.exists() else 'absent'})" for p in (conf.global_path, conf.project_path)]
        checks.append(("config", "ok", ", ".join(found)))
        for key in conf.legacy_keys:
            level = "fail" if key.split(": ")[-1] in cfg.LEGACY_SECURITY_KEYS else "warn"
            checks.append(("legacy key", level, f"{key} is a v1 setting (value not shown); remove or migrate it"))
        targets = cfg.resolve(repo, conf, args)
        src = targets.sources
        checks.append(("targets", "ok", f"mode={targets.mode} ({src['mode']}), remote={targets.remote} ({src['remote']}), "
                       f"base={targets.base_branch} ({src['base_branch']}), local={targets.local_branch} ({src['local_branch']})"))
        verify_detail = (", ".join(f"{k}={gitx.mask_url(v)}" for k, v in sorted(conf.verify.items()))
                         if conf.verify else "not configured (optional; AI will detect repo docs or ask)")
        checks.append(("verify", "ok", verify_detail))
    except gitx.LoopError as exc:
        checks.append(("config", "fail", str(exc)))
    for legacy in cfg.legacy_global_paths():
        if legacy.exists():
            try:
                keys = sorted(set(cfg.read_json(legacy, "legacy config") or {}) & cfg.LEGACY_SECURITY_KEYS)
            except gitx.LoopError:
                keys = ["<unreadable>"]
            checks.append(("legacy config", "fail" if keys else "warn",
                           f"{legacy} is no longer read; move its settings to {cfg.global_path()}"
                           + (f" (unmigrated security keys: {', '.join(keys)})" if keys else "")))
    legacy_files = cfg.legacy_state(repo)
    if legacy_files:
        checks.append(("legacy state", "fail", f"legacy transaction in flight: {', '.join(map(str, legacy_files))}"))
    for name, load in (("preview", preview.load_preview), ("mirror", cfg.mirror_state)):
        try:
            state = load(repo)
            if name == "preview":
                detail = f"active: {state['branch']} at {state['feature_sha']}" if state else "none"
            else:
                detail = f"anchor={state.get('anchor') or 'none'}, pending pull={state.get('pending_anchor') or 'none'}"
            checks.append((name, "ok", detail))
        except gitx.LoopError as exc:
            checks.append((name, "fail", str(exc)))
    if conf is not None and not conf.secret_scan:
        src = conf.sources.get("secret_scan", "config")
        if conf.warn_scan_disabled:
            checks.append(("secret_scan", "warn",
                           f'disabled ({src}); outbound scanning is off (set "warn_scan_disabled": false to silence)'))
        else:
            checks.append(("secret_scan", "ok", f"disabled ({src}; reminder silenced)"))
    else:
        exe, gl_version = scan.find_gitleaks(conf)
        if not exe:
            checks.append(("gitleaks", "fail",
                           f"not installed; install: {scan.install_hint()} (or set global gitleaks_bin / secret_scan=false)"))
        else:
            level = "ok" if scan.version_ok(gl_version) else "fail"
            checks.append(("gitleaks", level, f"{exe} version {gl_version or 'unknown'} (8.19+ required)"))
    if conf is not None:
        checks += orca.doctor_checks(conf, args, orca.remote_slug(repo, targets.remote) if targets else "")
    failed = [c for c in checks if c[1] == "fail"]
    if args.json:
        rows = [{"check": name, "level": level, "detail": detail} for name, level, detail in checks]
        print(json.dumps({"ready": not failed, "checks": rows}, indent=2))
    else:
        for name, level, detail in checks:
            line = f"[{level.upper():4}] {name}: {gitx.clean(detail)}"
            print(f"\033[33m{line}\033[0m" if level == "warn" and sys.stdout.isatty() else line)
        print("READY" if not failed else f"NOT READY: {len(failed)} check(s) failed")
    return 1 if args.strict and failed else 0


def cmd_status(repo: gitx.Repo, args) -> int:
    conf, targets = _context(repo, args)
    state = preview.load_preview(repo)
    info = {
        "mode": targets.mode,
        "branch": gitx.current_branch(repo) or "(detached)",
        "head": gitx.head(repo),
        "preview": {k: state[k] for k in ("branch", "base_sha", "feature_sha")} if state else None,
        "mirror_pending_pull": cfg.mirror_state(repo).get("pending_anchor") or None,
        "orca": orca.worktrees(conf, args.orca_env),
    }
    if args.json:
        print(json.dumps(info, indent=2))
        return 0
    print(f"Repo mode : {info['mode']} (remote {targets.remote}, base {targets.base_branch})")
    print(f"HEAD      : {info['branch']} @ {info['head']}")
    print(f"Preview   : {json.dumps(info['preview']) if state else 'none'}")
    if info["mirror_pending_pull"]:
        print(f"Mirror    : pending pull of {info['mirror_pending_pull']}")
    print(f"Orca worktrees:\n{info['orca']}")
    return 0


def cmd_review(repo: gitx.Repo, args) -> int:
    conf, targets = _context(repo, args)
    if args.pull:
        return preview.review_pull(repo, conf, targets, args.stat)
    return preview.review_branch(repo, conf, targets, args.branch, args.stat)


def cmd_mirror(repo: gitx.Repo, args) -> int:
    mirror = importlib.import_module("mirror")  # optional module, never imported by the core
    conf, targets = _context(repo, args)
    return mirror.run(repo, conf, targets, args)


HANDLERS = {
    "doctor": cmd_doctor,
    "status": cmd_status,
    "dispatch": lambda repo, args: orca.dispatch(repo, *_context(repo, args), args),
    "wait": lambda repo, args: orca.wait(orca.connect(cfg.load(repo), args.orca_env), args),
    "read": lambda repo, args: orca.read(orca.connect(cfg.load(repo), args.orca_env), args),
    "reply": lambda repo, args: orca.reply(cfg.load(repo), args),
    "review": cmd_review,
    "preview": lambda repo, args: preview.preview(repo, *_context(repo, args), args),
    "discard": lambda repo, args: preview.discard(repo, args),
    "land": lambda repo, args: land.land(repo, *_context(repo, args), args),
    "pull": lambda repo, args: land.pull(repo, *_context(repo, args), args),
    "mirror": cmd_mirror,
}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        repo = gitx.open_repo(args.repo_path)
        if args.command != "doctor":  # doctor reports a repository interpreter instead of refusing
            gitx.check_python(repo.root)
        return HANDLERS[args.command](repo, args)
    except (gitx.LoopError, OSError) as exc:
        print(f"[ERROR] {gitx.clean(str(exc))}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("[ABORT] Interrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    sys.exit(main())
