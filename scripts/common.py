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
import stat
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
    # Where global_path came from: "env" (GEMINI2ORCA_CONFIG), "user-config", "legacy-gemini" or "default".
    global_source: str = "default"
    # True when the project config set `replace_allow_redact_paths` and dropped the inherited global list.
    allow_redact_paths_replaced: bool = False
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


def is_python_isolated() -> bool:
    """True when the interpreter was started with `-I` (no user site, no PYTHON* variables, no script dir)."""
    return bool(sys.flags.isolated)


def is_repo_python_override_enabled() -> bool:
    """True when GEMINI2ORCA_ALLOW_REPO_PYTHON=1 disables the repository-interpreter guard."""
    return os.environ.get("GEMINI2ORCA_ALLOW_REPO_PYTHON") == "1"


def ensure_trusted_python(repo_root: Path) -> None:
    """Refuse to run bridge scripts with an interpreter or virtualenv located inside the target repo.

    A POSIX venv interpreter is a symlink to the host Python, so the *unresolved* executable and the
    venv prefixes must be checked as well as the resolved path. This only guards against misuse:
    `site`/`.pth` code in a virtualenv runs before this function can. The real trust boundary is the
    caller starting the script with the host Python in isolated mode (`-I`).
    """
    if is_repo_python_override_enabled():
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


_TERMINAL_ACTIVE_CATEGORIES = ("Cc", "Cf", "Cs", "Zl", "Zp")


def safe_display(text: str) -> str:
    """Escape terminal control and bidi characters in untrusted remote text (keeps tab and newline).

    For human-readable output only: the `\\xNN` escapes it produces are not valid JSON. Machine-readable
    output goes through `safe_json_dumps` instead.
    """
    return "".join(
        ch
        if ch in "\t\n" or unicodedata.category(ch) not in _TERMINAL_ACTIVE_CATEGORIES
        else (f"\\x{ord(ch):02x}" if ord(ch) < 0x100 else f"\\u{ord(ch):04x}")
        for ch in text
    )


def _json_escape_char(ch: str) -> str:
    code = ord(ch)
    if code <= 0xFFFF:
        return f"\\u{code:04x}"
    code -= 0x10000
    return f"\\u{0xD800 + (code >> 10):04x}\\u{0xDC00 + (code & 0x3FF):04x}"


def safe_json_dumps(data: Any, *, indent: int | None = 2) -> str:
    """Serialize JSON for a terminal: valid JSON, readable CJK, no terminal-active characters.

    json.dumps already escapes C0 controls; C1 controls (e.g. U+0085), bidi/format characters and line or
    paragraph separators are escaped as JSON `\\uXXXX` sequences, which keeps the document parseable.
    Outside strings JSON only uses ASCII, so the replacement can never touch structure.
    """
    text = json.dumps(data, ensure_ascii=False, indent=indent)
    return "".join(
        _json_escape_char(ch)
        if ch == "\x7f" or (not ch.isascii() and unicodedata.category(ch) in _TERMINAL_ACTIVE_CATEGORIES)
        else ch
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
    for index, arg in enumerate(argv):
        if "\x00" in str(arg):
            name = safe_display(str(argv[0])) if argv else "<empty>"
            raise ConfigError(
                f"Argument #{index} for '{name}' contains a NUL byte, which no operating system can pass to a "
                "program. Remove the NUL character from the input (file names, messages or configuration)."
            )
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
        # A repository-configured fsmonitor hook is an arbitrary program that status/diff would start.
        "-c",
        "core.fsmonitor=false",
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


_DEFAULT_PORTS = {"http": 80, "https": 443, "ssh": 22, "git+ssh": 22, "ssh+git": 22, "git": 9418}


def _local_repo_identity(raw: str) -> str:
    """Identity of a local repository path: the real directory Git would open.

    `.git` is not stripped textually: `/x/app` and `/x/app.git` are different repositories unless Git would
    resolve the first one to the second (it tries `<path>.git` only when `<path>` does not exist).
    """
    path = os.path.expanduser(raw)
    if not os.path.exists(path) and os.path.exists(path + ".git"):
        path += ".git"
    resolved = os.path.realpath(path).replace("\\", "/").rstrip("/") or "/"
    return os.path.normcase(resolved) if sys.platform == "win32" else resolved


def remote_identity(url: str) -> str:
    """Normalize a remote URL so https/ssh spellings of one repository compare equal.

    GitHub URLs become 'github.com/owner/repo'. Other network URLs become 'host[:port]/path' with a
    trailing `.git` removed and the scheme's default port dropped (a non-default port names another
    service). Local paths and file:// URLs compare by their real directory.
    """
    slug = parse_github_slug(url)
    if slug:
        return f"github.com/{slug.lower()}"
    cleaned = url.strip()

    def _net_path(raw: str) -> str:
        trimmed = raw.replace("\\", "/").rstrip("/")
        return trimmed[:-4] if trimmed.endswith(".git") else trimmed

    if "://" in cleaned:
        parts = urlsplit(cleaned)
        scheme = parts.scheme.lower()
        if scheme == "file":
            path = unquote(parts.path)
            if re.match(r"^/[A-Za-z]:", path):
                path = path[1:]
            return _local_repo_identity(path)
        try:
            port = parts.port
            host = (parts.hostname or "").lower()
        except ValueError:  # malformed port: keep it verbatim so it never equals a well-formed URL
            port, host = None, parts.netloc.rpartition("@")[2].lower()
        if port is not None and port != _DEFAULT_PORTS.get(scheme):
            host = f"{host}:{port}"
        return f"{host}/{_net_path(unquote(parts.path)).lstrip('/')}"
    m = re.match(r"^(?:[^@/\s]+@)?([^:/\\\s]{2,}):(.+)$", cleaned)
    if m:
        return f"{m.group(1).lower()}/{_net_path(m.group(2)).lstrip('/')}"
    return _local_repo_identity(cleaned)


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


SYNC_STATE_FILE_NAME = "github-sync-state.json"

# Values of the `*_source` fields of SyncTargets.
SOURCE_CLI, SOURCE_CONFIG, SOURCE_SYNC_STATE, SOURCE_DEFAULT = "cli", "config", "sync-state", "default"


@dataclass
class SyncTargets:
    """Mirror remote, local branch and mirror base branch, each with where its value came from."""

    mirror: dict[str, Any]
    local_branch: str
    local_branch_source: str
    mirror_base_branch: str
    mirror_base_branch_source: str
    mirror_remote_source: str
    # Human-readable origin of a "default" value, e.g. "remote HEAD (github/HEAD)" or "local branch".
    mirror_base_branch_detail: str = ""
    state: dict[str, Any] = field(default_factory=dict)

    @property
    def mirror_remote(self) -> str:
        return str(self.mirror.get("remote") or "")


def read_sync_state(git_common_dir: Path) -> dict[str, Any]:
    """The anchors sync_mirror.py keeps in <git-common-dir>/github-sync-state.json ({} when absent)."""
    return read_json_record(git_common_dir / SYNC_STATE_FILE_NAME, "sync state") or {}


def remote_head_branch(repo_root: Path, remote: str) -> str:
    """Default branch recorded locally for `remote` (refs/remotes/<remote>/HEAD); '' when unknown. Offline."""
    if not remote:
        return ""
    res = run_git(repo_root, ["symbolic-ref", "--quiet", f"refs/remotes/{remote}/HEAD"], check=False)
    prefix = f"refs/remotes/{remote}/"
    ref = res.stdout.strip()
    if res.returncode != 0 or not ref.startswith(prefix):
        return ""
    try:
        return validate_branch_name(ref[len(prefix) :], "remote HEAD branch")
    except ConfigError:
        return ""


def _first_with_source(*candidates: tuple[Any, str]) -> tuple[str, str]:
    for value, source in candidates:
        if value is not None and str(value).strip():
            return str(value).strip(), source
    return "", SOURCE_DEFAULT


def resolve_sync_targets(
    repo: RepoContext,
    cfg: LoadedConfig,
    *,
    cli_remote: str = "",
    cli_local_branch: str = "",
    cli_base_branch: str = "",
    current_branch: str | None = None,
    state: dict[str, Any] | None = None,
    strict_state_remote: bool = False,
) -> SyncTargets:
    """Resolve where feature branches start, identically for orca_handoff.py and sync_mirror.py.

    Priority for each value: CLI > config > github-sync-state.json > default. The recorded base branch is
    used only when the state was written for the same mirror remote. The default base branch is the
    remote's recorded HEAD (refs/remotes/<remote>/HEAD, no network access), then the local branch, whose
    own default is the current branch.
    """
    state = read_sync_state(repo.git_common_dir) if state is None else state
    if current_branch is None:
        current_branch = get_current_branch(repo.repo_root)

    preferred, remote_source = _first_with_source(
        (cli_remote, SOURCE_CLI),
        (cfg.merged.get("mirror_remote"), SOURCE_CONFIG),
        (cfg.merged.get("github_remote"), SOURCE_CONFIG),
        (state.get("github_remote"), SOURCE_SYNC_STATE),
    )
    try:
        mirror = discover_mirror_remote(repo.repo_root, preferred)
    except ConfigError:
        if remote_source != SOURCE_SYNC_STATE or strict_state_remote:
            raise
        # The remote recorded by an earlier sync was removed or renamed: rediscover instead of failing.
        preferred, remote_source = "", SOURCE_DEFAULT
        mirror = discover_mirror_remote(repo.repo_root, "")
    if not preferred:
        remote_source = SOURCE_DEFAULT
    remote = str(mirror.get("remote") or "")

    local_branch, local_source = _first_with_source(
        (cli_local_branch, SOURCE_CLI),
        (cfg.merged.get("local_branch"), SOURCE_CONFIG),
        (cfg.merged.get("base_branch"), SOURCE_CONFIG),
        (state.get("gitlab_branch"), SOURCE_SYNC_STATE),
        ("" if current_branch == "HEAD" else current_branch, SOURCE_DEFAULT),
        ("main", SOURCE_DEFAULT),
    )
    local_branch = validate_branch_name(local_branch, "local_branch")

    state_matches = bool(remote) and str(state.get("github_remote") or "").strip() == remote
    head_branch = remote_head_branch(repo.repo_root, remote)
    base, base_source = _first_with_source(
        (cli_base_branch, SOURCE_CLI),
        (cfg.merged.get("mirror_base_branch"), SOURCE_CONFIG),
        (cfg.merged.get("github_branch"), SOURCE_CONFIG),
        (cfg.merged.get("base_branch"), SOURCE_CONFIG),
        (state.get("github_branch") if state_matches else "", SOURCE_SYNC_STATE),
    )
    detail = ""
    if not base:
        base, base_source = (head_branch or local_branch), SOURCE_DEFAULT
        detail = f"remote HEAD ({remote}/HEAD)" if head_branch else "local branch"
    return SyncTargets(
        mirror=mirror,
        local_branch=local_branch,
        local_branch_source=local_source,
        mirror_base_branch=validate_branch_name(base, "mirror_base_branch"),
        mirror_base_branch_source=base_source,
        mirror_remote_source=remote_source,
        mirror_base_branch_detail=detail,
        state=state,
    )


def ls_remote_branch(repo_root: Path, target: str, branch: str) -> str:
    """Tip of refs/heads/<branch> on `target` (remote name or URL); '' when the remote answers without it.

    Raises GitError when the remote cannot be reached, so "missing" and "unknown" are never confused.
    """
    ref = f"refs/heads/{validate_branch_name(branch)}"
    res = run_git(repo_root, ["ls-remote", "--", target, ref], check=False)
    if res.returncode != 0:
        raise GitError(
            f"Cannot reach remote '{strip_url_credentials(target)}' (network or authentication failure): "
            f"{safe_display(redact_diagnostics((res.stderr or res.stdout).strip()))}"
        )
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == ref:
            return parts[0]
    return ""


class DuplicateKeyError(ValueError):
    """A JSON object repeats a key; json.loads would silently keep only the last value."""


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise DuplicateKeyError(f"duplicate key {json.dumps(key, ensure_ascii=False)}")
        obj[key] = value
    return obj


def loads_strict_json(text: str) -> Any:
    """json.loads that refuses duplicate object keys (`{"enable_gitleaks": true, "enable_gitleaks": false}`)."""
    return json.loads(text, object_pairs_hook=_reject_duplicate_keys)


def _read_json_strict(path: Path) -> dict[str, Any]:
    """Parse JSON config strictly; fail-closed on syntax error, duplicate key or non-object root."""
    try:
        data = loads_strict_json(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ConfigError(
            f"FAIL-CLOSED: Cannot parse config file '{path}': {exc}. "
            "Fix JSON syntax before running outbound or sync operations."
        ) from exc
    if not isinstance(data, dict):
        raise ConfigError(f"FAIL-CLOSED: Config file '{path}' must contain a JSON object.")
    return data


def config_file_present(path: Path, label: str = "config file") -> bool:
    """False only when nothing at all exists at `path`; anything unusable there fails closed.

    Uses lstat so a dangling symlink is seen (Path.exists() follows links and would report a missing file,
    silently dropping every rule the config was meant to enforce).
    """
    try:
        info = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as exc:
        raise ConfigError(f"FAIL-CLOSED: Cannot inspect {label} '{path}': {exc.strerror or exc}.") from exc
    if stat.S_ISLNK(info.st_mode):
        try:
            info = os.stat(path)
        except OSError as exc:
            raise ConfigError(
                f"FAIL-CLOSED: {label} '{path}' is a symlink whose target cannot be read ({exc.strerror or exc}). "
                "Fix or remove the link; it is never treated as absent."
            ) from exc
    if not stat.S_ISREG(info.st_mode):
        raise ConfigError(f"FAIL-CLOSED: {label} '{path}' exists but is not a regular file.")
    return True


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
    "orca_env", "orca_repo", "github_repo", "agent", "label", "gitleaks_config",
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


CONFIG_ENV_VAR = "GEMINI2ORCA_CONFIG"
PROJECT_CONFIG_NAME = "gemini2orca.local.json"
_LIST_CONFIG_KEYS = ("extra_redact_patterns", "extra_blocked_paths", "allow_redact_paths")
_BOOL_CONFIG_KEYS = ("enable_gitleaks", "replace_allow_redact_paths")
# Settings that decide how outbound content is checked; a repository-local file must not redirect them.
_GLOBAL_ONLY_KEYS = ("gitleaks_config",)


def global_config_candidates() -> list[tuple[str, Path]]:
    """Global config locations in priority order (shared by every host: Gemini CLI, Codex, Claude Code)."""
    home = Path.home()
    return [
        ("user-config", home / ".config" / "gemini2orca" / "config.local.json"),
        ("legacy-gemini", home / ".gemini" / "config" / "gemini2orca.local.json"),
    ]


def resolve_global_config_path() -> tuple[Path, str]:
    """Return (path, source) of the global config.

    GEMINI2ORCA_CONFIG (when non-empty) wins; otherwise the first candidate that exists in any form (a
    dangling link counts, so it fails closed instead of falling through to the next file); otherwise the
    preferred default location, reported with source "default".
    """
    explicit = os.environ.get(CONFIG_ENV_VAR, "").strip()
    if explicit:
        return Path(os.path.expanduser(explicit)), "env"
    candidates = global_config_candidates()
    for source, path in candidates:
        if os.path.lexists(path):
            return path, source
    return candidates[0][1], "default"


def load_global_config() -> tuple[Path, str, dict[str, Any] | None]:
    """(path, source, data or None when absent). An explicit GEMINI2ORCA_CONFIG must exist."""
    path, source = resolve_global_config_path()
    if not config_file_present(path, "global config"):
        if source == "env":
            raise ConfigError(
                f"FAIL-CLOSED: {CONFIG_ENV_VAR} points to '{path}', which does not exist. "
                f"Create it or unset {CONFIG_ENV_VAR}."
            )
        return path, source, None
    return path, source, _read_json_strict(path)


def load_config(git_common_dir: Path) -> LoadedConfig:
    """Load global and project local configs with strict fail-closed validation.

    List settings are concatenated (global first). A project sets `"replace_allow_redact_paths": true` to
    drop the inherited global `allow_redact_paths` and use only its own list.
    """
    global_path, global_source, global_data = load_global_config()
    project_path = git_common_dir / PROJECT_CONFIG_NAME
    cfg = LoadedConfig(global_path=global_path, project_path=project_path, global_source=global_source)
    project_data = _read_json_strict(project_path) if config_file_present(project_path, "project config") else None

    for is_project, path, data in ((False, global_path, global_data), (True, project_path, project_data)):
        if data is None:
            continue
        if is_project:
            cfg.project_loaded = True
            for key in _GLOBAL_ONLY_KEYS:
                if data.get(key) is not None:
                    raise ConfigError(
                        f"FAIL-CLOSED: '{key}' may only be set in the global config ({global_path}), not in '{path}'."
                    )
        else:
            cfg.global_loaded = True

        for key in _BOOL_CONFIG_KEYS:
            value = data.get(key)
            if value is not None and not isinstance(value, bool):
                raise ConfigError(
                    f"FAIL-CLOSED: '{key}' in '{path}' must be a JSON boolean (true/false), not {json.dumps(value)}."
                )

        lists = {key: _validate_regex_list(data.get(key), key, path) for key in _LIST_CONFIG_KEYS}
        if is_project and data.get("replace_allow_redact_paths") is True:
            cfg.allow_redact_paths.clear()
            cfg.allow_redact_paths_replaced = True
        cfg.extra_redact_patterns.extend(lists["extra_redact_patterns"])
        cfg.extra_blocked_paths.extend(lists["extra_blocked_paths"])
        cfg.allow_redact_paths.extend(lists["allow_redact_paths"])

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
            if k in _LIST_CONFIG_KEYS or k in ("verify", "replace_allow_redact_paths"):
                continue
            if v is None:
                continue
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
    """Accept only names `git check-ref-format --branch` accepts, minus shell/CLI-hostile characters."""
    val = (branch or "").strip()
    components = val.split("/")
    if (
        not val
        or val == "@"
        or val.startswith(("-", "/", "."))
        or val.endswith(("/", "."))
        or ".." in val
        or "//" in val
        or "/." in val
        or "@{" in val
        or any(part.endswith(".lock") for part in components)
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in val)
        or any(ch in val for ch in " ~^:?*[\\]&|;%$`'\"<>")
    ):
        raise ConfigError(f"Invalid or unsafe {field_name}: '{safe_display(val)}'.")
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


_WINDOWS_BATCH_SUFFIXES = (".cmd", ".bat")


def _is_windows_batch_wrapper(path: str) -> bool:
    return path.lower().endswith(_WINDOWS_BATCH_SUFFIXES)


def resolve_orca_exe() -> str | None:
    """Locate the Orca CLI.

    On Windows only a real `.exe` is accepted: a `.cmd`/`.bat` wrapper runs through cmd.exe, which cuts
    arguments at newlines and expands `%VAR%` inside the (multi-line) prompt, so it is refused.
    """
    windows = sys.platform == "win32"
    env_override = os.environ.get("ORCA_EXE", "").strip()
    if env_override:
        if windows and _is_windows_batch_wrapper(env_override):
            raise ConfigError(
                f"ORCA_EXE points to a batch wrapper ({env_override}). cmd.exe would truncate multi-line prompts "
                "and expand %VARIABLES% in them; point ORCA_EXE at orca.exe instead."
            )
        if Path(env_override).is_file():
            return env_override

    found_names = ("orca.exe", "orca") if windows else ("orca",)
    for name in found_names:
        found = shutil.which(name)
        if not found or (windows and _is_windows_batch_wrapper(found)):
            continue
        norm = found.replace("/", "\\").lower()
        if not norm.endswith("\\programs\\orca\\orca.exe"):
            return found

    candidates: list[Path] = []
    if windows:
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
    """Exclusive lockfile in git_common_dir, owned by a random token and bound to a live PID.

    Breaking a dead owner's lock is serialized by a second exclusive `<lock>.takeover` file. That file is
    itself recovered when its creator died mid-takeover (dead PID on this host) or it outlived
    `takeover_stale_seconds`, so a process killed at the wrong moment can never block every later run.
    """

    _held_tokens: set[str] = set()

    def __init__(
        self,
        git_common_dir: Path,
        name: str = "gemini2orca.lock",
        stale_seconds: int = 1800,
        takeover_stale_seconds: int = 120,
    ) -> None:
        self.lock_path = git_common_dir / name
        self.stale_seconds = stale_seconds
        self.takeover_stale_seconds = takeover_stale_seconds
        self.token = ""

    @property
    def takeover_path(self) -> Path:
        return self.lock_path.with_name(self.lock_path.name + ".takeover")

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

    @staticmethod
    def _read_record(path: Path) -> dict[str, Any] | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def _read_owner(self) -> dict[str, Any] | None:
        return self._read_record(self.lock_path)

    def _record_is_stale(self, path: Path, owner: dict[str, Any] | None, max_age: float) -> bool:
        pid = owner.get("pid") if owner else None
        if isinstance(pid, int) and owner.get("host", socket.gethostname()) == socket.gethostname():
            if pid == os.getpid():
                if path == self.lock_path:
                    # Same PID but a token we never issued: left behind by a dead process whose PID we reuse.
                    return owner.get("token") not in RepoLock._held_tokens
            elif not _pid_alive(pid):
                return True
            elif path == self.lock_path:
                return False
            # A live PID may have been reused by an unrelated process: a takeover never takes this long.
        # Unreadable or foreign-host record: liveness is unknowable, fall back to age.
        try:
            return (time.time() - path.stat().st_mtime) > max_age
        except OSError:
            return False

    def _is_stale(self) -> bool:
        return self._record_is_stale(self.lock_path, self._read_owner(), self.stale_seconds)

    def _recover_stale_takeover(self) -> bool:
        """Remove a takeover file abandoned by a dead or hung recoverer; True if it is gone now."""
        breaker = self.takeover_path
        owner = self._read_record(breaker)
        if not self._record_is_stale(breaker, owner, self.takeover_stale_seconds):
            return not os.path.lexists(breaker)
        # Re-read just before removal so a fresh takeover created in the meantime is left alone.
        current = self._read_record(breaker)
        if (current or {}).get("token") != (owner or {}).get("token"):
            return False
        try:
            breaker.unlink(missing_ok=True)
        except OSError:
            return False
        return True

    def _break_stale_lock(self) -> bool:
        """Remove a dead owner's lock. A second exclusive file serializes competing takeovers."""
        if not os.path.lexists(self.lock_path):
            return True
        if not self._is_stale():
            return False
        breaker = self.takeover_path
        if not self._try_create(breaker):
            if not (self._recover_stale_takeover() and self._try_create(breaker)):
                raise Gemini2OrcaError(
                    f"Another process is recovering the stale lock '{self.lock_path}'. Retry; it is cleared "
                    f"automatically once that process exits or after {self.takeover_stale_seconds}s."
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
