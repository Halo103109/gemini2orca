"""Shared cross-platform utilities for Gemini2Orca (pure Python 3 stdlib).

Security invariants:
- Never executes external commands through a shell (always shell=False with argv list).
- Refuses to run bridge logic using a Python interpreter located inside the target repo.
- Fail-closed on malformed JSON configs or invalid custom regex patterns.
- Resolves real Git directories via --git-dir / --git-common-dir (worktree & submodule safe).
- Strips credentials from URLs and subprocess diagnostics before logging or printing.
- Every Git call uses literal pathspecs, an empty hooks directory, a scrubbed GIT_* environment,
  no credential prompts, a closed stdin and a bounded timeout.
"""

from __future__ import annotations

import atexit
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit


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


def _path_is_inside(path: Path, root: Path) -> bool:
    try:
        Path(os.path.normcase(str(path))).relative_to(Path(os.path.normcase(str(root))))
        return True
    except ValueError:
        return False


def ensure_trusted_python(repo_root: Path) -> None:
    """Refuse to run bridge scripts with an interpreter or virtualenv located inside the target repo.

    A POSIX venv interpreter is a symlink to the host Python, so the *unresolved* executable and the
    venv prefixes must be checked as well as the resolved path. This only guards against misuse:
    `site`/`.pth` code in a virtualenv runs before this function can. The real trust boundary is the
    caller starting the script with the host Python in isolated mode (`-I`).
    """
    if os.environ.get("GEMINI2ORCA_ALLOW_REPO_PYTHON") == "1":
        return
    root = repo_root.resolve()
    for raw in (sys.executable, sys.prefix, sys.exec_prefix):
        if not raw:
            continue
        lexical = Path(os.path.abspath(raw))
        for candidate in (lexical, lexical.parent.resolve() / lexical.name, lexical.resolve()):
            if _path_is_inside(candidate, root):
                raise SecurityError(
                    "SECURITY ABORT: Refusing to run Gemini2Orca bridge scripts using a Python "
                    f"interpreter or virtualenv inside the target repository ({candidate}). Run with a "
                    "trusted system Python (`py -3 -I` on Windows or `python3 -I` on macOS/Linux)."
                )


# ---------------------------------------------------------------------------
# Diagnostics hygiene
# ---------------------------------------------------------------------------

_URL_USERINFO_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]{0,30}://)[^/\s\"'<>]*@")
_SENSITIVE_PARAM_RE = re.compile(
    r"([?&#;][A-Za-z0-9_.-]{0,40}?(?:token|secret|passwd|password|pwd|key|auth|signature|sig|credential|jwt|code)"
    r"[A-Za-z0-9_.-]{0,20}=)[^&#;\s\"']+",
    re.IGNORECASE,
)
_DIAGNOSTIC_TOKEN_RE = re.compile(
    r"(?:gh[pousr]_|github_pat_|glpat-|xox[abeoprs]-|sk-|[sr]k_(?:live|test)_)[A-Za-z0-9_-]{10,}"
    r"|(?<=bearer )[A-Za-z0-9._~+/=-]{8,}",
    re.IGNORECASE,
)


def redact_diagnostics(text: str) -> str:
    """Mask URL userinfo, sensitive query/fragment parameters and bare tokens in diagnostic text."""
    if not text:
        return ""
    out = _URL_USERINFO_RE.sub(r"\1***@", text)
    out = _SENSITIVE_PARAM_RE.sub(r"\1***", out)
    return _DIAGNOSTIC_TOKEN_RE.sub("***", out)


def safe_display(text: str) -> str:
    """Escape terminal control and bidi characters in untrusted remote text (keeps tab and newline)."""
    return "".join(
        ch
        if ch in "\t\n" or unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Zl", "Zp")
        else (f"\\x{ord(ch):02x}" if ord(ch) < 0x100 else f"\\u{ord(ch):04x}")
        for ch in text
    )


# ---------------------------------------------------------------------------
# Subprocess execution
# ---------------------------------------------------------------------------

DEFAULT_TIMEOUT_SECONDS = 600.0
_WINDOWS_MAX_COMMAND_LINE = 32_000


def _default_timeout() -> float:
    raw = os.environ.get("GEMINI2ORCA_CMD_TIMEOUT", "").strip()
    if not raw:
        return DEFAULT_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    if not 0 < value < float("inf"):
        raise ConfigError("GEMINI2ORCA_CMD_TIMEOUT must be a positive number of seconds.")
    return value


def run_cmd(
    argv: list[str],
    *,
    cwd: Path | str | None = None,
    check: bool = False,
    binary: bool = False,
    input_data: str | bytes | None = None,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
) -> Any:
    """Run an external command directly via argv list (never shell=True), non-interactive and bounded."""
    if env is None:
        run_env = os.environ.copy()
        run_env.setdefault("LC_ALL", "C.UTF-8")
        run_env["GIT_TERMINAL_PROMPT"] = "0"
    else:
        run_env = env
    limit = timeout if timeout is not None else _default_timeout()

    if sys.platform == "win32":
        length = len(subprocess.list2cmdline(argv).encode("utf-16-le")) // 2
        if length > _WINDOWS_MAX_COMMAND_LINE:
            raise Gemini2OrcaError(
                f"Command line for '{argv[0]}' is too long for Windows ({length} characters). Shorten the message."
            )

    kwargs: dict[str, Any] = {
        "cwd": str(cwd) if cwd is not None else None,
        "capture_output": True,
        "shell": False,
        "env": run_env,
        "timeout": limit,
    }
    if input_data is None:
        kwargs["stdin"] = subprocess.DEVNULL
    else:
        kwargs["input"] = input_data
    if not binary:
        kwargs.update(text=True, encoding="utf-8", errors="replace")

    try:
        proc = subprocess.run(argv, **kwargs)
    except subprocess.TimeoutExpired as exc:
        raise Gemini2OrcaError(
            f"Command timed out after {limit:g}s: {argv[0]}. "
            "Check network/credential prompts, or raise GEMINI2ORCA_CMD_TIMEOUT."
        ) from exc
    except OSError as exc:
        raise Gemini2OrcaError(f"Cannot run '{argv[0]}': {exc.strerror or exc}") from exc

    if check and proc.returncode != 0:
        raw = proc.stderr.strip() or proc.stdout.strip()
        detail = raw.decode("utf-8", errors="replace") if binary else raw
        raise Gemini2OrcaError(
            f"Command failed (exit {proc.returncode}): {argv[0]}: {safe_display(redact_diagnostics(detail))}"
        )
    if binary:
        return proc
    return RunResult(returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)


_EMPTY_HOOKS_DIR = ""

# Inherited variables that would silently redirect Git to another repository, index or object store,
# or change how paths and diffs are interpreted.
_SCRUBBED_GIT_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_PREFIX",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_EXTERNAL_DIFF",
    "GIT_DIFF_OPTS",
    "GIT_LITERAL_PATHSPECS",
    "GIT_GLOB_PATHSPECS",
    "GIT_NOGLOB_PATHSPECS",
    "GIT_ICASE_PATHSPECS",
    "GIT_REPLACE_REF_BASE",
)


def _empty_hooks_dir() -> str:
    """Private empty directory used as core.hooksPath so repository hooks can never run."""
    global _EMPTY_HOOKS_DIR
    if not _EMPTY_HOOKS_DIR or not os.path.isdir(_EMPTY_HOOKS_DIR):
        _EMPTY_HOOKS_DIR = tempfile.mkdtemp(prefix="g2o_nohooks_")
        atexit.register(shutil.rmtree, _EMPTY_HOOKS_DIR, ignore_errors=True)
    return _EMPTY_HOOKS_DIR.replace("\\", "/")


def git_argv(repo_dir: Path, args: list[str]) -> list[str]:
    return [
        "git",
        "--literal-pathspecs",
        "-C",
        str(repo_dir),
        "-c",
        "core.quotepath=false",
        "-c",
        "color.ui=false",
        "-c",
        f"core.hooksPath={_empty_hooks_dir()}",
        *args,
    ]


def git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() not in _SCRUBBED_GIT_ENV}
    env.setdefault("LC_ALL", "C.UTF-8")
    env["GIT_TERMINAL_PROMPT"] = "0"
    # `git replace` would let a scan read a substitute object while push sends the original one.
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    if extra:
        env.update(extra)
    return env


def run_git(
    repo_dir: Path,
    args: list[str],
    *,
    check: bool = True,
    binary: bool = False,
    input_data: str | bytes | None = None,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
) -> Any:
    try:
        return run_cmd(
            git_argv(repo_dir, args),
            check=check,
            binary=binary,
            input_data=input_data,
            env=git_env(env),
            timeout=timeout,
        )
    except GitError:
        raise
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
    """Return the checked-out branch name, or 'HEAD' when detached (never ambiguous with tags)."""
    res = run_git(repo_root, ["symbolic-ref", "-q", "HEAD"], check=False)
    ref = res.stdout.strip()
    if res.returncode == 0 and ref.startswith("refs/heads/"):
        return ref[len("refs/heads/") :]
    return "HEAD"


def get_head_sha(repo_root: Path) -> str:
    res = run_git(repo_root, ["rev-parse", "--verify", "HEAD^{commit}"], check=True)
    return res.stdout.strip()


def list_git_remotes(repo_root: Path) -> dict[str, dict[str, Any]]:
    """Return {name: {'fetch', 'push', 'fetch_urls', 'push_urls'}} with every configured URL preserved."""
    res = run_git(repo_root, ["remote"], check=False)
    remotes: dict[str, dict[str, Any]] = {}
    if res.returncode != 0:
        return remotes

    def _urls(name: str, *flags: str) -> list[str]:
        got = run_git(repo_root, ["remote", "get-url", "--all", *flags, name], check=False)
        return [u for u in got.stdout.splitlines() if u.strip()] if got.returncode == 0 else []

    for name in res.stdout.splitlines():
        if not name.strip():
            continue
        fetch_urls = _urls(name)
        push_urls = _urls(name, "--push")
        remotes[name] = {
            "fetch": fetch_urls[0] if fetch_urls else "",
            "push": push_urls[0] if push_urls else "",
            "fetch_urls": fetch_urls,
            "push_urls": push_urls,
        }
    return remotes


def remote_identity(url: str) -> str:
    """Normalize a remote URL to 'host/path' so https/ssh spellings of one repository compare equal."""
    slug = parse_github_slug(url)
    if slug:
        return f"github.com/{slug.lower()}"
    cleaned = url.strip()

    def _path(raw: str) -> str:
        trimmed = raw.replace("\\", "/").rstrip("/")
        return trimmed[:-4] if trimmed.endswith(".git") else trimmed

    if "://" in cleaned:
        parts = urlsplit(cleaned)
        path = _path(unquote(parts.path))
        if parts.scheme.lower() == "file":
            return path.lstrip("/") if re.match(r"^/[A-Za-z]:", path) else path
        return f"{(parts.hostname or '').lower()}/{path.lstrip('/')}"
    m = re.match(r"^(?:[^@/\s]+@)?([^:/\\\s]{2,}):(.+)$", cleaned)
    if m:
        return f"{m.group(1).lower()}/{_path(m.group(2)).lstrip('/')}"
    return _path(cleaned)


def assert_single_verifiable_push_target(mirror: dict[str, Any]) -> None:
    """Refuse remotes where a push could land somewhere the post-push check does not look."""
    name = mirror.get("remote", "")
    push_urls = mirror.get("push_urls") or []
    if len(push_urls) != 1:
        raise ConfigError(
            f"Mirror remote '{name}' must have exactly one push URL (found {len(push_urls)}). "
            f"Inspect `git remote get-url --all --push {name}` and keep a single target."
        )
    fetch_url = mirror.get("fetch_url", "")
    if remote_identity(fetch_url) != remote_identity(push_urls[0]):
        raise ConfigError(
            f"Mirror remote '{name}' fetches from {strip_url_credentials(fetch_url)} but pushes to "
            f"{strip_url_credentials(push_urls[0])}. Fetch and push must be the same repository."
        )


def strip_url_credentials(url: str) -> str:
    """Mask embedded user/password/token (userinfo, query, fragment) in any URL before displaying."""
    if not url:
        return ""
    # SCP-style user:pass@host:path has no scheme for redact_diagnostics to anchor on.
    masked = url if "://" in url else re.sub(r"^([^/\s:@]+):([^/\s@]+)@", "***@", url)
    return redact_diagnostics(masked)


def parse_github_slug(url: str) -> str:
    """Extract 'owner/repo' from a GitHub HTTPS or SSH URL; return '' if not GitHub."""
    if not url:
        return ""
    cleaned = url.strip().rstrip("/")
    # HTTPS or SSH URL with scheme
    m = re.match(
        r"^(?:https?|ssh)://(?:[^/\s@]+@)?(?:ssh\.|www\.)?github\.com(?::\d+)?/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?$",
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
) -> dict[str, Any]:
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

    def _entry(name: str, mode: str) -> dict[str, Any]:
        urls = remotes[name]
        fetch_url = urls.get("fetch", "")
        push_url = urls.get("push") or fetch_url
        slug = parse_github_slug(push_url) or parse_github_slug(fetch_url)
        return {
            "remote": name,
            "slug": slug,
            "fetch_url": fetch_url,
            "push_url": push_url,
            "push_urls": urls.get("push_urls") or [],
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
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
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


_STRING_CONFIG_KEYS = frozenset({
    "orca_env", "orca_repo", "github_repo", "agent", "label",
    "mirror_remote", "github_remote", "mirror_branch",
    "local_branch", "base_branch", "mirror_base_branch", "github_branch",
    "mirror_git_name", "mirror_git_email",
    "dispatch_extra_instructions", "approve_extra_instructions",
})


def _validate_watch_paths(value: Any, source_path: Path) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ConfigError(f"FAIL-CLOSED: 'watch_paths' in '{source_path}' must be a JSON object of label -> regex.")
    for label, pattern in value.items():
        _validate_regex_list([pattern], f"watch_paths.{label}", source_path)
    return dict(value)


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
                if isinstance(v, (dict, list)):
                    raise ConfigError(f"FAIL-CLOSED: 'verify.{k}' in '{path}' must be a string.")
                if v is not None and str(v).strip():
                    cfg.verify[str(k)] = str(v).strip()

        for k, v in data.items():
            if k in ("extra_redact_patterns", "extra_blocked_paths", "allow_redact_paths", "verify"):
                continue
            if v is None:
                continue
            if k == "enable_gitleaks" and not isinstance(v, bool):
                raise ConfigError(
                    f"FAIL-CLOSED: 'enable_gitleaks' in '{path}' must be a JSON boolean (true/false), not {json.dumps(v)}."
                )
            if k == "watch_paths":
                v = _validate_watch_paths(v, path)
            if k in _STRING_CONFIG_KEYS and not isinstance(v, str):
                raise ConfigError(f"FAIL-CLOSED: '{k}' in '{path}' must be a JSON string.")
            if not isinstance(v, str) or v.strip():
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
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


PREVIEW_FILE_NAME = "gemini2orca-preview.json"


def read_json_record(path: Path, label: str) -> dict[str, Any] | None:
    """Read a tool-owned JSON object; None when absent, ConfigError when unreadable or corrupt."""
    if not os.path.lexists(path):
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"FAIL-CLOSED: Cannot parse {label} '{path}': {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"FAIL-CLOSED: {label} '{path}' must be a JSON object.")
    return data


def read_preview_state(git_dir: Path) -> dict[str, Any] | None:
    return read_json_record(git_dir / PREVIEW_FILE_NAME, "preview transaction")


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


def resolve_full_sha(sha: str, repo_root: Path, field_name: str = "sha") -> str:
    """Return a full commit SHA; abbreviations are accepted only if they resolve in the local repo."""
    val = validate_sha(sha, field_name)
    if len(val) == 40:
        return val
    res = run_git(repo_root, ["rev-parse", "--verify", "--quiet", f"{val}^{{commit}}"], check=False)
    full = res.stdout.strip().lower()
    if res.returncode != 0 or len(full) != 40 or not full.startswith(val):
        raise ConfigError(
            f"Invalid {field_name}: '{val}' is abbreviated and does not resolve to exactly one local commit. "
            "Pass the full 40-character SHA."
        )
    return full


def validate_cli_value(value: str, field_name: str, *, max_len: int = 200) -> str:
    """Validate free-form values handed to external CLIs so they can never be parsed as options."""
    val = (value or "").strip()
    if not val or val.startswith("-") or len(val) > max_len or any(ord(ch) < 32 for ch in val):
        raise ConfigError(
            f"Invalid {field_name}: {safe_display(val)!r} (must be non-empty, single-line and not start with '-')."
        )
    return val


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
            Path.home() / ".config" / "orca" / "cli" / "bin" / "orca",
            Path("/Applications/Orca.app/Contents/Resources/bin/orca"),
            Path("/usr/local/bin/orca"),
            Path("/opt/homebrew/bin/orca"),
            Path.home() / ".local" / "bin" / "orca",
        ])
    else:
        candidates.extend([
            Path.home() / ".config" / "orca" / "cli" / "bin" / "orca",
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


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        # os.kill(pid, 0) would deliver CTRL_C_EVENT on Windows, so query the process handle instead.
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED: exists but not ours
        try:
            code = ctypes.c_ulong()
            return not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == 259
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


class RepoLock:
    """Exclusive lockfile in git_common_dir, owned by a random token and bound to a live PID."""

    _held_tokens: set[str] = set()

    def __init__(self, git_common_dir: Path, name: str = "gemini2orca.lock", stale_seconds: int = 1800) -> None:
        self.lock_path = git_common_dir / name
        self.stale_seconds = stale_seconds
        self.token = ""

    def __enter__(self) -> "RepoLock":
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        if not self._try_create(self.lock_path):
            if not (self._break_stale_lock() and self._try_create(self.lock_path)):
                owner = self._read_owner() or {}
                raise Gemini2OrcaError(
                    f"Another Gemini2Orca operation holds lock '{self.lock_path}' "
                    f"(pid={owner.get('pid', 'unknown')}, host={owner.get('host', 'unknown')}). "
                    "Wait for it to finish, or delete the lock file only after confirming that process is gone."
                )
        return self

    def _try_create(self, path: Path) -> bool:
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return False
        except PermissionError:
            if sys.platform == "win32" and os.path.lexists(path):  # pending delete by the previous owner
                return False
            raise
        token = secrets.token_hex(16)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(
                {"pid": os.getpid(), "host": socket.gethostname(), "token": token, "created_at": time.time()}, fh
            )
        if path == self.lock_path:
            self.token = token
            RepoLock._held_tokens.add(token)
        return True

    def _read_owner(self) -> dict[str, Any] | None:
        try:
            data = json.loads(self.lock_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def _is_stale(self) -> bool:
        owner = self._read_owner()
        pid = owner.get("pid") if owner else None
        if isinstance(pid, int) and owner.get("host", socket.gethostname()) == socket.gethostname():
            if pid == os.getpid():
                # Same PID but a token we never issued: left behind by a dead process whose PID we reuse.
                return owner.get("token") not in RepoLock._held_tokens
            return not _pid_alive(pid)
        # Unreadable or foreign-host lock: liveness is unknowable, fall back to age.
        try:
            return (time.time() - self.lock_path.stat().st_mtime) > self.stale_seconds
        except OSError:
            return False

    def _break_stale_lock(self) -> bool:
        """Remove a dead owner's lock. A second exclusive file serializes competing takeovers."""
        if not os.path.lexists(self.lock_path):
            return True
        if not self._is_stale():
            return False
        breaker = self.lock_path.with_name(self.lock_path.name + ".takeover")
        if not self._try_create(breaker):
            raise Gemini2OrcaError(
                f"Another process is recovering the stale lock '{self.lock_path}'. Retry; if this persists, delete '{breaker}'."
            )
        try:
            if os.path.lexists(self.lock_path) and not self._is_stale():
                return False
            self.lock_path.unlink(missing_ok=True)
            return True
        finally:
            breaker.unlink(missing_ok=True)

    def __exit__(self, exc_type, exc, tb) -> None:
        if not self.token:
            return
        owner = self._read_owner()
        if owner and owner.get("token") == self.token:
            try:
                self.lock_path.unlink(missing_ok=True)
            except OSError as err:
                print(f"[WARN] Could not remove lock '{self.lock_path}': {err}", file=sys.stderr)
        else:
            print(f"[WARN] Lock '{self.lock_path}' is no longer owned by this process; left untouched.", file=sys.stderr)
        RepoLock._held_tokens.discard(self.token)
        self.token = ""
