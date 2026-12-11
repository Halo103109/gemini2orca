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
import os
import re
import shlex
import subprocess
import sys
import tempfile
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
    LoadedConfig,
    RepoContext,
    configure_stdio_utf8,
    discover_mirror_remote,
    ensure_trusted_python,
    get_current_branch,
    load_config,
    parse_github_slug,
    read_preview_state,
    redact_diagnostics,
    resolve_full_sha,
    resolve_gh_exe,
    resolve_orca_exe,
    resolve_repo_context,
    run_cmd,
    run_git,
    safe_display,
    strip_url_credentials,
    validate_branch_name,
    validate_cli_value,
    validate_issue_number,
    validate_session_id,
)
from sanitize import (  # noqa: E402
    assert_sanitized_text,
    gitleaks_status,
    load_allowlist,
    redact_for_display,
    scan_text,
)

MAX_OUTBOUND_TEXT_LEN = 30_000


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


def _invoke_orca_json(orca_exe: str | None, args: list[str]) -> dict[str, Any] | None:
    """Return Orca's JSON envelope (including `ok: false` errors), or None when there is none."""
    if not orca_exe:
        return None
    res = run_cmd([orca_exe, *args], check=False)
    try:
        parsed = json.loads(res.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict) or (res.returncode != 0 and parsed.get("ok")):
        return None
    return parsed


def _is_gh_logged_in(gh_exe: str | None) -> bool:
    """Check only the active github.com account; other hosts or stale accounts must not matter."""
    if not gh_exe:
        return False
    host = ["--hostname", "github.com"]
    res = run_cmd([gh_exe, "auth", "status", "--active", *host], check=False)
    if res.returncode != 0 and "unknown flag" in f"{res.stdout}{res.stderr}".lower():
        res = run_cmd([gh_exe, "auth", "status", *host], check=False)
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

        self.local_branch = validate_branch_name(
            _pick_first(
                getattr(args, "local_branch", ""),
                self.cfg.merged.get("local_branch"),
                self.cfg.merged.get("base_branch"),
                self.detected_branch,
                "main",
            ),
            "local_branch",
        )
        self.mirror_base_branch = validate_branch_name(
            _pick_first(
                getattr(args, "mirror_base_branch", ""),
                getattr(args, "base_branch", ""),
                self.cfg.merged.get("mirror_base_branch"),
                self.cfg.merged.get("github_branch"),
                self.cfg.merged.get("base_branch"),
                self.local_branch,
            ),
            "mirror_base_branch",
        )

        preferred_remote = _pick_first(
            getattr(args, "mirror_remote", ""),
            getattr(args, "github_remote", ""),
            self.cfg.merged.get("mirror_remote"),
            self.cfg.merged.get("github_remote"),
        )
        self.mirror = discover_mirror_remote(self.repo.repo_root, preferred_remote)
        self.github_repo = _pick_first(
            getattr(args, "github_repo", ""),
            self.cfg.merged.get("github_repo"),
            self.mirror.get("slug", ""),
        )
        if self.github_repo and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]+", self.github_repo):
            raise ConfigError(f"Invalid github_repo: '{safe_display(self.github_repo)}' (expected owner/repo).")

        configured_env = _pick_first(getattr(args, "orca_env", ""), self.cfg.merged.get("orca_env"))
        if configured_env:
            validate_cli_value(configured_env, "orca_env")
            self.env_info = {"name": configured_env, "all": [configured_env], "source": "config/arg"}
        else:
            self.env_info = discover_orca_env(self.orca_exe)
        self.orca_env: str = self.env_info["name"]

        configured_repo = _pick_first(getattr(args, "orca_repo", ""), self.cfg.merged.get("orca_repo"))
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
        if not st or not st.get("ok"):
            raise Gemini2OrcaError(
                "Orca runtime did not respond to 'orca status --json'. Ensure Orca Desktop is running and signed in."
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

    def assert_remote_target_ready(self) -> None:
        """Ask the *remote* environment itself; `orca status` only proves the local runtime is up."""
        resp = _invoke_orca_json(self.orca_exe, ["repo", "list", "--environment", self.orca_env, "--json"])
        if not resp or not resp.get("ok"):
            error = (resp or {}).get("error")
            detail = str(error.get("message") or "") if isinstance(error, dict) else ""
            raise Gemini2OrcaError(
                f"Remote Orca environment '{self.orca_env}' did not answer `orca repo list`. Nothing was created. "
                f"{redact_for_display(detail)}".rstrip()
            )
        listed = (resp.get("result") or {}).get("repos") or []
        repos = [r for r in listed if isinstance(r, dict)]
        matches = [r for r in repos if _selector_matches(self.orca_repo, r)]
        if len(matches) != 1:
            names = ", ".join(str(r.get("displayName") or r.get("id")) for r in repos) or "<none>"
            raise Gemini2OrcaError(
                f"Orca repo selector '{self.orca_repo}' matches {len(matches)} repos on environment '{self.orca_env}' "
                f"(available: {names}). Nothing was created."
            )
        slugs = _extract_exact_repo_slugs(matches[0])
        if self.github_repo and slugs and self.github_repo.lower() not in slugs:
            print(
                f"[WARN] Configured Orca repo '{self.orca_repo}' is {', '.join(sorted(slugs))}, "
                f"but this project mirrors to '{self.github_repo}'. Check 'orca_repo' if that is not intended.",
                file=sys.stderr,
            )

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


_read_preview_state = read_preview_state


def _print_tool_output(res: Any) -> None:
    if res.stdout:
        print(safe_display(res.stdout).rstrip())
    if res.stderr:
        print(redact_for_display(res.stderr).rstrip(), file=sys.stderr)


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------


def cmd_doctor(ctx: HandoffContext, args: argparse.Namespace) -> int:
    git_ver = run_git(ctx.repo.repo_root, ["--version"], check=False).stdout.strip()
    orca_st = _invoke_orca_json(ctx.orca_exe, ["status", "--json"])
    orca_ok = bool(orca_st and orca_st.get("ok"))
    gh_logged = _is_gh_logged_in(ctx.gh_exe)
    gh_visibility = ""
    if gh_logged and ctx.gh_exe and ctx.github_repo:
        vr = run_cmd([ctx.gh_exe, "repo", "view", ctx.github_repo, "--json", "visibility,isPrivate"], check=False)
        if vr.returncode == 0 and vr.stdout.strip():
            try:
                vdata = json.loads(vr.stdout)
                gh_visibility = str(vdata.get("visibility") or ("PRIVATE" if vdata.get("isPrivate") else "PUBLIC"))
            except json.JSONDecodeError:
                pass

    preview: dict[str, Any] | None = None
    preview_error = ""
    try:
        preview = _read_preview_state(ctx.repo.git_dir)
    except ConfigError as exc:
        preview_error = str(exc)

    gitleaks_enabled = ctx.cfg.merged.get("enable_gitleaks") is True
    gitleaks = gitleaks_status()
    gitleaks_ok = bool(gitleaks["exe"]) or not gitleaks_enabled
    ready = bool(ctx.orca_exe and orca_ok and ctx.orca_env and ctx.orca_repo and gitleaks_ok and not preview_error)
    exit_code = 1 if args.strict and not ready else 0
    verify_shown = {k: redact_for_display(v) for k, v in ctx.cfg.verify.items()}
    mode_map = {
        "dual_remote": f"Dual-remote sanitized mirror (origin + {ctx.mirror.get('remote')})",
        "single_github": f"Single-remote GitHub ({ctx.mirror.get('remote')})",
        "local_only": "Local only (no git remotes)",
        "ambiguous": f"Ambiguous remotes ({ctx.mirror.get('available', '')}) — set mirror_remote explicitly",
    }
    mode_desc = mode_map.get(ctx.mirror.get("mode", ""), ctx.mirror.get("mode", ""))

    if args.json:
        payload = {
            "python_exe": sys.executable,
            "python_trusted": True,
            "git_version": git_ver,
            "repo_root": str(ctx.repo.repo_root),
            "git_dir": str(ctx.repo.git_dir),
            "git_common_dir": str(ctx.repo.git_common_dir),
            "repo_mode": ctx.mirror.get("mode"),
            "local_branch": ctx.local_branch,
            "mirror_base_branch": ctx.mirror_base_branch,
            "detected_branch": ctx.detected_branch,
            "mirror_remote": ctx.mirror.get("remote", ""),
            "mirror_url": strip_url_credentials(ctx.mirror.get("fetch_url", "")),
            "github_repo": ctx.github_repo,
            "github_visibility": gh_visibility,
            "orca_exe": ctx.orca_exe or "",
            "orca_runtime_ok": orca_ok,
            "orca_env": ctx.orca_env,
            "orca_env_source": ctx.env_info.get("source"),
            "orca_repo": ctx.orca_repo,
            "orca_repo_source": ctx.repo_info.get("source"),
            "gh_exe": ctx.gh_exe or "",
            "gh_logged_in": gh_logged,
            "gitleaks_enabled": gitleaks_enabled,
            "gitleaks_exe": gitleaks["exe"],
            "gitleaks_version": gitleaks["version"],
            "verify": verify_shown,
            "active_preview": preview,
            "preview_error": preview_error,
            "ready": ready,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return exit_code

    print("=== Gemini2Orca Environment & Login-State Doctor ===")
    print(f"Python Runtime     : {sys.executable} [OK: trusted host Python]")
    print(f"Git Version        : {git_ver or '<unknown>'}")
    print(f"Repo Root          : {ctx.repo.repo_root}")
    print(f"Git Common Dir     : {ctx.repo.git_common_dir}")
    print(f"Repo Mode          : {mode_desc}")
    print(f"Local Branch       : {ctx.local_branch}" + (f" (HEAD: {ctx.detected_branch})" if ctx.detected_branch else " (detached HEAD)"))
    print(f"Mirror Base Branch : {ctx.mirror_base_branch}")
    masked_url = strip_url_credentials(ctx.mirror.get("fetch_url", ""))
    print(f"Mirror Remote      : {ctx.mirror['remote']} -> {masked_url}" if ctx.mirror.get("remote") else "Mirror Remote      : <none / ambiguous>")
    print(f"GitHub Repo Slug   : {ctx.github_repo or '<not detected; pass --github-repo or configure mirror_remote>'}")
    if gh_visibility:
        warn = " [WARNING: PUBLIC repo — double-check sanitization rules!]" if gh_visibility.upper() == "PUBLIC" else ""
        print(f"GitHub Visibility  : {gh_visibility}{warn}")
    print(f"Default Agent      : {ctx.agent}")
    print(f"Issue Label        : {ctx.label}")
    print(f"Global Override    : {ctx.cfg.global_path} ({'loaded' if ctx.cfg.global_loaded else 'not set'})")
    print(f"Project Override   : {ctx.cfg.project_path} ({'loaded' if ctx.cfg.project_loaded else 'not set'})")
    if preview:
        print(f"Active Preview     : branch={preview.get('branch')} sha={str(preview.get('feature_sha', ''))[:12]} mode={preview.get('mode')} state={preview.get('state', 'active')}")
    if preview_error:
        print(f"Active Preview     : [ERROR] {preview_error}")
    if gitleaks["exe"]:
        print(f"Gitleaks           : installed ({gitleaks['version'] or 'unknown version'}), {'enabled' if gitleaks_enabled else 'disabled'}")
    elif gitleaks_enabled:
        print("Gitleaks           : [ERROR] enabled but not installed — push/init-mirror will abort until it is installed or disabled")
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
        if ctx.orca_env:
            all_envs = ctx.env_info.get("all") or []
            extra = f" (all: {', '.join(all_envs)})" if len(all_envs) > 1 else ""
            print(f"[OK] Orca Env      : {ctx.orca_env} [{ctx.env_info.get('source')}]{extra}")
        else:
            print("[WARN] Orca Env    : no paired remote environment found. Pair one in Orca Desktop first.")
        if ctx.orca_repo:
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
            f"  branch={preview.get('branch')} mode={preview.get('mode')} "
            f"feature_sha={preview.get('feature_sha')} base_sha={preview.get('base_sha')}"
        )

    print(f"\n=== GitHub Open '{ctx.label}' Issues ({ctx.github_repo or '<none>'}) ===")
    if not ctx.gh_exe:
        print("gh CLI not installed.")
    elif not ctx.github_repo:
        print("No GitHub repo slug detected (pass --github-repo or configure mirror_remote).")
    elif not _is_gh_logged_in(ctx.gh_exe):
        print("gh CLI is not logged in. Run: gh auth login")
    else:
        il = run_cmd(
            [ctx.gh_exe, "issue", "list", "--repo", ctx.github_repo, "--label", ctx.label, "--state", "open", "--limit", "15"],
            check=False,
        )
        if il.returncode != 0:
            print(f"[QUERY FAILED] Issue list is unknown (exit {il.returncode}), not empty:")
        print(redact_for_display(il.stdout or il.stderr).rstrip())
    return 0


def cmd_ensure_label(ctx: HandoffContext, _args: argparse.Namespace) -> int:
    if not ctx.github_repo:
        raise ConfigError("Cannot resolve GitHub repo slug. Pass --github-repo or configure mirror_remote.")
    if not _is_gh_logged_in(ctx.gh_exe):
        raise Gemini2OrcaError("gh CLI is not logged in. Run 'gh auth login' first.")
    run_cmd(
        [
            ctx.gh_exe,
            "label",
            "create",
            ctx.label,
            "--repo",
            ctx.github_repo,
            "--color",
            "0E8A16",
            "--description",
            "Tasks dispatched from local Verifier to remote Orca",
            "--force",
        ],
        check=True,
    )
    print(f"[OK] Label '{ctx.label}' is ready on {ctx.github_repo}")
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


def _format_command(argv: list[str]) -> str:
    return subprocess.list2cmdline(argv) if sys.platform == "win32" else shlex.join(argv)


def _find_operation_id(stdout: str) -> str:
    """Extract the idempotent launch operation ID from an Orca error or result envelope."""
    try:
        parsed = json.loads(stdout)
    except ValueError:
        return ""
    if not isinstance(parsed, dict):
        return ""
    error, result = parsed.get("error"), parsed.get("result")
    for holder in (error.get("data") if isinstance(error, dict) else None, result):
        if isinstance(holder, dict) and holder.get("operationId"):
            return str(holder["operationId"])
    return ""


def _print_launch_recovery(
    args: argparse.Namespace, wt_name: str, issue_num: str, issue_url: str, operation_id: str
) -> None:
    """After a failed launch, show the one command that retries without a second Issue or agent."""
    if issue_num:
        print(f"[RECOVERY] GitHub Issue #{issue_num} already exists: {issue_url}", file=sys.stderr)
    argv = ["orca_handoff.py", "dispatch", *(["--issue", issue_num] if issue_num else ["--no-issue"]), "--name", wt_name]
    for flag in (
        "repo_path", "local_branch", "mirror_base_branch", "base_branch", "mirror_remote", "github_remote",
        "github_repo", "orca_env", "orca_repo", "agent", "label", "model", "effort", "surface",
        "title", "title_file", "body", "body_file",
    ):  # fmt: skip
        value = getattr(args, flag, "")
        if value:
            argv.append(f"--{flag.replace('_', '-')}={value}")
    if args.stdin:
        argv.append("--stdin")
    operation_id = operation_id or args.retry_launch
    if operation_id:
        argv.append(f"--retry-launch={operation_id}")
    else:
        print(
            "[RECOVERY] Orca returned no operation ID. Check `orca worktree ps` on the remote environment first: "
            "the agent may already be running.",
            file=sys.stderr,
        )
    print(f"[RECOVERY] Retry without creating another Issue:\n  {_format_command(argv)}", file=sys.stderr)
    if args.stdin:
        print("[RECOVERY] Pipe the same task body to stdin again.", file=sys.stderr)


def _report_launch(ctx: HandoffContext, stdout: str, requested_surface: str) -> None:
    """Print session ID and real branch, and warn only when a chat request really became a terminal."""

    def _obj(value: Any) -> dict[str, Any]:
        return value if isinstance(value, dict) else {}

    try:
        result = _obj(_obj(json.loads(stdout)).get("result"))
    except ValueError:
        print("[WARN] Orca did not return JSON; find the session with `orca agent list`.", file=sys.stderr)
        return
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
        print(f"[OK] SESSION_ID={safe_display(session)}  (pass to `read`/`reply`/`approve` as --session)")
    if branch:
        print(f"[OK] BRANCH={safe_display(branch)}  (pass to `sync_mirror.py preview --branch`)")
    else:
        print("[NOTE] Orca did not report the branch; it may carry a configured prefix. Check `status` before previewing.")

    # Orca reports a chat as "structured"; hosts older than that only return agentTerminalHandle.
    if requested_surface == "chat" and (kind == "terminal" or (not kind and legacy_handle)):
        detail = str(_obj(launch.get("receipt")).get("detail") or "older Orca host")
        target = handle or legacy_handle
        print(
            f"[WARN] Requested --surface chat, but Orca launched a terminal agent (handle={safe_display(target)}; "
            f"detail={redact_for_display(detail)}). `reply`/`approve` cannot reach it; use "
            f"`orca orchestration send --on {ctx.orca_env} --to {safe_display(target)} --subject <s> --body <text>`, "
            "or relaunch with a chat-capable agent.",
            file=sys.stderr,
        )
    elif not session and kind != "terminal":
        print(
            f"[WARN] No session ID in the launch result; find it with `orca agent list --environment {ctx.orca_env} --json`.",
            file=sys.stderr,
        )


def cmd_dispatch(ctx: HandoffContext, args: argparse.Namespace) -> int:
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

    # Gate 2 (P0 fix): preflight Orca readiness & unique repo match BEFORE creating a GitHub Issue!
    if not args.issue_only:
        ctx.assert_orca_ready()
        ctx.assert_orca_repo_ready()
        ctx.assert_remote_target_ready()

    issue_url = f"https://github.com/{ctx.github_repo}/issues/{issue_num}" if (issue_num and ctx.github_repo) else ""

    # Gate 3: sanitize pre-issue assembled prompt before touching GitHub
    prelim_prompt = _build_dispatch_prompt(ctx, title, body, issue_num, issue_url)
    ctx.check_text_safe(prelim_prompt, "FullPrompt")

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
            print(f"  Title       : {title}")
            print(f"  Body length : {len(body)} chars (sanitization passed)")
        else:
            run_cmd(
                [
                    ctx.gh_exe,
                    "label",
                    "create",
                    ctx.label,
                    "--repo",
                    ctx.github_repo,
                    "--color",
                    "0E8A16",
                    "--description",
                    "Tasks dispatched from local Verifier to remote Orca",
                    "--force",
                ],
                check=True,
            )
            fd, tmp_name = tempfile.mkstemp(prefix="g2o_issue_", suffix=".md")
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(body)
                ic = run_cmd(
                    [
                        ctx.gh_exe,
                        "issue",
                        "create",
                        "--repo",
                        ctx.github_repo,
                        "--title",
                        title,
                        "--body-file",
                        str(tmp_path),
                        "--label",
                        ctx.label,
                    ],
                    check=True,
                )
            finally:
                tmp_path.unlink(missing_ok=True)
            m = re.search(r"(https://github\.com/[^/\s]+/[^/\s]+/issues/(\d+))", ic.stdout)
            if not m:
                raise Gemini2OrcaError(f"gh issue create succeeded but did not return an issue URL: {ic.stdout.strip()}")
            issue_num = m.group(2)
            # Same spelling as a later `--issue <N>` replay, which must repeat the prompt byte for byte.
            issue_url = f"https://github.com/{ctx.github_repo}/issues/{issue_num}"
            if not args.name:
                wt_name = validate_branch_name(f"fix-issue-{issue_num}-{make_slug(title)}", "name")
            print(f"[OK] Created GitHub Issue #{issue_num}: {issue_url}")

    if args.issue_only:
        print("[DONE] --issue-only set; skipped Orca worktree launch.")
        return 0

    full_prompt = _build_dispatch_prompt(ctx, title, body, issue_num, issue_url)
    ctx.check_text_safe(full_prompt, "FullPrompt")

    orca_args = [
        ctx.orca_exe,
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
        f"--prompt={full_prompt}",
        "--no-parent",
        "--json",
    ]
    if issue_num:
        orca_args.extend(["--issue", issue_num])
    if args.model:
        orca_args.extend(["--model", args.model])
    if args.effort:
        orca_args.extend(["--effort", args.effort])
    if args.retry_launch:
        orca_args.extend(["--retry-launch", args.retry_launch])

    if args.dry_run:
        print(f"[DRY-RUN] Would launch Orca worktree on environment '{ctx.orca_env}':")
        print(f"  Repo        : {ctx.orca_repo}")
        print(f"  BaseBranch  : {ctx.mirror_base_branch}")
        print(f"  Worktree    : {wt_name}")
        print(f"  Agent       : {ctx.agent} (surface={args.surface})")
        print(f"  Issue       : #{issue_num}" if issue_num else "  Issue       : <none>")
        print(f"  Prompt      : {len(full_prompt)} chars (sanitization passed)")
        return 0

    print(
        f"[orca] Launching worktree '{wt_name}' on '{ctx.orca_env}' "
        f"({ctx.orca_repo}, base={ctx.mirror_base_branch}) with agent '{ctx.agent}' (surface={args.surface}) ..."
    )
    try:
        res = run_cmd(orca_args, check=False)
    except BaseException:
        _print_launch_recovery(args, wt_name, issue_num, issue_url, "")
        raise
    _print_tool_output(res)
    if res.returncode != 0:
        _print_launch_recovery(args, wt_name, issue_num, issue_url, _find_operation_id(res.stdout))
        raise Gemini2OrcaError(f"orca worktree create failed (exit {res.returncode}).")
    _report_launch(ctx, res.stdout, args.surface)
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
    _print_tool_output(res)
    if res.returncode != 0:
        raise Gemini2OrcaError(f"orca agent read failed (exit {res.returncode}).")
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
    _print_tool_output(res)
    if res.returncode != 0:
        hint = ""
        combined = f"{res.stdout}\n{res.stderr}".lower()
        if "terminal" in combined:
            hint = " (Hint: terminal agents reject `orca agent send`; use `orca orchestration send --on <env> --to <terminal handle> --subject <s> --body <text>`.)"
        raise Gemini2OrcaError(f"orca agent send ({label}) failed (exit {res.returncode}).{hint}")
    return 0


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
        if not preview:
            raise ConfigError(
                f"--from-preview requested, but no active preview transaction exists at '{ctx.repo.git_dir / 'gemini2orca-preview.json'}'. "
                "Run `sync_mirror.py preview --branch <feat> --apply` first or pass --verified-sha explicitly."
            )
        state = str(preview.get("state") or "active")
        if state != "active":
            raise ConfigError(f"The preview was interrupted (state={state}) and proves nothing. Run `sync_mirror.py discard` and preview again.")
        for field_name, explicit, key in (("verified-sha", verified_sha, "feature_sha"), ("base-sha", base_sha, "base_sha")):
            recorded = str(preview.get(key) or "").strip().lower()
            if not re.fullmatch(r"[0-9a-f]{40}", recorded):
                raise ConfigError(f"Preview record has no full {key}; run `sync_mirror.py discard` and preview again.")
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
    if skipped and not args.ack_skipped:
        shown = "\n".join(f"  [SKIP] {safe_display(p)}" for p in skipped[:40])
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
        sha_header += f" (branch: `{preview_branch}`)"

    skipped_lines: list[str] = []
    if skipped:
        visible = [p for p in skipped if not scan_text(p, "path", extra_patterns=ctx.cfg.extra_redact_patterns)][:50]
        skipped_lines = [
            "",
            f"以下 {len(skipped)} 个受保护路径包含在该提交中，但未在本地应用或测试，仅经人工查看确认（--ack-skipped）：",
            *(f"- `{safe_display(p)}`" for p in visible),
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

    parser = argparse.ArgumentParser(
        prog="orca_handoff.py",
        description="Gemini2Orca cross-platform sanitized handoff CLI.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", parents=[common], help="Inspect Python/Git/Orca/gh login state and repo mode")
    p_doc.add_argument("--json", action="store_true", help="Emit JSON summary")
    p_doc.add_argument("--strict", action="store_true", help="Exit non-zero if Orca runtime/env/repo is not ready")

    sub.add_parser("status", parents=[common], help="Show Orca runtime, remote worktrees, active preview, and open issues")
    sub.add_parser("ensure-label", parents=[common], help="Ensure the configured GitHub Issue label exists")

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
    p_app.add_argument("--base-sha", default="", help="Optional base commit SHA used during verification")
    p_app.add_argument("--from-preview", action="store_true", help="Read verified_sha/base_sha from active preview transaction")
    p_app.add_argument("--ack-skipped", action="store_true", help="Confirm you inspected the protected paths that the preview skipped")
    p_app.add_argument("--issue", default="", help="GitHub Issue number to close")
    p_app.add_argument("--message", default="", help="Inline sanitized verification evidence (required)")
    p_app.add_argument("--message-file", default="", help="Read verification evidence from UTF-8 file (required)")
    p_app.add_argument("--stdin", action="store_true", help="Read verification evidence from stdin")
    p_app.add_argument("--now", action="store_true", help="Steer running turn immediately (--now)")
    p_app.add_argument("--retry-request", default="", help="Idempotent --retry-request ID")
    p_app.add_argument("--dry-run", action="store_true", help="Validate & sanitize without sending")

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
        }
        return handlers[args.command](ctx, args)
    except (Gemini2OrcaError, OSError, UnicodeError) as exc:
        print(f"[ERROR] {redact_diagnostics(str(exc))}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("[ERROR] Interrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
