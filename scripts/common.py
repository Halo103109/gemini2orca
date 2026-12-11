"""Shared cross-platform utilities for Gemini2Orca (pure Python 3 stdlib).

Security invariants:
- Never executes external commands through a shell (always shell=False with argv list).
- Refuses to run bridge logic using a Python interpreter located inside the target repo.
- Fail-closed on malformed JSON configs or invalid custom regex patterns.
- Resolves real Git directories via --git-dir / --git-common-dir (worktree & submodule safe).
- Strips credentials from URLs before logging or printing.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit


class Gemini2OrcaError(RuntimeError):
    """Base error with clean user-facing message and non-zero exit code."""


class ConfigError(Gemini2OrcaError):
    """Raised when configuration is malformed or invalid (fail-closed)."""


class SecurityError(Gemini2OrcaError):
    """Raised when a sanitization or trust-boundary guard trips."""


class GitError(Gemini2OrcaError):
    """Raised when a Git subprocess fails."""


@dataclass(frozen=True)
class RepoContext:
    repo_root: Path
    git_dir: Path
    git_common_dir: Path


@dataclass
class RunResult:
    returncode: int
    stdout: str
    stderr: str


@dataclass
class LoadedConfig:
    global_path: Path
    project_path: Path
    global_loaded: bool = False
    project_loaded: bool = False
    merged: dict[str, Any] = field(default_factory=dict)
    extra_redact_patterns: list[str] = field(default_factory=list)
    extra_blocked_paths: list[str] = field(default_factory=list)
    allow_redact_paths: list[str] = field(default_factory=list)
    verify: dict[str, str] = field(default_factory=dict)


def configure_stdio_utf8() -> None:
    """Ensure UTF-8 output on Windows consoles regardless of system codepage."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def is_windows_store_python_stub(path: str | Path) -> bool:
    norm = str(path).replace("/", "\\").lower()
    return "\\microsoft\\windowsapps\\python" in norm


def ensure_trusted_python(repo_root: Path) -> None:
    """Refuse to run bridge scripts with an untrusted interpreter inside the target repo."""
    if os.environ.get("GEMINI2ORCA_ALLOW_REPO_PYTHON") == "1":
        return
    exe = Path(sys.executable).resolve()
    root = repo_root.resolve()
    try:
        exe.relative_to(root)
    except ValueError:
        return
    raise SecurityError(
        "SECURITY ABORT: Refusing to run Gemini2Orca bridge scripts using a Python "
        f"interpreter inside the target repository ({exe}). Run with a trusted system "
        "Python (`py -3 -I` on Windows or `python3 -I` on macOS/Linux)."
    )


def run_cmd(
    argv: list[str],
    *,
    cwd: Path | str | None = None,
    check: bool = False,
    binary: bool = False,
    input_data: str | bytes | None = None,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
) -> RunResult | subprocess.CompletedProcess:
    """Run an external command directly via argv list (never shell=True)."""
    run_env = os.environ.copy()
    run_env.setdefault("LC_ALL", "C.UTF-8")
    if env:
        run_env.update(env)

    if binary:
        proc = subprocess.run(
            argv,
            cwd=str(cwd) if cwd is not None else None,
            input=input_data,
            capture_output=True,
            shell=False,
            env=run_env,
            timeout=timeout,
        )
        if check and proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise Gemini2OrcaError(f"Command failed (exit {proc.returncode}): {argv[0]}: {err}")
        return proc

    proc = subprocess.run(
        argv,
        cwd=str(cwd) if cwd is not None else None,
        input=input_data,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        env=run_env,
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip()
        raise Gemini2OrcaError(f"Command failed (exit {proc.returncode}): {argv[0]}: {detail}")
    return RunResult(returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)


def run_git(
    repo_dir: Path,
    args: list[str],
    *,
    check: bool = True,
    binary: bool = False,
    input_data: str | bytes | None = None,
) -> Any:
    argv = ["git", "-C", str(repo_dir), "-c", "core.quotepath=false", *args]
    try:
        return run_cmd(argv, check=check, binary=binary, input_data=input_data)
    except Gemini2OrcaError as exc:
        raise GitError(str(exc)) from exc


def resolve_repo_context(requested_path: str = "") -> RepoContext:
    start = Path(requested_path).resolve() if requested_path else Path.cwd().resolve()
    if not start.exists():
        raise GitError(f"Repository path does not exist: {start}")

    top_res = run_git(start, ["rev-parse", "--show-toplevel"], check=False)
    if top_res.returncode != 0 or not top_res.stdout.strip():
        raise GitError(f"Directory '{start}' is not inside a Git repository.")
    repo_root = Path(top_res.stdout.strip()).resolve()

    gd_res = run_git(repo_root, ["rev-parse", "--git-dir"], check=True)
    gcd_res = run_git(repo_root, ["rev-parse", "--git-common-dir"], check=True)

    raw_gd = Path(gd_res.stdout.strip())
    raw_gcd = Path(gcd_res.stdout.strip())
    git_dir = raw_gd.resolve() if raw_gd.is_absolute() else (repo_root / raw_gd).resolve()
    git_common_dir = raw_gcd.resolve() if raw_gcd.is_absolute() else (repo_root / raw_gcd).resolve()
    return RepoContext(repo_root=repo_root, git_dir=git_dir, git_common_dir=git_common_dir)


def get_current_branch(repo_root: Path) -> str:
    res = run_git(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"], check=True)
    return res.stdout.strip()


def get_head_sha(repo_root: Path) -> str:
    res = run_git(repo_root, ["rev-parse", "HEAD"], check=True)
    return res.stdout.strip()


def list_git_remotes(repo_root: Path) -> dict[str, dict[str, str]]:
    """Return {remote_name: {'fetch': url, 'push': url}}."""
    res = run_git(repo_root, ["remote", "-v"], check=False)
    remotes: dict[str, dict[str, str]] = {}
    if res.returncode != 0:
        return remotes
    for line in res.stdout.splitlines():
        m = re.match(r"^(\S+)\s+(\S+)\s+\((fetch|push)\)$", line.strip())
        if not m:
            continue
        name, url, direction = m.group(1), m.group(2), m.group(3)
        remotes.setdefault(name, {})[direction] = url
    return remotes


def strip_url_credentials(url: str) -> str:
    """Mask embedded user/password/token in any URL before displaying."""
    if not url:
        return ""
    if "://" in url:
        try:
            parts = urlsplit(url)
            if parts.username is not None or parts.password is not None:
                host = parts.hostname or ""
                if ":" in host and not host.startswith("["):
                    host = f"[{host}]"
                netloc = f"***@{host}"
                if parts.port:
                    netloc += f":{parts.port}"
                return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
        except Exception:
            pass
    # Handle SCP-style git@host:path or user:pass@host:path
    return re.sub(r"^([^/\s:@]+):([^/\s@]+)@", "***@", url)


def parse_github_slug(url: str) -> str:
    """Extract 'owner/repo' from a GitHub HTTPS or SSH URL; return '' if not GitHub."""
    if not url:
        return ""
    cleaned = url.strip().rstrip("/")
    # HTTPS or SSH URL with scheme
    m = re.match(
        r"^(?:https?|ssh)://(?:[^/\s@]+@)?github\.com(?::\d+)?/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?$",
        cleaned,
        re.IGNORECASE,
    )
    if m:
        return m.group(1)
    # SCP-style git@github.com:owner/repo(.git)
    m2 = re.match(
        r"^(?:[^/\s@]+@)?github\.com:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?$",
        cleaned,
        re.IGNORECASE,
    )
    if m2:
        return m2.group(1)
    return ""


def discover_mirror_remote(
    repo_root: Path,
    preferred_remote: str = "",
) -> dict[str, str]:
    """Discover mirror remote strictly without silently picking unrelated remotes like 'upstream'.

    Rules:
    - If preferred_remote is explicitly configured, use it (error if missing).
    - Else if a remote named 'github' exists, use it.
    - Else if 'origin' is the ONLY remote and points to github.com, treat as single-remote GitHub mode.
    - Otherwise return empty (ambiguous/unconfigured; caller must require explicit mirror_remote).
    """
    remotes = list_git_remotes(repo_root)
    if not remotes:
        return {"remote": "", "slug": "", "fetch_url": "", "push_url": "", "mode": "local_only"}

    def _entry(name: str, mode: str) -> dict[str, str]:
        urls = remotes[name]
        fetch_url = urls.get("fetch", "")
        push_url = urls.get("push", fetch_url)
        slug = parse_github_slug(push_url) or parse_github_slug(fetch_url)
        return {
            "remote": name,
            "slug": slug,
            "fetch_url": fetch_url,
            "push_url": push_url,
            "mode": mode,
        }

    if preferred_remote:
        if preferred_remote not in remotes:
            raise ConfigError(
                f"Configured mirror remote '{preferred_remote}' does not exist in git remotes "
                f"(available: {', '.join(remotes.keys())})."
            )
        mode = "single_github" if (preferred_remote == "origin" and len(remotes) == 1) else (
            "single_github" if preferred_remote == "origin" else "dual_remote"
        )
        return _entry(preferred_remote, mode)

    if "github" in remotes:
        mode = "dual_remote" if "origin" in remotes else "single_github"
        return _entry("github", mode)

    if list(remotes.keys()) == ["origin"] and parse_github_slug(remotes["origin"].get("fetch", "")):
        return _entry("origin", "single_github")

    return {
        "remote": "",
        "slug": "",
        "fetch_url": "",
        "push_url": "",
        "mode": "ambiguous",
        "available": ", ".join(remotes.keys()),
    }


def _read_json_strict(path: Path) -> dict[str, Any]:
    """Parse JSON config strictly; fail-closed on syntax error or non-object root."""
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except Exception as exc:
        raise ConfigError(
            f"FAIL-CLOSED: Cannot parse config file '{path}': {exc}. "
            "Fix JSON syntax before running outbound or sync operations."
        ) from exc
    if not isinstance(data, dict):
        raise ConfigError(f"FAIL-CLOSED: Config file '{path}' must contain a JSON object.")
    return data


def _validate_regex_list(items: Any, field_name: str, source_path: Path) -> list[str]:
    if items is None:
        return []
    if not isinstance(items, list):
        raise ConfigError(f"FAIL-CLOSED: '{field_name}' in '{source_path}' must be a JSON array of strings.")
    out: list[str] = []
    for idx, item in enumerate(items):
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(f"FAIL-CLOSED: '{field_name}[{idx}]' in '{source_path}' must be a non-empty string.")
        try:
            re.compile(item)
        except re.error as exc:
            raise ConfigError(
                f"FAIL-CLOSED: Invalid regex in '{field_name}[{idx}]' ({source_path}): {exc}"
            ) from exc
        out.append(item)
    return out


def load_config(git_common_dir: Path) -> LoadedConfig:
    """Load global and project local configs with strict fail-closed validation."""
    global_path = Path.home() / ".gemini" / "config" / "gemini2orca.local.json"
    project_path = git_common_dir / "gemini2orca.local.json"
    cfg = LoadedConfig(global_path=global_path, project_path=project_path)

    for is_project, path in ((False, global_path), (True, project_path)):
        if not path.exists():
            continue
        data = _read_json_strict(path)
        if is_project:
            cfg.project_loaded = True
        else:
            cfg.global_loaded = True

        cfg.extra_redact_patterns.extend(_validate_regex_list(data.get("extra_redact_patterns"), "extra_redact_patterns", path))
        cfg.extra_blocked_paths.extend(_validate_regex_list(data.get("extra_blocked_paths"), "extra_blocked_paths", path))
        cfg.allow_redact_paths.extend(_validate_regex_list(data.get("allow_redact_paths"), "allow_redact_paths", path))

        verify_obj = data.get("verify")
        if verify_obj is not None:
            if not isinstance(verify_obj, dict):
                raise ConfigError(f"FAIL-CLOSED: 'verify' in '{path}' must be a JSON object.")
            for k, v in verify_obj.items():
                if v is not None and str(v).strip():
                    cfg.verify[str(k)] = str(v).strip()

        for k, v in data.items():
            if k in ("extra_redact_patterns", "extra_blocked_paths", "allow_redact_paths", "verify"):
                continue
            if v is not None and (not isinstance(v, str) or v.strip()):
                cfg.merged[k] = v.strip() if isinstance(v, str) else v

    return cfg


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def validate_safe_token(value: str, field_name: str, pattern: str) -> str:
    val = (value or "").strip()
    if not val or not re.fullmatch(pattern, val):
        raise ConfigError(f"Invalid {field_name}: '{val}'.")
    return val


def validate_branch_name(branch: str, field_name: str = "branch") -> str:
    val = (branch or "").strip()
    if (
        not val
        or val.startswith("-")
        or ".." in val
        or val.endswith(".")
        or val.endswith("/")
        or val.startswith("/")
        or "//" in val
        or any(ch in val for ch in " \t\r\n~^:?*[\\]&|;%$`'\"<>")
    ):
        raise ConfigError(f"Invalid or unsafe {field_name}: '{val}'.")
    return val


def validate_sha(sha: str, field_name: str = "sha") -> str:
    return validate_safe_token(sha, field_name, r"[0-9a-fA-F]{7,40}").lower()


def validate_session_id(session: str) -> str:
    return validate_safe_token(session, "session", r"(?:orca_session_id:)?[A-Za-z0-9][A-Za-z0-9:._-]{3,127}")


def validate_issue_number(issue: str) -> str:
    return validate_safe_token(issue, "issue_number", r"\d{1,10}")


def resolve_orca_exe() -> str | None:
    env_override = os.environ.get("ORCA_EXE", "").strip()
    if env_override and Path(env_override).is_file():
        return env_override

    found = shutil.which("orca")
    if found:
        norm = found.replace("/", "\\").lower()
        if not norm.endswith("\\programs\\orca\\orca.exe"):
            return found

    candidates: list[Path] = []
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA", "")
        prog_files = os.environ.get("ProgramFiles", r"C:\Program Files")
        if local_app:
            candidates.append(Path(local_app) / "Programs" / "orca" / "resources" / "bin" / "orca.exe")
        candidates.append(Path(prog_files) / "orca" / "resources" / "bin" / "orca.exe")
        candidates.append(Path.home() / ".local" / "bin" / "orca.exe")
    elif sys.platform == "darwin":
        candidates.extend([
            Path("/Applications/Orca.app/Contents/Resources/bin/orca"),
            Path("/usr/local/bin/orca"),
            Path("/opt/homebrew/bin/orca"),
            Path.home() / ".local" / "bin" / "orca",
        ])
    else:
        candidates.extend([
            Path.home() / ".local" / "bin" / "orca",
            Path("/usr/local/bin/orca"),
            Path("/usr/bin/orca"),
        ])

    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return None


def resolve_gh_exe() -> str | None:
    found = shutil.which("gh")
    if found:
        return found
    candidates: list[Path] = []
    if sys.platform == "win32":
        candidates.append(Path(r"C:\Program Files\GitHub CLI\gh.exe"))
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            candidates.append(Path(local_app) / "Programs" / "GitHub CLI" / "gh.exe")
    elif sys.platform == "darwin":
        candidates.extend([Path("/opt/homebrew/bin/gh"), Path("/usr/local/bin/gh")])
    else:
        candidates.extend([Path("/usr/bin/gh"), Path("/usr/local/bin/gh")])
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return None


class RepoLock:
    """Simple cross-platform exclusive lockfile inside git_common_dir."""

    def __init__(self, git_common_dir: Path, name: str = "gemini2orca.lock", stale_seconds: int = 1800) -> None:
        self.lock_path = git_common_dir / name
        self.stale_seconds = stale_seconds
        self._acquired = False

    def __enter__(self) -> "RepoLock":
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        for attempt in range(2):
            try:
                fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump({"pid": os.getpid(), "created_at": time.time()}, fh)
                self._acquired = True
                return self
            except FileExistsError:
                if attempt == 0 and self._is_stale():
                    try:
                        self.lock_path.unlink(missing_ok=True)
                        continue
                    except Exception:
                        pass
                raise Gemini2OrcaError(
                    f"Another Gemini2Orca operation holds lock '{self.lock_path}'. "
                    "Wait for it to finish or remove the stale lock file if no process is running."
                )
        return self

    def _is_stale(self) -> bool:
        try:
            st = self.lock_path.stat()
            if (time.time() - st.st_mtime) > self.stale_seconds:
                return True
        except Exception:
            return False
        return False

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._acquired:
            try:
                self.lock_path.unlink(missing_ok=True)
            except Exception:
                pass
            self._acquired = False
