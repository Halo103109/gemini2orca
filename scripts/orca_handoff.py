#!/usr/bin/env python3
"""Gemini2Orca: Cross-platform sanitized local-to-remote Orca handoff CLI.

Pure Python 3 standard library only (Windows / macOS / Linux).
Run via trusted host Python:
  Windows    : py -3 -I <plugin>/scripts/orca_handoff.py <command> ...
  macOS/Linux: python3 -I <plugin>/scripts/orca_handoff.py <command> ...
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import secrets
import shlex
import subprocess
import sys
import tempfile
import time
from datetime import datetime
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
    SyncTargets,
    configure_stdio_utf8,
    ensure_trusted_python,
    get_current_branch,
    is_python_isolated,
    is_repo_python_override_enabled,
    load_config,
    ls_remote_branch,
    parse_github_slug,
    read_preview_state,
    resolve_full_sha,
    resolve_gh_exe,
    resolve_orca_exe,
    resolve_repo_context,
    resolve_sync_targets,
    run_cmd,
    run_git,
    safe_display,
    safe_json_dumps,
    strip_url_credentials,
    validate_branch_name,
    validate_cli_value,
    validate_issue_number,
    validate_safe_token,
    validate_session_id,
)
from sanitize import (  # noqa: E402
    assert_sanitized_text,
    compile_path_patterns,
    gitleaks_status,
    is_blocked_path,
    load_allowlist,
    redact_for_display,
    redact_json_strings,
    scan_text,
)

MAX_OUTBOUND_TEXT_LEN = 30_000

# `orca_handoff.py wait`: default and ceiling of the caller's budget, and Orca's own per-call maximum.
WAIT_DEFAULT_TIMEOUT = 120
WAIT_DEFAULT_MAX_TIMEOUT = 600
WAIT_HARD_MAX_TIMEOUT = 1800
ORCA_WAIT_CALL_MAX = 600
ORCA_WAIT_TIMED_OUT_EXIT = 2

# Room kept on the Windows command line (32 767 UTF-16 units, minus safety) for the final Issue URL/number.
WINDOWS_COMMAND_LINE_BUDGET = 32_000
_ISSUE_NUMBER_RESERVE = "9" * 10

OUTBOX_DIR_NAME = "gemini2orca-outbox"
_REQUEST_ID_RE = r"[A-Za-z0-9][A-Za-z0-9:._-]{3,127}"


def _pick_first(*values: str | None) -> str:
    for v in values:
        if v is not None and str(v).strip():
            return str(v).strip()
    return ""


def _read_text_input(inline: str, file_path: str, use_stdin: bool, label: str) -> str:
    sources = sum(1 for flag in (bool(inline), bool(file_path), bool(use_stdin)) if flag)
    if sources > 1:
        raise ConfigError(f"Specify only one of inline {label}, {label}-file, or --stdin.")
    if file_path:
        p = Path(file_path)
        if not p.is_file():
            raise ConfigError(f"{label} file not found: {p}")
        return p.read_text(encoding="utf-8-sig")
    if use_stdin:
        # Decode explicitly: the console code page on Windows is usually not UTF-8.
        buffer = getattr(sys.stdin, "buffer", None)
        return buffer.read().decode("utf-8-sig") if buffer is not None else sys.stdin.read()
    return inline or ""


def _parse_timestamp_sort_key(value: Any) -> float:
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return 0.0
        try:
            return float(s)
        except ValueError:
            pass
        try:
            iso = s[:-1] + "+00:00" if s.endswith("Z") else s
            return datetime.fromisoformat(iso).timestamp()
        except ValueError:
            return 0.0
    return 0.0


def _parse_json(text: str) -> Any:
    """Parsed JSON, or None when `text` is not a JSON document."""
    if not text or not text.strip():
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _envelope_failed(res: Any, parsed: Any) -> bool:
    """A command failed if it exited non-zero or its JSON envelope says `ok: false` (even with exit 0)."""
    return res.returncode != 0 or (isinstance(parsed, dict) and parsed.get("ok") is False)


def _envelope_error(parsed: Any) -> str:
    error = parsed.get("error") if isinstance(parsed, dict) else None
    if isinstance(error, dict):
        return redact_for_display(str(error.get("message") or error.get("code") or ""))
    return redact_for_display(str(error or ""))


def _invoke_orca_json(orca_exe: str | None, args: list[str]) -> dict[str, Any] | None:
    """Return Orca's JSON envelope (including `ok: false` errors), or None when there is none."""
    if not orca_exe:
        return None
    res = run_cmd([orca_exe, *args], check=False)
    parsed = _parse_json(res.stdout)
    if not isinstance(parsed, dict) or (res.returncode != 0 and parsed.get("ok")):
        return None
    return parsed


def _runtime_reachable(envelope: dict[str, Any] | None) -> bool:
    """`orca status --json` answered ok and does not report `result.runtime.reachable: false`."""
    if not envelope or envelope.get("ok") is not True:
        return False
    result = envelope.get("result")
    runtime = result.get("runtime") if isinstance(result, dict) else None
    return not (isinstance(runtime, dict) and runtime.get("reachable") is False)


def _gh_env() -> dict[str, str]:
    """gh always talks to github.com: GH_HOST/GH_ENTERPRISE_TOKEN in the environment cannot redirect it."""
    env = {k: v for k, v in os.environ.items() if k.upper() not in ("GH_HOST", "GH_REPO")}
    env.update(GH_HOST="github.com", GH_PROMPT_DISABLED="1", GIT_TERMINAL_PROMPT="0")
    env.setdefault("LC_ALL", "C.UTF-8")
    return env


def _run_gh(gh_exe: str, args: list[str], *, check: bool = False) -> Any:
    return run_cmd([gh_exe, *args], check=check, env=_gh_env())


def _is_gh_logged_in(gh_exe: str | None) -> bool:
    """Check only the active github.com account; other hosts or stale accounts must not matter."""
    if not gh_exe:
        return False
    host = ["--hostname", "github.com"]
    res = _run_gh(gh_exe, ["auth", "status", "--active", *host])
    if res.returncode != 0 and "unknown flag" in f"{res.stdout}{res.stderr}".lower():
        res = _run_gh(gh_exe, ["auth", "status", *host])
    return res.returncode == 0


def discover_orca_env(orca_exe: str | None) -> dict[str, Any]:
    resp = _invoke_orca_json(orca_exe, ["environment", "list", "--json"])
    if not resp or not resp.get("ok"):
        return {"name": "", "all": [], "source": "none"}
    result = resp.get("result") or {}
    envs = result.get("environments") or []
    if not isinstance(envs, list) or not envs:
        return {"name": "", "all": [], "source": "none"}
    valid_envs = [e for e in envs if isinstance(e, dict) and e.get("name")]
    if not valid_envs:
        return {"name": "", "all": [], "source": "none"}
    sorted_envs = sorted(valid_envs, key=lambda e: _parse_timestamp_sort_key(e.get("lastUsedAt")), reverse=True)
    chosen = str(sorted_envs[0]["name"])
    names = [str(e["name"]) for e in sorted_envs]
    source = "auto (sole env)" if len(sorted_envs) == 1 else "auto (most recent)"
    return {"name": chosen, "all": names, "source": source}


def _extract_exact_repo_slugs(repo_obj: dict[str, Any]) -> set[str]:
    """Extract normalized exact 'owner/repo' slugs from an Orca repo record (no substring match)."""
    slugs: set[str] = set()
    icon = repo_obj.get("repoIcon") or {}
    if isinstance(icon, dict):
        label = str(icon.get("label") or "").strip().strip("/")
        if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", label):
            slugs.add(label.lower())
    ident = repo_obj.get("gitRemoteIdentity") or {}
    if isinstance(ident, dict):
        remote_url = str(ident.get("remoteUrl") or "").strip()
        parsed = parse_github_slug(remote_url)
        if parsed:
            slugs.add(parsed.lower())
        canon = str(ident.get("canonicalKey") or "").strip().rstrip("/")
        # Canonical key forms like "github:owner/repo", "github.com/owner/repo", or full URL
        parsed_c = parse_github_slug(canon)
        if parsed_c:
            slugs.add(parsed_c.lower())
        else:
            m = re.fullmatch(
                r"(?:[a-z0-9._-]+[:/])?([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?",
                canon,
                re.IGNORECASE,
            )
            if m:
                slugs.add(m.group(1).lower())
    return slugs


def discover_orca_repo(
    orca_exe: str | None,
    env_name: str,
    github_slug: str,
    repo_root: Path,
) -> dict[str, Any]:
    if not orca_exe or not env_name:
        return {"selector": "", "display_name": "", "all": [], "source": "none"}
    resp = _invoke_orca_json(orca_exe, ["repo", "list", "--environment", env_name, "--json"])
    if not resp or not resp.get("ok"):
        return {"selector": "", "display_name": "", "all": [], "source": "none"}
    result = resp.get("result") or {}
    repos = result.get("repos") or []
    if not isinstance(repos, list) or not repos:
        return {"selector": "", "display_name": "", "all": [], "source": "none"}
    valid_repos = [r for r in repos if isinstance(r, dict) and r.get("displayName")]
    all_names = [str(r["displayName"]) for r in valid_repos]
    if not valid_repos:
        return {"selector": "", "display_name": "", "all": [], "source": "none"}

    def _selector(r: dict[str, Any]) -> str:
        rid = str(r.get("id") or "").strip()
        dn = str(r["displayName"]).strip()
        return f"id:{rid}" if rid else f"name:{dn}"

    slug_lower = github_slug.strip().lower()
    short_lower = slug_lower.split("/")[-1] if "/" in slug_lower else ""
    dir_lower = repo_root.name.lower()

    # Pass 1: exact normalized owner/repo match (never substring match!)
    if slug_lower:
        matches = [r for r in valid_repos if slug_lower in _extract_exact_repo_slugs(r)]
        if len(matches) == 1:
            dn = str(matches[0]["displayName"])
            return {"selector": _selector(matches[0]), "display_name": dn, "all": all_names, "source": "auto (exact mirror slug)"}
        if len(matches) > 1:
            return {"selector": "", "display_name": "", "all": all_names, "source": "ambiguous (multiple exact slug matches)"}

    # A repo that positively identifies itself as a different owner/repo is never a fallback candidate.
    candidates = [
        r for r in valid_repos if not slug_lower or not (slugs := _extract_exact_repo_slugs(r)) or slug_lower in slugs
    ]

    # Pass 2: exact displayName match against repo short name or local folder name (must be unique)
    for needle in (short_lower, dir_lower):
        if not needle:
            continue
        matches = [r for r in candidates if str(r["displayName"]).strip().lower() == needle]
        if len(matches) == 1:
            dn = str(matches[0]["displayName"])
            return {"selector": _selector(matches[0]), "display_name": dn, "all": all_names, "source": "auto (exact displayName)"}
        if len(matches) > 1:
            return {"selector": "", "display_name": "", "all": all_names, "source": "ambiguous (multiple displayName matches)"}

    # Pass 3: sole remote repo on environment
    if len(valid_repos) == 1 and candidates:
        dn = str(valid_repos[0]["displayName"])
        return {"selector": _selector(valid_repos[0]), "display_name": dn, "all": all_names, "source": "auto (sole remote repo)"}
    if not candidates:
        return {"selector": "", "display_name": "", "all": all_names, "source": f"no remote repo is '{github_slug}'"}

    return {"selector": "", "display_name": "", "all": all_names, "source": "ambiguous"}


def _selector_matches(selector: str, repo: dict[str, Any]) -> bool:
    kind, sep, value = selector.partition(":")
    keys = {"id": ("id",), "name": ("displayName",), "path": ("path",)}.get(kind) if sep else None
    if keys is None:
        keys, value = ("id", "displayName", "path"), selector
    return any(str(repo.get(k) or "").strip() == value.strip() for k in keys)


def make_slug(raw: str) -> str:
    ascii_part = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")
    if not ascii_part:
        ascii_part = "task"
    if len(ascii_part) > 28:
        ascii_part = ascii_part[:28].strip("-")
    return f"{ascii_part}-{datetime.now().strftime('%m%d%H%M')}"


class HandoffContext:
    def __init__(self, args: argparse.Namespace) -> None:
        self.repo: RepoContext = resolve_repo_context(getattr(args, "repo_path", "") or "")
        ensure_trusted_python(self.repo.repo_root)
        self.cfg: LoadedConfig = load_config(self.repo.git_common_dir)
        self.allowlist = load_allowlist(self.repo.git_common_dir)
        self.orca_exe = resolve_orca_exe()
        self.gh_exe = resolve_gh_exe()

        detected_br = get_current_branch(self.repo.repo_root)
        self.detected_branch = "" if detected_br == "HEAD" else detected_br

        # Same resolution as sync_mirror.py, including <git-common-dir>/github-sync-state.json.
        self.targets: SyncTargets = resolve_sync_targets(
            self.repo,
            self.cfg,
            cli_remote=_pick_first(getattr(args, "mirror_remote", ""), getattr(args, "github_remote", "")),
            cli_local_branch=getattr(args, "local_branch", "") or "",
            cli_base_branch=_pick_first(getattr(args, "mirror_base_branch", ""), getattr(args, "base_branch", "")),
            current_branch=detected_br,
        )
        self.local_branch = self.targets.local_branch
        self.mirror_base_branch = self.targets.mirror_base_branch
        self.mirror = self.targets.mirror
        self.github_repo = _pick_first(
            getattr(args, "github_repo", ""),
            self.cfg.merged.get("github_repo"),
            self.mirror.get("slug", ""),
        )
        if self.github_repo and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]+", self.github_repo):
            raise ConfigError(f"Invalid github_repo: '{safe_display(self.github_repo)}' (expected owner/repo).")

        configured_env = _pick_first(getattr(args, "orca_env", ""), self.cfg.merged.get("orca_env"))
        self.env_explicit = bool(configured_env)
        if configured_env:
            validate_cli_value(configured_env, "orca_env")
            self.env_info = {"name": configured_env, "all": [configured_env], "source": "config/arg"}
        else:
            self.env_info = discover_orca_env(self.orca_exe)
        self.orca_env: str = self.env_info["name"]

        configured_repo = _pick_first(getattr(args, "orca_repo", ""), self.cfg.merged.get("orca_repo"))
        self.repo_explicit = bool(configured_repo)
        if configured_repo:
            validate_cli_value(configured_repo, "orca_repo")
            self.repo_info = {
                "selector": configured_repo,
                "display_name": configured_repo,
                "all": [configured_repo],
                "source": "config/arg",
            }
        else:
            self.repo_info = discover_orca_repo(
                self.orca_exe, self.orca_env, self.github_repo, self.repo.repo_root
            )
        self.orca_repo: str = self.repo_info["selector"]
        self.allow_repo_mismatch = bool(getattr(args, "allow_orca_repo_mismatch", False))

        self.agent = validate_cli_value(
            _pick_first(getattr(args, "agent", ""), self.cfg.merged.get("agent"), "claude"), "agent"
        )
        self.label = validate_cli_value(
            _pick_first(getattr(args, "label", ""), self.cfg.merged.get("label"), "orca-fix"), "label", max_len=50
        )

    def assert_orca_ready(self) -> None:
        if not self.orca_exe:
            raise Gemini2OrcaError("Orca CLI binary not found. Ensure Orca Desktop is installed and logged in.")
        st = _invoke_orca_json(self.orca_exe, ["status", "--json"])
        if not _runtime_reachable(st):
            raise Gemini2OrcaError(
                "Orca runtime did not respond to 'orca status --json' (or reports it unreachable). "
                "Ensure Orca Desktop is running and signed in."
            )
        if not self.orca_env:
            raise Gemini2OrcaError(
                "No paired remote Orca environment discovered. Pair one in Orca Desktop, "
                f"pass --orca-env, or set 'orca_env' in {self.cfg.global_path}."
            )

    def assert_orca_repo_ready(self) -> None:
        if not self.orca_repo:
            avail = ", ".join(self.repo_info.get("all") or []) or "<none>"
            raise Gemini2OrcaError(
                f"Could not uniquely match a remote Orca repo on environment '{self.orca_env}' "
                f"({self.repo_info.get('source')}; available: {avail}). "
                f"Pass --orca-repo id:<id>/name:<name> or set 'orca_repo' in {self.cfg.project_path}."
            )

    def probe_remote_target(self) -> dict[str, Any]:
        """Ask the *remote* environment itself; `orca status` only proves the local runtime is up."""
        probe: dict[str, Any] = {"answered": False, "error": "", "matches": 0, "slugs": [], "conflict": False}
        resp = _invoke_orca_json(self.orca_exe, ["repo", "list", "--environment", self.orca_env, "--json"])
        if not resp or resp.get("ok") is not True:
            probe["error"] = _envelope_error(resp)
            return probe
        probe["answered"] = True
        listed = (resp.get("result") or {}).get("repos") or []
        repos = [r for r in listed if isinstance(r, dict)]
        probe["available"] = [str(r.get("displayName") or r.get("id")) for r in repos]
        matches = [r for r in repos if _selector_matches(self.orca_repo, r)]
        probe["matches"] = len(matches)
        if len(matches) == 1:
            slugs = _extract_exact_repo_slugs(matches[0])
            probe["slugs"] = sorted(slugs)
            probe["conflict"] = bool(self.github_repo and slugs and self.github_repo.lower() not in slugs)
        return probe

    def assert_remote_target_ready(self) -> None:
        probe = self.probe_remote_target()
        if not probe["answered"]:
            raise Gemini2OrcaError(
                f"Remote Orca environment '{self.orca_env}' did not answer `orca repo list`. Nothing was created. "
                f"{probe['error']}".rstrip()
            )
        if probe["matches"] != 1:
            names = ", ".join(probe.get("available") or []) or "<none>"
            raise Gemini2OrcaError(
                f"Orca repo selector '{self.orca_repo}' matches {probe['matches']} repos on environment '{self.orca_env}' "
                f"(available: {names}). Nothing was created."
            )
        if probe["conflict"]:
            message = (
                f"Orca repo '{self.orca_repo}' is {', '.join(probe['slugs'])}, but this project mirrors to "
                f"'{self.github_repo}'."
            )
            if not self.allow_repo_mismatch:
                raise Gemini2OrcaError(
                    f"{message} Nothing was created. Fix 'orca_repo'/'github_repo', or pass "
                    "--allow-orca-repo-mismatch if the remote repository really is a different project."
                )
            print(f"[WARN] {message} Proceeding because --allow-orca-repo-mismatch was given.", file=sys.stderr)

    def check_text_safe(self, text: str, field_name: str, *, max_len: int = MAX_OUTBOUND_TEXT_LEN) -> None:
        if len(text) > max_len:
            raise ConfigError(
                f"{field_name} length ({len(text)} chars) exceeds safe outbound limit ({max_len} chars). "
                "Trim verbose logs and pass a concise sanitized summary."
            )
        assert_sanitized_text(
            text,
            field_name,
            extra_patterns=self.cfg.extra_redact_patterns,
            allowlist=self.allowlist,
        )

    def write_outbox(self, label: str, text: str) -> Path:
        """Store already-sanitized text under <git-dir> so a fallback command can pass it as --body-file."""
        outbox = self.repo.git_dir / OUTBOX_DIR_NAME
        outbox.mkdir(parents=True, exist_ok=True)
        path = outbox / f"{label}-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}.md"
        with open(path, "x", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        return path


_read_preview_state = read_preview_state


def _print_tool_output(res: Any, *, failed: bool | None = None) -> None:
    """Show a tool's output. JSON stays valid JSON; anything from a failed call is redacted."""
    parsed = _parse_json(res.stdout)
    if failed is None:
        failed = _envelope_failed(res, parsed)
    if parsed is not None:
        print(safe_json_dumps(redact_json_strings(parsed) if failed else parsed))
    elif res.stdout:
        print((redact_for_display(res.stdout) if failed else safe_display(res.stdout)).rstrip())
    if res.stderr:
        print(redact_for_display(res.stderr).rstrip(), file=sys.stderr)


def _find_request_id(parsed: Any) -> str:
    """requestId from an Orca receipt (`result.receipt` / `result.mutation` / `result.launch.receipt`)."""
    result = parsed.get("result") if isinstance(parsed, dict) else None
    if not isinstance(result, dict):
        return ""
    launch = result.get("launch") if isinstance(result.get("launch"), dict) else {}
    for holder in (result.get("receipt"), result.get("mutation"), launch.get("receipt"), result):
        if isinstance(holder, dict) and holder.get("requestId"):
            value = str(holder["requestId"]).strip()
            return value if re.fullmatch(_REQUEST_ID_RE, value) else ""
    return ""


def _print_request_id(parsed: Any, ctx: "HandoffContext") -> None:
    request_id = _find_request_id(parsed)
    if request_id:
        print(f"REQUEST_ID={request_id}")
        print(
            f"[NEXT] Wait for the turn to finish: orca_handoff.py wait --request-id {request_id} "
            f"--orca-env {ctx.orca_env}"
        )


def _one_line(text: str) -> str:
    """Escape a value for a single display line (file names may contain newlines and tabs)."""
    return safe_display(text).replace("\n", "\\n").replace("\t", "\\t")


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------


def _probe_doctor_targets(ctx: HandoffContext) -> dict[str, Any]:
    """Really ask the remote environment and repository (an explicit name alone proves nothing)."""
    probe: dict[str, Any] = {
        "env_reachable": None,
        "env_error": "",
        "repo_found": None,
        "repo_error": "",
        "repo_slugs": [],
        "repo_conflict": False,
    }
    if not ctx.orca_exe or not ctx.orca_env:
        return probe
    st = _invoke_orca_json(ctx.orca_exe, ["status", "--environment", ctx.orca_env, "--json"])
    probe["env_reachable"] = _runtime_reachable(st)
    if not probe["env_reachable"]:
        probe["env_error"] = _envelope_error(st) or "no answer, or result.runtime.reachable is false"
        return probe
    if not ctx.orca_repo:
        return probe
    target = ctx.probe_remote_target()
    if not target["answered"]:
        probe["repo_found"] = False
        probe["repo_error"] = target["error"] or "`orca repo list` did not answer"
        return probe
    probe["repo_found"] = target["matches"] == 1
    if target["matches"] != 1:
        probe["repo_error"] = f"selector matches {target['matches']} repos"
    probe["repo_slugs"] = target["slugs"]
    probe["repo_conflict"] = target["conflict"]
    return probe


def cmd_doctor(ctx: HandoffContext, args: argparse.Namespace) -> int:
    git_ver = run_git(ctx.repo.repo_root, ["--version"], check=False).stdout.strip()
    orca_st = _invoke_orca_json(ctx.orca_exe, ["status", "--json"])
    orca_ok = _runtime_reachable(orca_st)
    gh_logged = _is_gh_logged_in(ctx.gh_exe)
    gh_visibility = ""
    if gh_logged and ctx.gh_exe and ctx.github_repo:
        vr = _run_gh(ctx.gh_exe, ["repo", "view", ctx.github_repo, "--json", "visibility,isPrivate"])
        vdata = _parse_json(vr.stdout) if vr.returncode == 0 else None
        if isinstance(vdata, dict):
            gh_visibility = str(vdata.get("visibility") or ("PRIVATE" if vdata.get("isPrivate") else "PUBLIC"))

    preview: dict[str, Any] | None = None
    preview_error = ""
    try:
        preview = _read_preview_state(ctx.repo.git_dir)
    except ConfigError as exc:
        preview_error = str(exc)

    probe = _probe_doctor_targets(ctx) if orca_ok else {
        "env_reachable": None, "env_error": "", "repo_found": None, "repo_error": "", "repo_slugs": [],
        "repo_conflict": False,
    }  # fmt: skip
    gitleaks_enabled = ctx.cfg.merged.get("enable_gitleaks") is True
    gitleaks = gitleaks_status()
    gitleaks_runnable = bool(gitleaks["exe"] and gitleaks["version"])
    python_isolated = is_python_isolated()
    repo_python_override = is_repo_python_override_enabled()

    problems: list[str] = []
    if not ctx.orca_exe:
        problems.append("Orca CLI not found")
    elif not orca_ok:
        problems.append("local Orca runtime not reachable")
    if not ctx.orca_env:
        problems.append("no Orca environment")
    elif orca_ok and not probe["env_reachable"]:
        problems.append(f"Orca environment '{ctx.orca_env}' not reachable ({probe['env_error']})")
    if not ctx.orca_repo:
        problems.append("no Orca repo matched")
    elif probe["env_reachable"] and not probe["repo_found"]:
        problems.append(f"Orca repo '{ctx.orca_repo}' not found ({probe['repo_error']})")
    if probe["repo_conflict"]:
        problems.append(
            f"Orca repo '{ctx.orca_repo}' is {', '.join(probe['repo_slugs'])}, not '{ctx.github_repo}'"
        )
    if gitleaks_enabled and not gitleaks_runnable:
        problems.append("gitleaks enabled but not runnable")
    if preview_error:
        problems.append("preview record unreadable")
    if not python_isolated:
        problems.append("Python not started in isolated mode (-I)")
    if repo_python_override:
        problems.append("GEMINI2ORCA_ALLOW_REPO_PYTHON=1 disables the repository-interpreter guard")
    ready = not problems
    exit_code = 1 if args.strict and not ready else 0
    verify_shown = {k: redact_for_display(v) for k, v in ctx.cfg.verify.items()}
    mode_map = {
        "dual_remote": f"Dual-remote sanitized mirror (origin + {ctx.mirror.get('remote')})",
        "single_github": f"Single-remote GitHub ({ctx.mirror.get('remote')})",
        "local_only": "Local only (no git remotes)",
        "ambiguous": f"Ambiguous remotes ({ctx.mirror.get('available', '')}) — set mirror_remote explicitly",
    }
    mode_desc = mode_map.get(ctx.mirror.get("mode", ""), ctx.mirror.get("mode", ""))
    base_source = ctx.targets.mirror_base_branch_source + (
        f": {ctx.targets.mirror_base_branch_detail}" if ctx.targets.mirror_base_branch_detail else ""
    )

    if args.json:
        payload = {
            "python_exe": sys.executable,
            "python_trusted": True,
            "python_isolated": python_isolated,
            "repo_python_override": repo_python_override,
            "git_version": git_ver,
            "repo_root": str(ctx.repo.repo_root),
            "git_dir": str(ctx.repo.git_dir),
            "git_common_dir": str(ctx.repo.git_common_dir),
            "config_path": str(ctx.cfg.global_path),
            "config_source": ctx.cfg.global_source,
            "config_loaded": ctx.cfg.global_loaded,
            "project_config_path": str(ctx.cfg.project_path),
            "project_config_loaded": ctx.cfg.project_loaded,
            "allow_redact_paths_count": len(ctx.cfg.allow_redact_paths),
            "allow_redact_paths_replaced": ctx.cfg.allow_redact_paths_replaced,
            "repo_mode": ctx.mirror.get("mode"),
            "local_branch": ctx.local_branch,
            "local_branch_source": ctx.targets.local_branch_source,
            "mirror_base_branch": ctx.mirror_base_branch,
            "mirror_base_branch_source": base_source,
            "detected_branch": ctx.detected_branch,
            "mirror_remote": ctx.mirror.get("remote", ""),
            "mirror_remote_source": ctx.targets.mirror_remote_source,
            "mirror_url": strip_url_credentials(ctx.mirror.get("fetch_url", "")),
            "github_repo": ctx.github_repo,
            "github_visibility": gh_visibility,
            "orca_exe": ctx.orca_exe or "",
            "orca_runtime_ok": orca_ok,
            "orca_env": ctx.orca_env,
            "orca_env_source": ctx.env_info.get("source"),
            "orca_env_reachable": probe["env_reachable"],
            "orca_repo": ctx.orca_repo,
            "orca_repo_source": ctx.repo_info.get("source"),
            "orca_repo_found": probe["repo_found"],
            "orca_repo_slugs": probe["repo_slugs"],
            "orca_repo_conflict": probe["repo_conflict"],
            "gh_exe": ctx.gh_exe or "",
            "gh_logged_in": gh_logged,
            "gitleaks_enabled": gitleaks_enabled,
            "gitleaks_exe": gitleaks["exe"],
            "gitleaks_version": gitleaks["version"],
            "gitleaks_runnable": gitleaks_runnable,
            "verify": verify_shown,
            "active_preview": preview,
            "preview_error": preview_error,
            "problems": problems,
            "ready": ready,
        }
        print(safe_json_dumps(payload))
        return exit_code

    print("=== Gemini2Orca Environment & Login-State Doctor ===")
    isolation = "isolated -I" if python_isolated else "NOT isolated: start with `py -3 -I` / `python3 -I`"
    print(f"Python Runtime     : {sys.executable} [{isolation}]")
    if repo_python_override:
        print("[WARNING] GEMINI2ORCA_ALLOW_REPO_PYTHON=1 is set: the repository-interpreter guard is OFF. Unset it.")
    print(f"Git Version        : {git_ver or '<unknown>'}")
    print(f"Repo Root          : {ctx.repo.repo_root}")
    print(f"Git Common Dir     : {ctx.repo.git_common_dir}")
    print(f"Repo Mode          : {mode_desc}")
    print(f"Local Branch       : {ctx.local_branch}" + (f" (HEAD: {ctx.detected_branch})" if ctx.detected_branch else " (detached HEAD)"))
    print(f"Mirror Base Branch : {ctx.mirror_base_branch} [{base_source}]")
    masked_url = strip_url_credentials(ctx.mirror.get("fetch_url", ""))
    print(f"Mirror Remote      : {ctx.mirror['remote']} -> {masked_url} [{ctx.targets.mirror_remote_source}]" if ctx.mirror.get("remote") else "Mirror Remote      : <none / ambiguous>")
    print(f"GitHub Repo Slug   : {ctx.github_repo or '<not detected; pass --github-repo or configure mirror_remote>'}")
    if gh_visibility:
        warn = " [WARNING: PUBLIC repo — double-check sanitization rules!]" if gh_visibility.upper() == "PUBLIC" else ""
        print(f"GitHub Visibility  : {gh_visibility}{warn}")
    print(f"Default Agent      : {ctx.agent}")
    print(f"Issue Label        : {ctx.label}")
    print(f"Global Config      : {ctx.cfg.global_path} [{ctx.cfg.global_source}] ({'loaded' if ctx.cfg.global_loaded else 'not set'})")
    print(f"Project Override   : {ctx.cfg.project_path} ({'loaded' if ctx.cfg.project_loaded else 'not set'})")
    replaced = " (project replaces the global list)" if ctx.cfg.allow_redact_paths_replaced else ""
    print(f"Content-scan Opt-outs: {len(ctx.cfg.allow_redact_paths)} allow_redact_paths pattern(s){replaced}")
    if preview:
        print(f"Active Preview     : branch={_one_line(str(preview.get('branch')))} sha={str(preview.get('feature_sha', ''))[:12]} mode={_one_line(str(preview.get('mode')))} state={_one_line(str(preview.get('state', '<missing>')))}")
    if preview_error:
        print(f"Active Preview     : [ERROR] {preview_error}")
    if gitleaks_runnable:
        print(f"Gitleaks           : installed ({gitleaks['version']}), {'enabled' if gitleaks_enabled else 'disabled'}")
    elif gitleaks_enabled:
        print("Gitleaks           : [ERROR] enabled but not installed or not runnable — push/init-mirror will abort until it is fixed or disabled")
    else:
        print("Gitleaks           : disabled (not installed)")

    print("\n--- 1. Local Orca Client (inherited login state) ---")
    if not ctx.orca_exe:
        print("[MISSING] Orca CLI binary not found. Install Orca Desktop first.")
    else:
        print(f"[OK] CLI Binary    : {ctx.orca_exe}")
        if orca_ok:
            print("[OK] Orca Runtime  : reachable (reusing local Orca Desktop login)")
        else:
            print("[WARN] Orca Runtime did not respond to 'orca status --json'. Ensure Orca Desktop is running & signed in.")
        if ctx.orca_env and probe["env_reachable"] is False:
            print(f"[FAIL] Orca Env    : {ctx.orca_env} [{ctx.env_info.get('source')}] is not reachable ({probe['env_error']})")
        elif ctx.orca_env:
            all_envs = ctx.env_info.get("all") or []
            extra = f" (all: {', '.join(all_envs)})" if len(all_envs) > 1 else ""
            print(f"[OK] Orca Env      : {ctx.orca_env} [{ctx.env_info.get('source')}]{extra}")
        else:
            print("[WARN] Orca Env    : no paired remote environment found. Pair one in Orca Desktop first.")
        if ctx.orca_repo and probe["repo_found"] is False:
            print(f"[FAIL] Orca Repo   : {ctx.orca_repo} [{ctx.repo_info.get('source')}] not usable ({probe['repo_error']})")
        elif probe["repo_conflict"]:
            print(
                f"[FAIL] Orca Repo   : {ctx.orca_repo} is {', '.join(probe['repo_slugs'])}, but this project mirrors to "
                f"'{ctx.github_repo}'. dispatch refuses it without --allow-orca-repo-mismatch."
            )
        elif ctx.orca_repo:
            print(f"[OK] Orca Repo     : {ctx.repo_info.get('display_name')} ({ctx.orca_repo}) [{ctx.repo_info.get('source')}]")
        else:
            avail = ", ".join(ctx.repo_info.get("all") or []) or "<none>"
            print(f"[WARN] Orca Repo   : could not uniquely match repo on '{ctx.orca_env}' ({ctx.repo_info.get('source')}; available: {avail})")

    print("\n--- 2. Local GitHub CLI (inherited keyring login) ---")
    if not ctx.gh_exe:
        print("[OPTIONAL] gh CLI not installed (dispatch still works with --no-issue).")
    elif gh_logged:
        print(f"[OK] gh CLI        : logged in ({ctx.gh_exe})")
    else:
        print("[OPTIONAL] gh CLI installed but not logged in. Run 'gh auth login' once for GitHub Issues, or use --no-issue.")

    print("\n--- 3. Project Verification Config (optional) ---")
    if verify_shown:
        for k, v in verify_shown.items():
            print(f"  {k:<17}: {v}")
    else:
        print("  (not configured — verify-live will auto-detect or ask user)")

    print("\n--- 4. Readiness ---")
    if ready:
        print("[OK] Ready for dispatch.")
    for problem in problems:
        print(f"[NOT READY] {problem}")
    return exit_code


def cmd_status(ctx: HandoffContext, _args: argparse.Namespace) -> int:
    ctx.assert_orca_ready()
    print("=== Orca Local Client Status ===")
    st = run_cmd([ctx.orca_exe, "status"], check=False)
    print(redact_for_display(st.stdout or st.stderr).rstrip())

    print(f"\n=== Orca Remote ({ctx.orca_env}) Worktrees (target repo: {ctx.orca_repo or '<unmatched>'}) ===")
    ps = run_cmd([ctx.orca_exe, "worktree", "ps", "--environment", ctx.orca_env, "--limit", "15"], check=False)
    if ps.returncode != 0:
        print(f"[QUERY FAILED] Remote status is unknown (exit {ps.returncode}), not empty:")
    print(redact_for_display(ps.stdout or ps.stderr).rstrip())

    preview = _read_preview_state(ctx.repo.git_dir)
    if preview:
        print("\n=== Active Local Preview Transaction ===")
        print(
            f"  branch={_one_line(str(preview.get('branch')))} mode={_one_line(str(preview.get('mode')))} "
            f"state={_one_line(str(preview.get('state', '<missing>')))} "
            f"feature_sha={_one_line(str(preview.get('feature_sha')))} base_sha={_one_line(str(preview.get('base_sha')))}"
        )

    print(f"\n=== GitHub Open '{ctx.label}' Issues ({ctx.github_repo or '<none>'}) ===")
    if not ctx.gh_exe:
        print("gh CLI not installed.")
    elif not ctx.github_repo:
        print("No GitHub repo slug detected (pass --github-repo or configure mirror_remote).")
    elif not _is_gh_logged_in(ctx.gh_exe):
        print("gh CLI is not logged in. Run: gh auth login")
    else:
        il = _run_gh(
            ctx.gh_exe, ["issue", "list", "--repo", ctx.github_repo, "--label", ctx.label, "--state", "open", "--limit", "15"]
        )
        if il.returncode != 0:
            print(f"[QUERY FAILED] Issue list is unknown (exit {il.returncode}), not empty:")
        print(redact_for_display(il.stdout or il.stderr).rstrip())
    return 0


_LABEL_COLOR = "0E8A16"
_LABEL_DESCRIPTION = "Tasks dispatched from local Verifier to remote Orca"


def _label_exists(ctx: HandoffContext) -> bool | None:
    """True/False when gh could answer, None when this gh cannot list labels as JSON."""
    res = _run_gh(
        ctx.gh_exe, ["label", "list", "--repo", ctx.github_repo, "--search", ctx.label, "--json", "name", "--limit", "100"]
    )
    data = _parse_json(res.stdout) if res.returncode == 0 else None
    if not isinstance(data, list):
        return None
    return any(isinstance(item, dict) and str(item.get("name", "")).lower() == ctx.label.lower() for item in data)


def _ensure_label(ctx: HandoffContext, *, force: bool = False) -> str:
    """Reuse an existing label as is; create it when missing. Only `force` overwrites its color/description."""
    if not force and _label_exists(ctx):
        return "exists"
    argv = [
        "label", "create", ctx.label, "--repo", ctx.github_repo, "--color", _LABEL_COLOR,
        "--description", _LABEL_DESCRIPTION,
    ]  # fmt: skip
    if force:
        argv.append("--force")
    res = _run_gh(ctx.gh_exe, argv)
    if res.returncode == 0:
        return "updated" if force else "created"
    detail = f"{res.stdout}\n{res.stderr}"
    if not force and "already exists" in detail.lower():
        return "exists"
    raise Gemini2OrcaError(
        f"gh label create failed (exit {res.returncode}): {redact_for_display(detail.strip())}"
    )


def cmd_ensure_label(ctx: HandoffContext, args: argparse.Namespace) -> int:
    if not ctx.github_repo:
        raise ConfigError("Cannot resolve GitHub repo slug. Pass --github-repo or configure mirror_remote.")
    if not _is_gh_logged_in(ctx.gh_exe):
        raise Gemini2OrcaError("gh CLI is not logged in. Run 'gh auth login' first.")
    outcome = _ensure_label(ctx, force=bool(getattr(args, "force", False)))
    detail = {
        "exists": "already exists; reused unchanged (pass --force to reset its color/description)",
        "created": "created",
        "updated": "color/description overwritten (--force)",
    }[outcome]
    print(f"[OK] Label '{ctx.label}' on {ctx.github_repo}: {detail}")
    return 0


def _build_dispatch_prompt(
    ctx: HandoffContext,
    title: str,
    body: str,
    issue_num: str,
    issue_url: str,
) -> str:
    remote_test_cmd = ctx.cfg.verify.get("remote_test_cmd", "")
    extra_instructions = str(ctx.cfg.merged.get("dispatch_extra_instructions") or "").strip()

    lines = [
        f"请先执行 `git fetch origin {ctx.mirror_base_branch}` 并确保基于最新 `origin/{ctx.mirror_base_branch}` 开展工作。",
        "开工前若仓库内存在 AGENTS.md 或项目约定文档，请先阅读并严格遵守其中的架构与规范。",
        "",
    ]
    if issue_num:
        url_part = f"（{issue_url}）" if issue_url else ""
        lines.append(f"目标任务：修复 Issue #{issue_num}{url_part} —— {title}")
    else:
        lines.append(f"目标任务：{title}")

    if remote_test_cmd:
        test_req = f"1. 补齐或更新对应单元测试，并在远程环境跑通离线检查命令：`{remote_test_cmd}`。"
    else:
        test_req = "1. 补齐或更新对应单元测试，并在远程环境跑通不依赖本地内网环境的全部静态检查与离线单测。"

    lines.extend([
        "",
        "--- 本地实测问题描述与验收标准（已脱敏） ---",
        body,
        "---",
        "",
        "完成要求：",
        test_req,
        (
            f"2. 完成后只将修复提交并推送到当前特性分支（`origin/<你的分支名>`），"
            f"严禁提前合入 `origin/{ctx.mirror_base_branch}`，也严禁提前关闭 Issue；"
            f"等待本地 Verifier 拉取特性分支做真实环境复测并回发带 verified_sha 的「验收通过」指令后，再执行合并与关闭。"
        ),
        "3. 最后用清晰自然语言输出 4 点交付摘要（改动文件清单、功能与逻辑概述、验证证据、特性分支名 + HEAD commit SHA 与本地真机复测重点）。",
    ])
    if extra_instructions:
        lines.extend(["", "补充约定：", extra_instructions])
    return "\n".join(lines)


_POWERSHELL_BARE_ARG_RE = re.compile(r"[A-Za-z0-9_./:=\\-]+")


def _format_command(argv: list[str]) -> str:
    """A command line the user can paste: PowerShell quoting on Windows, POSIX shell quoting elsewhere."""
    if sys.platform != "win32":
        return shlex.join(argv)
    return " ".join(a if _POWERSHELL_BARE_ARG_RE.fullmatch(a) else "'" + a.replace("'", "''") + "'" for a in argv)


def _script_command(*args: str) -> list[str]:
    """This script run by the trusted host Python in isolated mode (never a repository virtualenv)."""
    python = ["py", "-3", "-I"] if sys.platform == "win32" else ["python3", "-I"]
    return [*python, str(Path(__file__).resolve()), *args]


def _windows_command_line_length(argv: list[str]) -> int:
    return len(subprocess.list2cmdline(argv).encode("utf-16-le")) // 2


def _find_operation_id(stdout: str) -> str:
    """Extract the idempotent launch operation ID from an Orca error or result envelope."""
    parsed = _parse_json(stdout)
    if not isinstance(parsed, dict):
        return ""
    error, result = parsed.get("error"), parsed.get("result")
    for holder in (error.get("data") if isinstance(error, dict) else None, result):
        if isinstance(holder, dict) and holder.get("operationId"):
            return str(holder["operationId"])
    return ""


def _print_launch_recovery(
    ctx: HandoffContext,
    args: argparse.Namespace,
    *,
    wt_name: str,
    issue_num: str,
    issue_url: str,
    title: str,
    body: str,
    launch_attempted: bool,
    operation_id: str,
) -> None:
    """After a failure past the point of no return, show how to continue without a second Issue or agent."""
    if issue_num:
        print(f"[RECOVERY] GitHub Issue #{issue_num} already exists: {issue_url}", file=sys.stderr)
    operation_id = operation_id or args.retry_launch
    if launch_attempted and not operation_id:
        # A launch without an operation ID cannot be replayed safely: a fresh launch could start a second
        # worktree and agent. Only show how to find out what exists.
        print(
            "[RECOVERY] Orca returned no operation ID, so the agent may already be running. Do NOT relaunch "
            f"blindly; look for worktree '{wt_name}' first:",
            file=sys.stderr,
        )
        print(f"  {_format_command([ctx.orca_exe or 'orca', 'worktree', 'ps', '--environment', ctx.orca_env, '--limit', '15'])}", file=sys.stderr)
        print(f"  {_format_command(_script_command('status', '--repo-path', str(ctx.repo.repo_root)))}", file=sys.stderr)
        if issue_num:
            print(
                f"[RECOVERY] Only if no such worktree exists, dispatch again with --issue {issue_num} --name {wt_name}.",
                file=sys.stderr,
            )
        return

    argv = _script_command(
        "dispatch", *(["--issue", issue_num] if issue_num else ["--no-issue"]), "--name", wt_name,
        f"--repo-path={ctx.repo.repo_root}",
    )  # fmt: skip
    # Pin everything the replay must repeat byte for byte (resolved values, not the auto-discovery inputs).
    pinned = {
        "mirror_base_branch": ctx.mirror_base_branch, "orca_env": ctx.orca_env, "orca_repo": ctx.orca_repo,
        "agent": ctx.agent,
    }  # fmt: skip
    for flag in (
        "local_branch", "mirror_remote", "github_remote", "github_repo", "label", "model", "effort", "surface",
        "mirror_base_branch", "orca_env", "orca_repo", "agent",
    ):  # fmt: skip
        value = pinned.get(flag) or getattr(args, flag, "")
        if value:
            argv.append(f"--{flag.replace('_', '-')}={value}")
    if args.title_file:
        argv.append(f"--title-file={Path(args.title_file).resolve()}")
    elif "\n" in title:
        argv.append(f"--title-file={ctx.write_outbox('dispatch-title', title)}")
    else:
        argv.append(f"--title={title}")
    if args.body_file:
        argv.append(f"--body-file={Path(args.body_file).resolve()}")
    else:  # inline or stdin: the sanitized body goes to a file, which survives any shell's quoting rules
        argv.append(f"--body-file={ctx.write_outbox('dispatch-body', body)}")
    if args.allow_orca_repo_mismatch:
        argv.append("--allow-orca-repo-mismatch")
    if operation_id:
        argv.append(f"--retry-launch={operation_id}")
    print(f"[RECOVERY] Retry without creating another Issue:\n  {_format_command(argv)}", file=sys.stderr)


def _report_launch(ctx: HandoffContext, parsed: Any, requested_surface: str) -> None:
    """Print session ID and real branch, and warn only when a chat request really became a terminal."""

    def _obj(value: Any) -> dict[str, Any]:
        return value if isinstance(value, dict) else {}

    if not isinstance(parsed, dict):
        print("[WARN] Orca did not return JSON; find the session with `orca agent list`.", file=sys.stderr)
        return
    result = _obj(parsed.get("result"))
    launch = _obj(result.get("launch"))
    outcome = _obj(launch.get("outcome"))
    worktree = _obj(result.get("worktree"))
    kind = str(outcome.get("kind") or "")
    handle = str(outcome.get("handle") or "")
    session = str(outcome.get("sessionId") or (handle if handle.startswith("orca_session_id:") else ""))
    legacy_handle = str(result.get("agentTerminalHandle") or "")
    branch = str(worktree.get("branch") or worktree.get("branchName") or result.get("branch") or "")
    if branch.startswith("refs/heads/"):
        branch = branch[len("refs/heads/") :]

    if session:
        print(f"[OK] SESSION_ID={_one_line(session)}  (pass to `read`/`reply`/`approve` as --session)")
    if branch:
        print(f"[OK] BRANCH={_one_line(branch)}  (pass to `sync_mirror.py preview --branch`)")
    else:
        print("[NOTE] Orca did not report the branch; it may carry a configured prefix. Check `status` before previewing.")
    _print_request_id(parsed, ctx)

    # Orca reports a chat as "structured"; hosts older than that only return agentTerminalHandle.
    if requested_surface == "chat" and (kind == "terminal" or (not kind and legacy_handle)):
        detail = str(_obj(launch.get("receipt")).get("detail") or "older Orca host")
        target = handle or legacy_handle
        print(
            f"[WARN] Requested --surface chat, but Orca launched a terminal agent (handle={_one_line(target)}; "
            f"detail={redact_for_display(detail)}). `reply`/`approve` cannot reach it. Write the sanitized message to "
            f"a file and use `orca orchestration send --on {ctx.orca_env} --to {_one_line(target)} --type handoff "
            "--subject <subject> --body-file <sanitized-message-file>` (the default --type status never wakes the "
            "agent), or relaunch with a chat-capable agent.",
            file=sys.stderr,
        )
    elif not session and kind != "terminal":
        print(
            f"[WARN] No session ID in the launch result; find it with `orca agent list --environment {ctx.orca_env} --json`.",
            file=sys.stderr,
        )


def _assert_remote_base_branch(ctx: HandoffContext) -> None:
    """The base branch must exist on the mirror before anything is created (Orca branches from it)."""
    target = ctx.mirror.get("remote") or (f"https://github.com/{ctx.github_repo}.git" if ctx.github_repo else "")
    if not target:
        raise ConfigError(
            "Cannot verify the base branch: no mirror remote or GitHub repo is known. "
            "Pass --mirror-remote or --github-repo. Nothing was created."
        )
    try:
        tip = ls_remote_branch(ctx.repo.repo_root, target, ctx.mirror_base_branch)
    except GitError as exc:
        raise Gemini2OrcaError(f"{exc} Nothing was created.") from exc
    if not tip:
        raise ConfigError(
            f"Base branch '{ctx.mirror_base_branch}' does not exist on '{strip_url_credentials(target)}' "
            f"(resolved from {ctx.targets.mirror_base_branch_source}). Pass --mirror-base-branch with an existing "
            "branch. Nothing was created."
        )


def _build_worktree_argv(
    ctx: HandoffContext, args: argparse.Namespace, wt_name: str, prompt: str, issue_num: str
) -> list[str]:
    argv = [
        ctx.orca_exe or "orca",
        "worktree",
        "create",
        "--environment",
        ctx.orca_env,
        "--repo",
        ctx.orca_repo,
        "--base-branch",
        ctx.mirror_base_branch,
        "--name",
        wt_name,
        "--agent",
        ctx.agent,
        "--surface",
        args.surface,
        f"--prompt={prompt}",
        "--no-parent",
        "--json",
    ]
    if issue_num:
        argv.extend(["--issue", issue_num])
    if args.model:
        argv.extend(["--model", args.model])
    if args.effort:
        argv.extend(["--effort", args.effort])
    if args.retry_launch:
        argv.extend(["--retry-launch", args.retry_launch])
    return argv


def _issue_reservation(ctx: HandoffContext, issue_num: str) -> tuple[str, str]:
    """The Issue number and URL to size the prompt with: the real ones, or worst-case placeholders before creation."""
    reserve = issue_num or _ISSUE_NUMBER_RESERVE
    return reserve, f"https://github.com/{ctx.github_repo or 'owner/repo'}/issues/{reserve}"


def _assert_command_line_budget(
    ctx: HandoffContext, args: argparse.Namespace, title: str, body: str, issue_num: str, wt_name: str
) -> None:
    """On Windows, prove the launch fits on one command line *with* the final Issue number and URL."""
    if sys.platform != "win32" or args.issue_only:
        return
    reserve, url = _issue_reservation(ctx, issue_num)
    name = wt_name if (args.name or issue_num) else f"fix-issue-{reserve}-{make_slug(title)}"
    prompt = _build_dispatch_prompt(ctx, title, body, reserve, url)
    length = _windows_command_line_length(_build_worktree_argv(ctx, args, name, prompt, reserve))
    if length > WINDOWS_COMMAND_LINE_BUDGET:
        raise ConfigError(
            f"The launch command would be {length} characters, more than Windows allows "
            f"({WINDOWS_COMMAND_LINE_BUDGET}). Shorten the task body. Nothing was created."
        )


def _create_issue(ctx: HandoffContext, title: str, body: str) -> tuple[str, str]:
    """Create the Issue on github.com/<github_repo> and prove the returned URL belongs to that repository."""
    _ensure_label(ctx)
    fd, tmp_name = tempfile.mkstemp(prefix="g2o_issue_", suffix=".md")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(body)
        ic = _run_gh(
            ctx.gh_exe,
            ["issue", "create", "--repo", ctx.github_repo, "--title", title, "--body-file", str(tmp_path), "--label", ctx.label],
        )
    finally:
        tmp_path.unlink(missing_ok=True)
    if ic.returncode != 0:
        raise Gemini2OrcaError(
            f"gh issue create failed (exit {ic.returncode}): {redact_for_display((ic.stderr or ic.stdout).strip())}"
        )
    m = re.search(r"https://github\.com/([^/\s]+)/([^/\s]+)/issues/(\d+)", ic.stdout)
    if not m:
        raise Gemini2OrcaError(
            f"gh issue create succeeded but did not return an issue URL: {redact_for_display(ic.stdout.strip())}"
        )
    owner_repo = f"{m.group(1)}/{m.group(2)}"
    if owner_repo.lower() != ctx.github_repo.lower():
        raise Gemini2OrcaError(
            f"gh created the Issue at {safe_display(m.group(0))}, which is not in github.com/{ctx.github_repo}. "
            "Inspect it and close it manually; no Orca agent was launched."
        )
    issue_num = m.group(3)
    # Same spelling as a later `--issue <N>` replay, which must repeat the prompt byte for byte.
    return issue_num, f"https://github.com/{ctx.github_repo}/issues/{issue_num}"


def cmd_dispatch(ctx: HandoffContext, args: argparse.Namespace) -> int:
    # Contradictory flags fail before anything else.
    if args.no_issue and args.issue_only:
        raise ConfigError("--no-issue and --issue-only contradict each other (one skips the Issue, one only creates it).")
    if args.no_issue and args.issue:
        raise ConfigError("--no-issue and --issue contradict each other.")

    title = _read_text_input(args.title or "", args.title_file or "", False, "title").strip()
    if not title:
        raise ConfigError("dispatch requires --title or --title-file.")
    body = _read_text_input(args.body or "", args.body_file or "", args.stdin, "body").strip()
    if not body:
        raise ConfigError("dispatch requires --body, --body-file, or --stdin.")

    # Argument combinations that Orca would reject, or that would duplicate an Issue, fail before any side effect.
    for value, flag in ((args.model, "--model"), (args.effort, "--effort"), (args.retry_launch, "--retry-launch")):
        if value:
            validate_cli_value(value, flag)
    if args.effort and not args.model:
        raise ConfigError("--effort requires --model (Orca rejects a reasoning effort without an explicit model).")
    if args.retry_launch:
        if args.issue_only:
            raise ConfigError("--retry-launch cannot be combined with --issue-only.")
        if not args.issue and not args.no_issue:
            raise ConfigError(
                "--retry-launch replays an earlier launch and must not create a second Issue. "
                "Pass --issue <N> of the original dispatch, or --no-issue if it had none."
            )
        if not args.name:
            print(
                "[WARN] A replay must repeat the original command; pass the original --name as well, "
                "because the default name contains a timestamp.",
                file=sys.stderr,
            )

    issue_num = validate_issue_number(args.issue) if args.issue else ""
    wt_name = validate_branch_name(args.name, "name") if args.name else (
        f"fix-issue-{issue_num}-{make_slug(title)}" if issue_num else f"fix-{make_slug(title)}"
    )

    # Gate 1: sanitize inputs and verify config fragments BEFORE any external call
    ctx.check_text_safe(title, "Title", max_len=500)
    ctx.check_text_safe(body, "Body")
    ctx.check_text_safe(wt_name, "WorktreeName", max_len=120)
    if ctx.cfg.verify.get("remote_test_cmd"):
        ctx.check_text_safe(ctx.cfg.verify["remote_test_cmd"], "verify.remote_test_cmd", max_len=1000)
    if ctx.cfg.merged.get("dispatch_extra_instructions"):
        ctx.check_text_safe(str(ctx.cfg.merged["dispatch_extra_instructions"]), "dispatch_extra_instructions", max_len=4000)

    # Gate 2: Orca readiness, unique repo match and the remote base branch BEFORE creating a GitHub Issue.
    if not args.issue_only:
        ctx.assert_orca_ready()
        ctx.assert_orca_repo_ready()
        ctx.assert_remote_target_ready()
        _assert_remote_base_branch(ctx)

    issue_url = f"https://github.com/{ctx.github_repo}/issues/{issue_num}" if (issue_num and ctx.github_repo) else ""

    # Gate 3: sanitize the assembled prompt and reserve room for the final Issue number before touching GitHub.
    # When the Issue is still to be created, size the prompt with a worst-case number and URL, so a body that only
    # fits without them fails here instead of after the Issue exists.
    prelim_prompt = _build_dispatch_prompt(ctx, title, body, issue_num, issue_url)
    ctx.check_text_safe(prelim_prompt, "FullPrompt")
    if not args.no_issue and not issue_num and not args.issue_only:
        reserve_num, reserve_url = _issue_reservation(ctx, "")
        reserved_prompt = _build_dispatch_prompt(ctx, title, body, reserve_num, reserve_url)
        ctx.check_text_safe(reserved_prompt, "FullPrompt (with room for the new Issue number and URL)")
    _assert_command_line_budget(ctx, args, title, body, issue_num, wt_name)

    issue_created = False
    if not args.no_issue and not issue_num:
        if not ctx.github_repo:
            raise ConfigError(
                "No GitHub repo slug detected for Issue creation. Pass --github-repo, configure mirror_remote, or pass --no-issue."
            )
        if not _is_gh_logged_in(ctx.gh_exe):
            raise Gemini2OrcaError(
                "gh CLI is not logged in. Run 'gh auth login' once for GitHub Issues, or pass --no-issue."
            )
        if args.dry_run:
            print(f"[DRY-RUN] Would ensure label '{ctx.label}' and create GitHub Issue on {ctx.github_repo}:")
            print(f"  Title       : {_one_line(title)}")
            print(f"  Body length : {len(body)} chars (sanitization passed)")
        else:
            issue_num, issue_url = _create_issue(ctx, title, body)
            issue_created = True
            if not args.name:
                wt_name = validate_branch_name(f"fix-issue-{issue_num}-{make_slug(title)}", "name")
            print(f"[OK] Created GitHub Issue #{issue_num}: {issue_url}")

    if args.issue_only:
        print("[DONE] --issue-only set; skipped Orca worktree launch.")
        return 0

    progress = {"launch_attempted": False, "operation_id": ""}
    try:
        return _launch_worktree(ctx, args, title, body, issue_num, issue_url, wt_name, progress)
    except BaseException:
        if issue_created or progress["launch_attempted"] or args.retry_launch:
            try:
                _print_launch_recovery(
                    ctx,
                    args,
                    wt_name=wt_name,
                    issue_num=issue_num,
                    issue_url=issue_url,
                    title=title,
                    body=body,
                    launch_attempted=bool(progress["launch_attempted"]),
                    operation_id=str(progress["operation_id"]),
                )
            except Exception as rec_exc:  # never let the recovery hint hide the original failure
                print(f"[RECOVERY] Could not prepare the retry command: {redact_for_display(str(rec_exc))}", file=sys.stderr)
        raise


def _launch_worktree(
    ctx: HandoffContext,
    args: argparse.Namespace,
    title: str,
    body: str,
    issue_num: str,
    issue_url: str,
    wt_name: str,
    progress: dict[str, Any],
) -> int:
    """Everything after the Issue exists; any failure in here is reported with [RECOVERY] steps."""
    full_prompt = _build_dispatch_prompt(ctx, title, body, issue_num, issue_url)
    ctx.check_text_safe(full_prompt, "FullPrompt")
    orca_args = _build_worktree_argv(ctx, args, wt_name, full_prompt, issue_num)

    if args.dry_run:
        print(f"[DRY-RUN] Would launch Orca worktree on environment '{ctx.orca_env}':")
        print(f"  Repo        : {ctx.orca_repo}")
        print(f"  BaseBranch  : {ctx.mirror_base_branch} ({ctx.targets.mirror_base_branch_source})")
        print(f"  Worktree    : {wt_name}")
        print(f"  Agent       : {ctx.agent} (surface={args.surface})")
        print(f"  Issue       : #{issue_num}" if issue_num else "  Issue       : <none>")
        print(f"  Prompt      : {len(full_prompt)} chars (sanitization passed)")
        return 0

    print(
        f"[orca] Launching worktree '{wt_name}' on '{ctx.orca_env}' "
        f"({ctx.orca_repo}, base={ctx.mirror_base_branch}) with agent '{ctx.agent}' (surface={args.surface}) ..."
    )
    progress["launch_attempted"] = True
    res = run_cmd(orca_args, check=False)
    parsed = _parse_json(res.stdout)
    failed = _envelope_failed(res, parsed)
    _print_tool_output(res, failed=failed)
    if failed:
        progress["operation_id"] = _find_operation_id(res.stdout)
        reason = f"exit {res.returncode}" if res.returncode != 0 else "ok: false"
        raise Gemini2OrcaError(f"orca worktree create failed ({reason}). {_envelope_error(parsed)}".rstrip())
    _report_launch(ctx, parsed, args.surface)
    return 0


def cmd_read(ctx: HandoffContext, args: argparse.Namespace) -> int:
    ctx.assert_orca_ready()
    session = validate_session_id(args.session)
    limit = max(1, min(int(args.limit), 100))
    cmd = [
        ctx.orca_exe,
        "agent",
        "read",
        "--environment",
        ctx.orca_env,
        f"--id={session}",
        "--limit",
        str(limit),
    ]
    if args.json:
        cmd.append("--json")
    res = run_cmd(cmd, check=False)
    parsed = _parse_json(res.stdout)
    failed = _envelope_failed(res, parsed)
    if args.json and not failed and parsed is None:
        raise Gemini2OrcaError("orca agent read --json did not return JSON.")
    # With --json, stdout carries nothing but the (valid) JSON document.
    _print_tool_output(res, failed=failed)
    if failed:
        reason = f"exit {res.returncode}" if res.returncode != 0 else "ok: false"
        raise Gemini2OrcaError(f"orca agent read failed ({reason}). {_envelope_error(parsed)}".rstrip())
    return 0


def _send_agent_message(
    ctx: HandoffContext,
    session: str,
    text: str,
    *,
    now: bool,
    retry_request: str,
    dry_run: bool,
    label: str,
) -> int:
    ctx.check_text_safe(text, label)
    if retry_request:
        validate_cli_value(retry_request, "--retry-request")
    if dry_run:
        print(f"[DRY-RUN] Would send sanitized {label} ({len(text)} chars) to {session} on env '{ctx.orca_env}':")
        print(text)
        return 0
    cmd = [
        ctx.orca_exe,
        "agent",
        "send",
        "--environment",
        ctx.orca_env,
        f"--id={session}",
        f"--text={text}",
        "--json",
    ]
    if now:
        cmd.append("--now")
    if retry_request:
        cmd.extend(["--retry-request", retry_request])
    res = run_cmd(cmd, check=False)
    parsed = _parse_json(res.stdout)
    failed = _envelope_failed(res, parsed)
    _print_tool_output(res, failed=failed)
    if failed:
        hint = ""
        combined = f"{res.stdout}\n{res.stderr}".lower()
        if "terminal" in combined:
            message_file = ctx.write_outbox(label, text)
            fallback = [
                "orca", "orchestration", "send", "--on", ctx.orca_env, "--to", "<terminal handle>", "--type", "handoff",
                "--subject", f"gemini2orca {label}", "--body-file", str(message_file),
            ]  # fmt: skip
            hint = (
                " (Hint: terminal agents reject `orca agent send`. The sanitized message was saved; send it to the "
                f"terminal handle that `orca agent show` lists with: {_format_command(fallback)} "
                "— keep --type handoff (or question): the default type status never wakes the agent.)"
            )
        reason = f"exit {res.returncode}" if res.returncode != 0 else "ok: false"
        raise Gemini2OrcaError(f"orca agent send ({label}) failed ({reason}).{hint}")
    _print_request_id(parsed, ctx)
    return 0


def _validate_request_id(value: str) -> str:
    return validate_safe_token(value, "request_id", _REQUEST_ID_RE)


def _wait_status(parsed: Any) -> str:
    result = parsed.get("result") if isinstance(parsed, dict) else None
    if not isinstance(result, dict):
        return ""
    for holder in (result, result.get("wait"), result.get("outcome")):
        if isinstance(holder, dict):
            for key in ("status", "state", "kind"):
                if isinstance(holder.get(key), str) and holder[key].strip():
                    return holder[key].strip()
    return ""


def cmd_wait(ctx: HandoffContext, args: argparse.Namespace) -> int:
    """Bounded `orca agent wait`: exit 0 done, 2 still running when the budget ran out, 1 otherwise."""
    ctx.assert_orca_ready()
    request_id = _validate_request_id(args.request_id)
    cap = max(1, min(int(args.max_timeout), WAIT_HARD_MAX_TIMEOUT))
    budget = max(1, min(int(args.timeout), cap))
    if budget != args.timeout or cap != args.max_timeout:
        print(f"[wait] Timeout clamped to {budget}s (allowed 1..{cap}s, hard limit {WAIT_HARD_MAX_TIMEOUT}s).", file=sys.stderr)

    deadline = time.monotonic() + budget
    left = budget
    while True:
        # Orca waits at most ORCA_WAIT_CALL_MAX seconds per call; longer budgets are served in slices.
        chunk = max(1, min(left, ORCA_WAIT_CALL_MAX, math.ceil(deadline - time.monotonic())))
        res = run_cmd(
            [ctx.orca_exe, "agent", "wait", request_id, "--environment", ctx.orca_env, "--timeout", str(chunk), "--json"],
            check=False,
            timeout=chunk + 60,
        )
        left -= chunk
        parsed = _parse_json(res.stdout)
        status = _wait_status(parsed)
        timed_out = res.returncode == ORCA_WAIT_TIMED_OUT_EXIT or status == "timed_out"
        if not (isinstance(parsed, dict) and parsed.get("ok") is not False and timed_out):
            break
        if left < 1 or deadline - time.monotonic() < 1:
            break

    if not isinstance(parsed, dict):
        if args.json:  # keep stdout free of anything that is not JSON
            print(redact_for_display(f"{res.stdout}\n{res.stderr}").strip(), file=sys.stderr)
        else:
            _print_tool_output(res, failed=True)
        raise Gemini2OrcaError(f"orca agent wait did not return a JSON result (exit {res.returncode}).")
    failed_envelope = parsed.get("ok") is False
    if args.json:
        print(safe_json_dumps(redact_json_strings(parsed) if failed_envelope else parsed))
    else:
        _print_tool_output(res, failed=failed_envelope or res.returncode not in (0, ORCA_WAIT_TIMED_OUT_EXIT))
    if failed_envelope:
        print(f"[ERROR] orca agent wait failed: {_envelope_error(parsed) or 'ok: false'}", file=sys.stderr)
        return 1
    if res.returncode == 0:
        code, status = 0, status or "done"
    elif timed_out:
        code, status = ORCA_WAIT_TIMED_OUT_EXIT, "timed_out"
    else:
        code, status = 1, status or f"exit-{res.returncode}"
    if not args.json:
        print(f"WAIT_STATUS={_one_line(status)}")
        if code == 0:
            print("[NEXT] Read the reply: orca_handoff.py read --session <session> --limit 5")
        elif code == ORCA_WAIT_TIMED_OUT_EXIT:
            print(f"[NEXT] Still running after {budget}s; run `wait --request-id {request_id}` again later.")
    return code


def cmd_reply(ctx: HandoffContext, args: argparse.Namespace) -> int:
    ctx.assert_orca_ready()
    session = validate_session_id(args.session)
    msg = _read_text_input(args.message or "", args.message_file or "", args.stdin, "message").strip()
    if not msg:
        raise ConfigError("reply requires non-empty --message, --message-file, or --stdin.")
    return _send_agent_message(
        ctx,
        session,
        msg,
        now=args.now,
        retry_request=args.retry_request or "",
        dry_run=args.dry_run,
        label="reply",
    )


_GITLINK_MODE = "160000"


def _commit_exists(repo_root: Path, sha: str) -> bool:
    return run_git(repo_root, ["cat-file", "-e", f"{sha}^{{commit}}"], check=False).returncode == 0


def _recompute_skipped_paths(ctx: HandoffContext, base_sha: str, verified_sha: str) -> list[str]:
    """Paths of base..verified that a preview would not apply (pull-skipped or submodule pointers).

    Lets an explicit `--verified-sha ... --base-sha ...` approval list the untested paths without relying
    on a preview record.
    """
    root = ctx.repo.repo_root
    for label, sha in (("--base-sha", base_sha), ("--verified-sha", verified_sha)):
        if not _commit_exists(root, sha):
            raise ConfigError(
                f"{label} {sha[:12]} is not available locally. Fetch the feature branch first "
                "(e.g. `sync_mirror.py review --branch <feat>`), then approve again."
            )
    if run_git(root, ["merge-base", "--is-ancestor", base_sha, verified_sha], check=False).returncode != 0:
        raise ConfigError(f"--base-sha {base_sha[:12]} is not an ancestor of --verified-sha {verified_sha[:12]}.")
    raw = run_git(
        root,
        ["diff-tree", "-r", "-z", "--raw", "--no-abbrev", "--no-renames", "--no-color", "--no-ext-diff",
         "--no-textconv", base_sha, verified_sha],
        binary=True,
    ).stdout  # fmt: skip
    patterns = compile_path_patterns(for_pull=True, extra_patterns=ctx.cfg.extra_blocked_paths)
    tokens = raw.split(b"\x00")
    skipped: list[str] = []
    for meta, raw_path in zip(tokens[0::2], tokens[1::2]):
        fields = meta.decode("ascii", errors="replace").lstrip(":").split()
        path = raw_path.decode("utf-8", errors="surrogateescape")
        undecodable = path != raw_path.decode("utf-8", errors="replace")
        gitlink = len(fields) >= 2 and _GITLINK_MODE in fields[:2]
        if gitlink or undecodable or is_blocked_path(path, patterns):
            skipped.append(path.encode("utf-8", errors="surrogateescape").decode("utf-8", errors="replace"))
    return skipped


def _validated_preview(ctx: HandoffContext, preview: dict[str, Any] | None) -> dict[str, Any]:
    """A preview record that may vouch for an approval: active, same base branch, worktree still present."""
    if not preview:
        raise ConfigError(
            f"--from-preview requested, but no active preview transaction exists at '{ctx.repo.git_dir / 'gemini2orca-preview.json'}'. "
            "Run `sync_mirror.py preview --branch <feat> --apply` first or pass --verified-sha explicitly."
        )
    state = preview.get("state")
    if state is None or not str(state).strip():
        raise ConfigError(
            "The preview record has no 'state', so it cannot prove a completed preview. "
            "Run `sync_mirror.py discard` and preview again."
        )
    if str(state).strip() != "active":
        raise ConfigError(
            f"The preview was interrupted (state={_one_line(str(state))}) and proves nothing. "
            "Run `sync_mirror.py discard` and preview again."
        )
    recorded_base_branch = str(preview.get("mirror_base_branch") or "").strip()
    if recorded_base_branch and recorded_base_branch != ctx.mirror_base_branch:
        raise ConfigError(
            f"The preview was made against base branch '{_one_line(recorded_base_branch)}', but this approval "
            f"targets '{ctx.mirror_base_branch}'. Pass --mirror-base-branch {_one_line(recorded_base_branch)} "
            "or preview again."
        )
    if preview.get("mode") == "isolated_worktree":
        wt_path = str(preview.get("worktree_path") or "").strip()
        if not wt_path or not os.path.isdir(wt_path):
            raise ConfigError(
                f"The isolated preview worktree '{_one_line(wt_path)}' no longer exists, so the tested state is gone. "
                "Run `sync_mirror.py discard` and preview again."
            )
    for key in ("feature_sha", "base_sha"):
        recorded = str(preview.get(key) or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{40}", recorded):
            raise ConfigError(f"Preview record has no full {key}; run `sync_mirror.py discard` and preview again.")
    return preview


def cmd_approve(ctx: HandoffContext, args: argparse.Namespace) -> int:
    ctx.assert_orca_ready()
    session = validate_session_id(args.session)

    verified_sha = (args.verified_sha or "").strip()
    base_sha = (args.base_sha or "").strip()
    if not verified_sha and not args.from_preview:
        raise ConfigError(
            "approve requires --verified-sha <commit_sha> (or --from-preview) to prevent approving an unverified remote push."
        )
    if verified_sha:
        verified_sha = resolve_full_sha(verified_sha, ctx.repo.repo_root, "verified_sha")
    if base_sha:
        base_sha = resolve_full_sha(base_sha, ctx.repo.repo_root, "base_sha")

    preview = _read_preview_state(ctx.repo.git_dir)
    preview_branch = ""
    if args.from_preview:
        preview = _validated_preview(ctx, preview)
        for field_name, explicit, key in (("verified-sha", verified_sha, "feature_sha"), ("base-sha", base_sha, "base_sha")):
            recorded = str(preview.get(key) or "").strip().lower()
            if explicit and explicit != recorded:
                raise ConfigError(
                    f"--from-preview conflicts with --{field_name}: preview has {recorded}, you passed {explicit}. "
                    "Approve only the commit you actually verified."
                )
        verified_sha = str(preview["feature_sha"]).strip().lower()
        base_sha = str(preview["base_sha"]).strip().lower()
        preview_branch = str(preview.get("branch") or "").strip()

    # Skipped paths belong to the approved commit even when its SHA was typed by hand.
    skipped: list[str] = []
    if preview and str(preview.get("feature_sha") or "").lower() == verified_sha:
        skipped = [str(p) for p in preview.get("skipped_paths") or []]
    if base_sha and not args.from_preview:
        for path in _recompute_skipped_paths(ctx, base_sha, verified_sha):
            if path not in skipped:
                skipped.append(path)
    if skipped and not args.ack_skipped:
        shown = "\n".join(f"  [SKIP] {_one_line(p)}" for p in skipped[:40])
        raise ConfigError(
            f"Commit {verified_sha[:12]} contains {len(skipped)} protected path(s) that were never applied or tested locally:\n"
            f"{shown}\nInspect each one with `git show {verified_sha}:<path>`, then pass --ack-skipped to approve anyway."
        )

    evidence = _read_text_input(args.message or "", args.message_file or "", args.stdin, "message").strip()
    if not evidence:
        raise ConfigError(
            "approve requires non-empty verification evidence via --message, --message-file, or --stdin."
        )
    ctx.check_text_safe(evidence, "VerificationEvidence")

    issue_num = validate_issue_number(args.issue) if args.issue else ""
    extra_instructions = str(ctx.cfg.merged.get("approve_extra_instructions") or "").strip()
    if extra_instructions:
        ctx.check_text_safe(extra_instructions, "approve_extra_instructions", max_len=4000)

    issue_part = (
        f"并关闭 Issue #{issue_num}（若远程环境未登录 gh 请在回复中说明，由本地代为关闭）"
        if issue_num
        else "并关闭对应 Issue（若本次关联了 Issue；如远程未登录 gh 请在回复中说明）"
    )
    sha_header = f"已验收 commit SHA: `{verified_sha}`"
    if base_sha:
        sha_header += f" (base SHA: `{base_sha}`)"
    if preview_branch:
        sha_header += f" (branch: {safe_json_dumps(preview_branch, indent=None)})"

    skipped_lines: list[str] = []
    if skipped:
        visible = [p for p in skipped if not scan_text(p, "path", extra_patterns=ctx.cfg.extra_redact_patterns)][:50]
        skipped_lines = [
            "",
            f"以下 {len(skipped)} 个受保护路径包含在该提交中，但未在本地应用或测试，仅经人工查看确认（--ack-skipped）：",
            # One JSON string per line: a newline or backtick inside a file name cannot break the message.
            *(f"- {safe_json_dumps(p, indent=None)}" for p in visible),
        ]
        if len(visible) < len(skipped):
            skipped_lines.append(f"- （另有 {len(skipped) - len(visible)} 个路径未列出）")

    approve_lines = [
        "【本地 Verifier 验收通过】",
        sha_header,
        "",
        "本地验收证据（已脱敏）：",
        evidence,
        *skipped_lines,
        "",
        "请完成收尾操作：",
        (
            f"1. 合并前必须先核对当前特性分支 `git rev-parse HEAD` 是否精确等于 `{verified_sha}`"
            "（禁止合入任何未经本次本地验收的新代码提交）；若分支 HEAD 与该 SHA 不一致，请立即停止合并并回报原因。"
        ),
        (
            f"2. 核对一致后，将当前特性分支干净合入（fast-forward 或 rebase 后合并）到最新 `origin/{ctx.mirror_base_branch}` "
            f"并推送 `origin {ctx.mirror_base_branch}`；"
        ),
        f"3. {issue_part}；",
        (
            f"4. 如远端特性分支已合入且不再需要，清理远端特性分支，最后简短回复最终 `{ctx.mirror_base_branch}` commit SHA 与关闭结果。"
        ),
    ]
    if extra_instructions:
        approve_lines.extend(["", "补充收尾约定：", extra_instructions])

    approve_msg = "\n".join(approve_lines)
    return _send_agent_message(
        ctx,
        session,
        approve_msg,
        now=args.now,
        retry_request=args.retry_request or "",
        dry_run=args.dry_run,
        label="approve",
    )


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--repo-path", default="", help="Target Git repository path (default: current directory)")
    common.add_argument("--local-branch", default="", help="Local working branch override")
    common.add_argument("--mirror-base-branch", default="", help="Remote mirror base branch override")
    common.add_argument("--base-branch", default="", help="Alias for --mirror-base-branch")
    common.add_argument("--mirror-remote", default="", help="Mirror git remote name override")
    common.add_argument("--github-remote", default="", help="Alias for --mirror-remote")
    common.add_argument("--github-repo", default="", help="GitHub owner/repo slug override")
    common.add_argument("--orca-env", default="", help="Remote Orca environment name/id override")
    common.add_argument("--orca-repo", default="", help="Remote Orca repo selector (id:... or name:...)")
    common.add_argument("--agent", default="", help="Remote Orca agent (default: claude)")
    common.add_argument("--label", default="", help="GitHub Issue label (default: orca-fix)")
    common.add_argument(
        "--allow-orca-repo-mismatch",
        action="store_true",
        help="Proceed although the Orca repo identifies itself as a different GitHub project than github_repo",
    )

    parser = argparse.ArgumentParser(
        prog="orca_handoff.py",
        description="Gemini2Orca cross-platform sanitized handoff CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", parents=[common], help="Inspect Python/Git/Orca/gh login state and repo mode")
    p_doc.add_argument("--json", action="store_true", help="Emit JSON summary")
    p_doc.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero unless every check passes (remote env/repo probed, no identity conflict, gitleaks "
        "runnable when enabled, Python started with -I, no GEMINI2ORCA_ALLOW_REPO_PYTHON)",
    )

    sub.add_parser("status", parents=[common], help="Show Orca runtime, remote worktrees, active preview, and open issues")
    p_label = sub.add_parser("ensure-label", parents=[common], help="Ensure the configured GitHub Issue label exists")
    p_label.add_argument("--force", action="store_true", help="Overwrite an existing label's color and description")

    p_disp = sub.add_parser("dispatch", parents=[common], help="Sanitize & dispatch a feature-branch task to remote Orca")
    p_disp.add_argument("--title", default="", help="Task / Issue title")
    p_disp.add_argument("--title-file", default="", help="Read title from UTF-8 file")
    p_disp.add_argument("--body", default="", help="Task / Issue body")
    p_disp.add_argument("--body-file", default="", help="Read body from UTF-8 file")
    p_disp.add_argument("--stdin", action="store_true", help="Read body from stdin")
    p_disp.add_argument("--name", default="", help="Explicit worktree/feature branch name")
    p_disp.add_argument("--model", default="", help="Remote Orca model override")
    p_disp.add_argument("--effort", default="", help="Remote Orca reasoning effort override (requires --model)")
    p_disp.add_argument("--surface", choices=["chat", "terminal"], default="chat", help="Orca agent surface (default: chat)")
    p_disp.add_argument("--issue", default="", help="Existing GitHub Issue number to link")
    p_disp.add_argument("--no-issue", action="store_true", help="Skip GitHub Issue creation")
    p_disp.add_argument("--issue-only", action="store_true", help="Create GitHub Issue only without launching Orca")
    p_disp.add_argument("--retry-launch", default="", help="Replay an earlier launch by operationId (requires --issue or --no-issue)")
    p_disp.add_argument("--dry-run", action="store_true", help="Validate & sanitize without mutating GitHub or Orca")

    p_read = sub.add_parser("read", parents=[common], help="Read remote Orca agent conversation history")
    p_read.add_argument("--session", required=True, help="Orca session ID (e.g. orca_session_id:<uuid>)")
    p_read.add_argument("--limit", type=int, default=10, help="Newest entries to return (1..100, default: 10)")
    p_read.add_argument("--json", action="store_true", help="Emit structured JSON output")

    p_rep = sub.add_parser("reply", parents=[common], help="Send sanitized follow-up / rejection feedback to Orca")
    p_rep.add_argument("--session", required=True, help="Orca session ID")
    p_rep.add_argument("--message", default="", help="Inline sanitized reply message")
    p_rep.add_argument("--message-file", default="", help="Read sanitized reply message from UTF-8 file")
    p_rep.add_argument("--stdin", action="store_true", help="Read reply message from stdin")
    p_rep.add_argument("--now", action="store_true", help="Steer running turn immediately (--now)")
    p_rep.add_argument("--retry-request", default="", help="Idempotent --retry-request ID")
    p_rep.add_argument("--dry-run", action="store_true", help="Validate & sanitize without sending")

    p_app = sub.add_parser("approve", parents=[common], help="Send SHA-bound approval instructing Orca to merge & close")
    p_app.add_argument("--session", required=True, help="Orca session ID")
    p_app.add_argument("--verified-sha", default="", help="Exact remote feature-branch commit SHA verified locally (full 40 characters, or an abbreviation that resolves locally)")
    p_app.add_argument(
        "--base-sha",
        default="",
        help="Base commit SHA used during verification; with --verified-sha the skipped protected paths are "
        "recomputed from base..verified without a preview record",
    )
    p_app.add_argument("--from-preview", action="store_true", help="Read verified_sha/base_sha from active preview transaction")
    p_app.add_argument("--ack-skipped", action="store_true", help="Confirm you inspected the protected paths that the preview skipped")
    p_app.add_argument("--issue", default="", help="GitHub Issue number to close")
    p_app.add_argument("--message", default="", help="Inline sanitized verification evidence (required)")
    p_app.add_argument("--message-file", default="", help="Read verification evidence from UTF-8 file (required)")
    p_app.add_argument("--stdin", action="store_true", help="Read verification evidence from stdin")
    p_app.add_argument("--now", action="store_true", help="Steer running turn immediately (--now)")
    p_app.add_argument("--retry-request", default="", help="Idempotent --retry-request ID")
    p_app.add_argument("--dry-run", action="store_true", help="Validate & sanitize without sending")

    p_wait = sub.add_parser(
        "wait", parents=[common], help="Wait (bounded) for the turn that took a reply/approve message to finish"
    )
    p_wait.add_argument("--request-id", required=True, help="REQUEST_ID printed by dispatch/reply/approve")
    p_wait.add_argument(
        "--timeout", type=int, default=WAIT_DEFAULT_TIMEOUT, help=f"Seconds to wait (default: {WAIT_DEFAULT_TIMEOUT})"
    )
    p_wait.add_argument(
        "--max-timeout",
        type=int,
        default=WAIT_DEFAULT_MAX_TIMEOUT,
        help=f"Upper bound for --timeout (default: {WAIT_DEFAULT_MAX_TIMEOUT}, never above {WAIT_HARD_MAX_TIMEOUT})",
    )
    p_wait.add_argument("--json", action="store_true", help="Emit Orca's JSON result only")

    return parser


def main(argv: list[str] | None = None) -> int:
    configure_stdio_utf8()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        ctx = HandoffContext(args)
        handlers = {
            "doctor": cmd_doctor,
            "status": cmd_status,
            "ensure-label": cmd_ensure_label,
            "dispatch": cmd_dispatch,
            "read": cmd_read,
            "reply": cmd_reply,
            "approve": cmd_approve,
            "wait": cmd_wait,
        }
        return handlers[args.command](ctx, args)
    except (Gemini2OrcaError, OSError, UnicodeError) as exc:
        print(f"[ERROR] {redact_for_display(str(exc))}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("[ERROR] Interrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
