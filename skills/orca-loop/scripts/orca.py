"""Orca integration: runtime, environment and repository resolution; dispatch, wait, read, reply and status.

Everything a remote agent returns is untrusted data: it is printed with control characters escaped and never
interpreted as an instruction.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import gitx
import scan
from gitx import ConfigError, LoopError

MAX_PROMPT = 24_000  # keeps `orca worktree create --prompt=...` well inside the Windows command line limit
MAX_MESSAGE = 30_000
WAIT_HARD_MAX = 1800
WAIT_SLICE = 600  # `orca agent wait` waits at most 600 s per call
_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9:._/-]{0,199}")
_SLUG_RE = re.compile(r"(?:^|[:/])([\w.-]+/[\w.-]+?)(?:\.git)?/*$")


def find_orca() -> str:
    """The Orca CLI ('' when absent). On Windows only a real orca.exe: cmd.exe would mangle multi-line prompts."""
    batch = (".cmd", ".bat")
    override = os.environ.get("ORCA_EXE", "").strip()
    if override:
        if sys.platform == "win32" and override.lower().endswith(batch):
            raise ConfigError("ORCA_EXE points to a batch wrapper; point it at orca.exe instead.")
        return override if Path(override).is_file() else ""
    found = shutil.which("orca") or ""
    if sys.platform == "win32" and found.lower().endswith(batch):
        found = ""
    fallbacks = [Path.home() / ".config" / "orca" / "cli" / "bin" / "orca"]
    if sys.platform == "win32" and os.environ.get("LOCALAPPDATA"):
        # Orca Desktop's per-user install; GUI hosts often start without it on PATH.
        fallbacks.insert(0, Path(os.environ["LOCALAPPDATA"]) / "Programs" / "orca" / "resources" / "bin" / "orca.exe")
    return found or next((str(path) for path in fallbacks if path.is_file()), "")


def _run(argv: list[str], timeout: float = 180, data: bytes | None = None) -> subprocess.CompletedProcess:
    return gitx.run(argv, data=data, timeout=timeout)


def call(exe: str, *args: str, timeout: float = 180, data: bytes | None = None) -> tuple[int, dict | None, str]:
    """Run `orca <args> --json`: (exit code, JSON envelope or None, stderr). `ok: false` counts as exit 1."""
    proc = _run([exe, *args, "--json"], timeout, data=data)
    try:
        envelope = json.loads(gitx.text(proc.stdout))
    except ValueError:
        envelope = None
    envelope = envelope if isinstance(envelope, dict) else None
    code = proc.returncode
    if code == 0 and (envelope is None or envelope.get("ok") is False):
        code = 1
    return code, envelope, gitx.text(proc.stderr)


def error_text(envelope: dict | None, stderr: str) -> str:
    error = (envelope or {}).get("error")
    if isinstance(error, dict):
        error = error.get("message") or error.get("code")
    return gitx.clean(gitx.mask_url(str(error or stderr or "no details").strip()))[-600:]


def find_key(obj, key: str) -> str:
    """First non-empty `key` anywhere in a JSON document (Orca versions nest receipts differently)."""
    if isinstance(obj, dict):
        value = obj.get(key)
        if isinstance(value, (str, int)) and str(value).strip():
            return str(value).strip()
        obj = list(obj.values())
    if isinstance(obj, list):
        for item in obj:
            found = find_key(item, key)
            if found:
                return found
    return ""


def _obj(value) -> dict:
    return value if isinstance(value, dict) else {}


def token(value: str, flag: str) -> str:
    if not _TOKEN_RE.fullmatch(value or ""):
        raise ConfigError(f"{flag} has an unexpected format: {gitx.clean(value or '<empty>')!r}.")
    return value


def slug_of(text: str) -> str:
    """`owner/repo` of a URL or path, lower-case ('' when it has no such shape); accepts Windows paths."""
    match = _SLUG_RE.search(str(text).strip().replace("\\", "/"))
    return match.group(1).lower() if match else ""


def remote_slug(repo: gitx.Repo, remote: str) -> str:
    return slug_of(gitx.out(repo.root, "remote", "get-url", remote, check=False))


@dataclass
class Orca:
    exe: str
    env: str
    env_source: str
    repo: str = ""
    repo_source: str = ""


def connect(conf, cli_env: str = "", cli_repo: str = "", slug: str | None = None) -> Orca:
    """Runtime ready, exactly one environment and (when `slug` is given) exactly one repository."""
    exe = find_orca()
    if not exe:
        raise LoopError("Orca CLI not found. Install and sign in to Orca, or set ORCA_EXE.")
    code, status, err = call(exe, "status")
    runtime = _obj(_obj(_obj(status).get("result")).get("runtime"))
    if code != 0 or runtime.get("reachable") is False:
        raise LoopError(f"Orca runtime is not ready (`orca status`): {error_text(status, err)}. Start Orca and sign in.")
    target = Orca(exe, *_pick_env(exe, conf, cli_env))
    if slug is not None:
        target.repo, target.repo_source = _pick_repo(target, conf, cli_repo, slug)
    return target


def _listing(exe: str, args: tuple[str, ...], key: str) -> list[dict]:
    code, envelope, err = call(exe, *args)
    if code != 0:
        raise LoopError(f"`orca {' '.join(args)}` failed: {error_text(envelope, err)}")
    return [item for item in _obj(_obj(envelope).get("result")).get(key) or [] if isinstance(item, dict)]


def _pick_env(exe: str, conf, cli: str) -> tuple[str, str]:
    envs = _listing(exe, ("environment", "list"), "environments")
    wanted, source = (cli, "cli") if cli else (conf.get("orca_env"), conf.sources.get("orca_env", ""))
    if wanted:
        matches = [e for e in envs if wanted in (str(e.get("name") or ""), str(e.get("id") or ""))]
    else:
        matches, source = envs, "sole paired environment"
    if len(matches) != 1:
        names = ", ".join(str(e.get("name") or e.get("id")) for e in envs) or "none"
        what = f"'{wanted}' matches {len(matches)}" if wanted else f"{len(envs)} are paired"
        raise LoopError(f"No unique Orca environment ({what}; available: {names}). Pass --orca-env or set 'orca_env'.")
    return wanted or str(matches[0].get("name") or matches[0].get("id")), source


def _repo_slugs(record: dict) -> set[str]:
    identity = _obj(record.get("gitRemoteIdentity"))
    texts = (identity.get("remoteUrl"), identity.get("canonicalKey"), _obj(record.get("repoIcon")).get("label"))
    return {slug for text in texts if text and (slug := slug_of(text))}


def _selector_matches(selector: str, record: dict) -> bool:
    kind, sep, value = selector.partition(":")
    keys = {"id": ("id",), "name": ("displayName",), "path": ("path",)}.get(kind) if sep else None
    if keys is None:
        keys, value = ("id", "displayName", "path"), selector
    return any(str(record.get(key) or "") == value for key in keys)


def _pick_repo(target: Orca, conf, cli: str, slug: str) -> tuple[str, str]:
    repos = _listing(target.exe, ("repo", "list", "--environment", target.env), "repos")
    wanted, source = (cli, "cli") if cli else (conf.get("orca_repo"), conf.sources.get("orca_repo", ""))
    if wanted:
        matches = [r for r in repos if _selector_matches(wanted, r)]
    else:
        matches, source = [r for r in repos if slug and slug in _repo_slugs(r)], f"remote is {slug or '<no owner/repo>'}"
    if len(matches) != 1:
        names = ", ".join(str(r.get("displayName") or r.get("id")) for r in repos) or "none"
        raise LoopError(
            f"No unique Orca repository on '{target.env}' ({wanted or source}: {len(matches)} match(es); "
            f"available: {names}). Pass --orca-repo id:<id> or set 'orca_repo'."
        )
    record = matches[0]
    return wanted or (f"id:{record['id']}" if record.get("id") else f"name:{record.get('displayName')}"), source


def build_prompt(title: str, body: str, base: str, test_cmd: str, extra: str) -> str:
    tests = f"并在远程环境跑通离线检查：`{test_cmd}`" if test_cmd else "并在远程环境跑通不依赖本地内网的静态检查与离线单测"
    lines = [
        f"任务：{title}",
        "",
        "--- 需求描述与验收标准（已脱敏） ---",
        body,
        "---",
        "",
        "工作约定：",
        f"1. 基于最新的 `{base}` 开展工作，只在当前工作区的特性分支上提交并推送；若 `{base}` 前进，请 rebase 到最新 `{base}` 后再推送。",
        "2. 开工前先阅读仓库内的 AGENTS.md 等项目约定并遵守。",
        f"3. 补齐或更新对应测试，{tests}。",
        f"4. 严禁合并、推送或改写 `{base}` 分支，严禁关闭 Issue 或 PR：本地 Verifier 会审查完整 Diff、在真实环境验证后自行落地。",
        "5. 完成后输出交付摘要：改动文件清单、实现概述、测试证据、特性分支名与完整 HEAD commit SHA、建议本地复测的重点。",
    ]
    if extra:
        lines += ["", "补充约定：", extra]
    return "\n".join(lines)


def read_text_file(path: str, flag: str) -> str:
    try:
        content = Path(path).read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"Cannot read {flag} '{path}': {exc}") from None
    if not content:
        raise ConfigError(f"{flag} '{path}' is empty.")
    return content


def dispatch(repo: gitx.Repo, conf, targets, args) -> int:
    title = (args.title or "").strip()
    if not title or "\n" in title or len(title) > 200:
        raise ConfigError("--title must be one non-empty line of at most 200 characters.")
    body = read_text_file(args.body_file, "--body-file")
    branch = gitx.branch_name(args.branch, "--branch") if args.branch else ""
    agent = token(args.agent or conf.get("agent") or "claude", "--agent")
    model = token(args.model or conf.get("model"), "--model") if (args.model or conf.get("model")) else ""
    effort = token(args.effort or conf.get("effort"), "--effort") if (args.effort or conf.get("effort")) else ""
    surface = token(args.surface, "--surface") if getattr(args, "surface", "") else ("terminal" if agent == "antigravity" else "chat")
    if surface not in ("chat", "terminal"):
        raise ConfigError(f"--surface must be 'chat' or 'terminal', got {surface!r}.")
    if effort and not model:
        raise ConfigError("--effort needs --model (Orca rejects a reasoning effort without an explicit model).")
    target = connect(conf, args.orca_env, args.orca_repo, remote_slug(repo, targets.remote))
    base = targets.base_branch
    if not gitx.ls_remote(repo, targets.remote, base):
        raise ConfigError(f"Base branch '{base}' does not exist on remote '{targets.remote}'. Nothing was created.")
    prompt = build_prompt(title, body, base, conf.get("remote_test_cmd"), conf.get("dispatch_extra_instructions"))
    if len(prompt) > MAX_PROMPT:
        raise ConfigError(f"The prompt has {len(prompt)} characters (limit {MAX_PROMPT}). Shorten the body.")
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:28].strip("-") or "task"
    name = branch or f"orca-loop-{slug}-{datetime.now():%m%d%H%M}"
    scan.check_text("\n".join((title, prompt, name)), "dispatch", conf)
    argv = [
        "worktree", "create", "--environment", target.env, "--repo", target.repo, "--base-branch", base,
        "--name", name, "--agent", agent, "--surface", surface, f"--prompt={prompt}", "--no-parent",
    ]
    for flag, value in (("--branch", branch), ("--issue", str(args.issue or "")), ("--model", model), ("--effort", effort)):
        if value:
            argv += [flag, value]
    if args.dry_run:
        print(f"[DRY-RUN] Would create worktree '{name}' on '{target.env}' ({target.repo}, base {base}) with agent "
              f"'{agent}' ({surface}); prompt {len(prompt)} chars, scan passed. Nothing was created.")
        return 0
    code, result, err = call(target.exe, *argv, timeout=600)
    if code != 0:
        operation = find_key(result, "operationId")
        hint = (f" operationId={operation}: check `orca worktree ps --environment {target.env}` first and retry only "
                f"the identical orca command with `--retry-launch {operation}`." if operation else
                f" Check `orca worktree ps --environment {target.env}` before anything else.")
        raise LoopError(f"orca worktree create failed: {error_text(result, err)}. Do NOT relaunch blindly.{hint}")
    return _report_launch(result, target, args.json, surface)


def _report_launch(result: dict | None, target: Orca, as_json: bool, surface: str = "chat") -> int:
    res = _obj(_obj(result).get("result"))
    launch = _obj(res.get("launch"))
    outcome = _obj(launch.get("outcome"))
    handle = str(outcome.get("handle") or res.get("agentTerminalHandle") or "")
    kind = str(outcome.get("kind") or ("terminal" if res.get("agentTerminalHandle") else ""))
    if kind == "terminal" and surface != "terminal":
        detail = gitx.clean(str(_obj(launch.get("receipt")).get("detail") or "no detail"))
        raise LoopError(
            f"Orca started a terminal agent instead of a chat (handle={gitx.clean(handle)}; {detail}). "
            "Pass --surface terminal or relaunch with a chat-capable --agent."
        )
    session = str(outcome.get("sessionId") or (handle if (handle.startswith("orca_session_id:") or kind == "terminal") else ""))
    if not session:
        raise LoopError(f"Orca reported no session ID. Find it with `orca worktree ps --environment {target.env}`; do not relaunch.")
    branch = str(_obj(res.get("worktree")).get("branch") or "").removeprefix("refs/heads/")
    request = find_key(launch.get("receipt") or res, "requestId")
    if as_json:
        print(json.dumps({"session_id": session, "terminal_handle": handle if kind == "terminal" else "", "surface": kind or surface, "branch": branch, "request_id": request}))
        return 0
    print(f"SESSION_ID={gitx.clean(session)}")
    if kind == "terminal" and handle:
        print(f"TERMINAL_HANDLE={gitx.clean(handle)}")
    print(f"BRANCH={gitx.clean(branch) or '<not reported: check status>'}")
    if request:
        print(f"REQUEST_ID={gitx.clean(request)}")
        print(f"[NEXT] {gitx.command('wait', '--request-id', request)}")
    return 0


def wait(target: Orca, args) -> int:
    """Bounded `orca agent wait`: exit 0 done, 2 still running, 1 error."""
    request = token(args.request_id, "--request-id")
    cap = max(1, min(args.max_timeout, WAIT_HARD_MAX))
    budget = max(1, min(args.timeout, cap))
    if budget != args.timeout:
        print(f"[wait] --timeout clamped to {budget}s (max {cap}s).", file=sys.stderr)
    deadline = time.monotonic() + budget
    while True:
        chunk = max(1, min(WAIT_SLICE, round(deadline - time.monotonic())))
        code, result, err = call(target.exe, "agent", "wait", request, "--environment", target.env,
                                 "--timeout", str(chunk), timeout=chunk + 60)
        if code != 2 or deadline - time.monotonic() < 1:
            break
    code = code if code in (0, 2) else 1
    status = find_key(_obj(result).get("result"), "status") or {0: "done", 2: "timed_out"}.get(code, "error")
    if args.json:
        print(json.dumps(result or {"ok": False, "error": error_text(None, err)}))
    else:
        print(f"WAIT_STATUS={gitx.clean(status)}")
    if code == 1:
        print(f"[ERROR] orca agent wait: {error_text(result, err)}", file=sys.stderr)
    elif code == 2 and not args.json:
        print(f"[NEXT] Still running after {budget}s; wait again later.")
    return code


def read(target: Orca, args) -> int:
    session = token(args.session, "--session")
    if session.startswith("term_"):
        code, result, err = call(target.exe, "terminal", "read", "--environment", target.env, "--terminal", session)
        if code != 0:
            raise LoopError(f"orca terminal read failed: {error_text(result, err)}")
        if args.json:
            print(json.dumps(result, indent=2))
            return 0
        res = _obj(_obj(result).get("result"))
        out = res.get("output") or res.get("content") or ""
        if isinstance(out, list):
            out = "\n".join(str(line) for line in out)
        if out:
            print(gitx.clean(str(out)))
        print("STATE=unknown")
        print("[NOTE] Terminal output has no turn state: verify completion from the pushed branch or `status`.")
        return 0
    limit = max(1, min(args.limit, 100))
    read_args = ("agent", "read", "--environment", target.env, f"--id={session}", "--limit", str(limit))
    code, result, err = call(target.exe, *read_args)
    if code != 0:
        raise LoopError(f"orca agent read failed: {error_text(result, err)}")
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    res = _obj(_obj(result).get("result"))
    for entry in (e for e in res.get("entries") or [] if isinstance(e, dict)):
        if entry.get("kind") == "message":
            print(f"[{gitx.clean(str(entry.get('role') or '?'))}] {gitx.clean(str(entry.get('text') or ''))}")
        else:
            print(gitx.clean(f"[{entry.get('kind')} {entry.get('name') or ''}: {entry.get('state') or '?'}]"))
    state = str(res.get("state") or "")
    print(f"STATE={gitx.clean(state) or 'unknown'}")
    if not state:
        print("[NOTE] No turn state recorded: this is unknown, NOT proof that the agent finished.")
    elif state == "working":
        print("[NOTE] The latest turn is still running; its reply may be incomplete. Use `wait` first.")
    return 0


def reply(conf, args) -> int:
    session = token(args.session, "--session")
    message = read_text_file(args.message_file, "--message-file")
    if len(message) > MAX_MESSAGE:
        raise ConfigError(f"The message has {len(message)} characters (limit {MAX_MESSAGE}). Shorten it.")
    scan.check_text(message, "reply", conf)
    if args.dry_run:
        print(f"[DRY-RUN] Would send {len(message)} chars to {gitx.clean(session)}; scan passed. Nothing was sent.")
        return 0
    request = send(connect(conf, args.orca_env), session, message)
    if args.json:
        print(json.dumps({"session_id": session, "request_id": request}))
    elif request:
        print(f"REQUEST_ID={gitx.clean(request)}")
        print(f"[NEXT] {gitx.command('wait', '--request-id', request)}")
    else:
        print(f"[OK] Delivered to {gitx.clean(session)} (no waitable requestId; check progress with `read` / `status`).")
    return 0


def _send_terminal(target: Orca, recipient: str, text: str) -> str:
    """Deliver scanned text to a terminal agent via `orca orchestration send --body-file -` (stdin avoids CLI limits)."""
    handle = recipient
    if not handle.startswith("term_"):
        sc, sres, _ = call(target.exe, "agent", "show", "--environment", target.env, f"--id={recipient}")
        if sc == 0:
            found = find_key(sres, "address") or find_key(sres, "terminalHandle") or find_key(sres, "handle")
            if found.startswith("term_"):
                handle = found
    on_args = ("--on", target.env) if target.env != "local" else ()
    code, result, err = call(
        target.exe, "orchestration", "send", *on_args, "--to", handle,
        "--type", "handoff", "--subject", "orca-loop reply", "--body-file", "-",
        data=text.encode("utf-8"),
    )
    if code != 0:
        raise LoopError(f"orca orchestration send failed: {error_text(result, err)}")
    return find_key(result, "requestId")


def send(target: Orca, session: str, text: str) -> str:
    """Send already-scanned text to a chat or terminal session; returns Orca's request/message ID ('' when none)."""
    if session.startswith("term_"):
        return _send_terminal(target, session, text)
    code, result, err = call(target.exe, "agent", "send", "--environment", target.env, f"--id={session}", f"--text={text}")
    if code != 0:
        detail = error_text(result, err)
        if "terminal" in detail.lower():
            return _send_terminal(target, session, text)
        raise LoopError(f"orca agent send failed: {detail}")
    return find_key(result, "requestId")


def worktrees(conf, cli_env: str) -> str:
    """Remote worktrees and agents as Orca prints them, or a clear [QUERY FAILED] marker."""
    try:
        target = connect(conf, cli_env)
        proc = _run([target.exe, "worktree", "ps", "--environment", target.env, "--limit", "15"])
    except LoopError as exc:
        return f"[QUERY FAILED] {exc}"
    output = gitx.clean(gitx.text(proc.stdout or proc.stderr).strip())
    if proc.returncode != 0:
        return f"[QUERY FAILED] orca worktree ps exited {proc.returncode} (state unknown, not empty): {output}"
    return output or "(no worktrees)"


def doctor_checks(conf, args, slug: str) -> list[tuple[str, str, str]]:
    exe = find_orca()
    if not exe:
        return [("orca", "fail", "Orca CLI not found; install and sign in to Orca, or set ORCA_EXE")]
    try:
        target = connect(conf, args.orca_env, args.orca_repo, slug)
    except LoopError as exc:
        return [("orca", "fail", f"{exe}: {exc}")]
    detail = f"{exe}; env={target.env} ({target.env_source}); repo={target.repo} ({target.repo_source})"
    return [("orca", "ok", detail)]
