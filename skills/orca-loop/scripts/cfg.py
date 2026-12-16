"""Configuration (global + project), the shared target resolver and the read-only v1 in-flight guard."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import gitx
from gitx import ConfigError, LoopError, Repo

GLOBAL_ENV = "ORCA_LOOP_CONFIG"
PROJECT_FILE = "orca-loop.local.json"  # in <git-common-dir>
PREVIEW_FILE = "orca-loop-preview.json"  # in <git-dir>: previews belong to one work tree
MIRROR_FILE = "orca-loop-mirror.json"  # in <git-common-dir>
MODES = ("single_github", "dual_remote")
STRING_KEYS = frozenset({
    "remote", "base_branch", "local_branch", "mode", "orca_env", "orca_repo", "agent", "model", "effort",
    "remote_test_cmd", "dispatch_extra_instructions", "gitleaks_config", "gitleaks_bin",
})
BOOL_KEYS = frozenset({"secret_scan", "warn_scan_disabled"})
LIST_KEYS = frozenset({"extra_redact_patterns", "extra_blocked_paths"})
VERIFY_KEYS = frozenset({"offline_cmd", "live_health_cmd", "backend_url", "frontend_url"})
LEGACY_SECURITY_KEYS = frozenset({"enable_gitleaks", "allow_redact_paths", "replace_allow_redact_paths"})
LEGACY_KEYS = LEGACY_SECURITY_KEYS | {
    "mirror_remote", "github_remote", "github_repo", "mirror_base_branch", "github_branch", "label",
    "watch_paths",
}


def _no_duplicates(pairs: list[tuple[str, object]]) -> dict:
    obj: dict = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate key {key!r}")
        obj[key] = value
    return obj


def read_json(path: Path, label: str) -> dict | None:
    """Strict JSON object from `path`, None when absent; ConfigError when unreadable, invalid or duplicated."""
    if not os.path.lexists(path):
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_no_duplicates)
    except (OSError, ValueError) as exc:
        raise ConfigError(f"FAIL-CLOSED: {label} '{path}' is unreadable or not valid JSON: {exc}") from None
    if not isinstance(data, dict):
        raise ConfigError(f"FAIL-CLOSED: {label} '{path}' must contain a JSON object.")
    return data


@dataclass
class Config:
    global_path: Path
    project_path: Path
    values: dict[str, str] = field(default_factory=dict)
    sources: dict[str, str] = field(default_factory=dict)
    extra_redact_patterns: list[re.Pattern] = field(default_factory=list)
    extra_blocked_paths: list[re.Pattern] = field(default_factory=list)
    gitleaks_config: Path | None = None
    gitleaks_bin: Path | None = None
    secret_scan: bool = True
    warn_scan_disabled: bool = True
    verify: dict[str, str] = field(default_factory=dict)  # local verification hints, project over global
    legacy_keys: list[str] = field(default_factory=list)

    def get(self, key: str) -> str:
        return self.values.get(key, "")


def global_path() -> Path:
    explicit = os.environ.get(GLOBAL_ENV, "").strip()
    if explicit:
        return Path(os.path.expanduser(explicit))
    return Path.home() / ".config" / "orca-loop" / "config.local.json"


def legacy_global_paths() -> tuple[Path, ...]:
    """Previous gemini2orca global config locations, no longer read: doctor reports them with a migration hint."""
    return (
        Path.home() / ".gemini" / "config" / "gemini2orca.local.json",
        Path.home() / ".config" / "gemini2orca" / "config.local.json",
    )


def load(repo: Repo) -> Config:
    conf = Config(global_path(), repo.common_dir / PROJECT_FILE)
    if os.environ.get(GLOBAL_ENV, "").strip() and not os.path.lexists(conf.global_path):
        raise ConfigError(f"FAIL-CLOSED: {GLOBAL_ENV} points to '{conf.global_path}', which does not exist.")
    for label, path in (("global config", conf.global_path), ("project config", conf.project_path)):
        data = read_json(path, label)
        if data is not None:
            _merge(conf, label, path, data)
    if conf.get("mode") and conf.get("mode") not in MODES:
        raise ConfigError(f"FAIL-CLOSED: 'mode' must be one of {', '.join(MODES)}.")
    for key in ("base_branch", "local_branch"):
        if conf.get(key):
            gitx.branch_name(conf.get(key), key)
    return conf


def _merge(conf: Config, label: str, path: Path, data: dict) -> None:
    for key, value in data.items():
        where = f"'{key}' in {label} '{path}'"
        if key in LEGACY_KEYS:
            conf.legacy_keys.append(f"{label}: {key}")
        elif key == "verify":
            _merge_verify(conf, where, value)
        elif key in BOOL_KEYS:
            if not isinstance(value, bool):
                raise ConfigError(f"FAIL-CLOSED: {where} must be a JSON boolean (true or false).")
            setattr(conf, key, value)
            conf.sources[key] = label
        elif key in LIST_KEYS:
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise ConfigError(f"FAIL-CLOSED: {where} must be a list of strings.")
            flags = re.IGNORECASE if key == "extra_blocked_paths" else 0
            try:
                getattr(conf, key).extend(re.compile(item, flags) for item in value)
            except re.error as exc:
                raise ConfigError(f"FAIL-CLOSED: {where} contains an invalid regex: {exc}") from None
        elif key not in STRING_KEYS:
            raise ConfigError(f"FAIL-CLOSED: unknown setting {where}.")
        elif not isinstance(value, str) or not value.strip():
            raise ConfigError(f"FAIL-CLOSED: {where} must be a non-empty string.")
        elif key in ("gitleaks_config", "gitleaks_bin"):
            if label != "global config":
                raise ConfigError(f"FAIL-CLOSED: '{key}' may only be set in the global config ({conf.global_path}).")
            target = Path(os.path.expanduser(value.strip()))
            resolved = target if target.is_absolute() else path.parent / target
            if not resolved.is_file():
                raise ConfigError(f"FAIL-CLOSED: {key} '{resolved}' does not exist.")
            setattr(conf, key, resolved)
            conf.sources[key] = label
        else:
            conf.values[key] = value.strip()
            conf.sources[key] = label


def _merge_verify(conf: Config, where: str, value: object) -> None:
    if not isinstance(value, dict):
        raise ConfigError(f"FAIL-CLOSED: {where} must be a JSON object.")
    for name, item in value.items():
        if name not in VERIFY_KEYS:
            raise ConfigError(f"FAIL-CLOSED: unknown setting 'verify.{name}' ({where}); use {', '.join(sorted(VERIFY_KEYS))}.")
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(f"FAIL-CLOSED: 'verify.{name}' ({where}) must be a non-empty string.")
        conf.verify[name] = item.strip()


@dataclass
class Targets:
    mode: str
    remote: str
    base_branch: str
    local_branch: str
    sources: dict[str, str]


def resolve(repo: Repo, conf: Config, args) -> Targets:
    """One resolver for every command: CLI > project config > global config > discovered value > default."""
    sources: dict[str, str] = {}

    def pick(key: str, cli: str, *fallbacks: tuple[str, str]) -> str:
        for value, source in ((cli, "cli"), (conf.get(key), conf.sources.get(key, "")), *fallbacks):
            if value:
                sources[key] = source
                return value
        return ""

    remotes = gitx.out(repo.root, "remote").split()
    remote = pick("remote", getattr(args, "remote", ""), (remotes[0] if len(remotes) == 1 else "", "sole git remote"))
    if not remote:
        raise ConfigError(
            f"Cannot choose a remote among {', '.join(remotes) or 'none'}: pass --remote or set 'remote' in {conf.project_path}."
        )
    if remote not in remotes:
        raise ConfigError(f"Remote '{remote}' is not configured in {repo.root}.")
    remote_head = gitx.out(repo.root, "symbolic-ref", "-q", "--short", f"refs/remotes/{remote}/HEAD", check=False)
    base = pick(
        "base_branch", getattr(args, "base_branch", ""),
        (remote_head.removeprefix(f"{remote}/") if remote_head.startswith(f"{remote}/") else "", f"{remote}/HEAD"),
        ("main", "default"),
    )
    local = pick(
        "local_branch", getattr(args, "local_branch", ""), (gitx.current_branch(repo), "current branch"), ("main", "default"),
    )
    mirrored = "dual_remote" if (repo.common_dir / MIRROR_FILE).exists() else ""
    mode = pick("mode", "", (mirrored, "mirror state"), ("single_github", "default"))
    return Targets(mode, remote, gitx.branch_name(base, "base branch"), gitx.branch_name(local, "local branch"), sources)


def legacy_state(repo: Repo) -> list[Path]:
    """Legacy gemini2orca / g2o transaction files still present (read-only: never edited automatically)."""
    paths = (
        repo.git_dir / "gemini2orca-preview.json", repo.common_dir / "gemini2orca-pull.json",
        repo.common_dir / "gemini2orca.lock", repo.git_dir / "g2o-preview.json", repo.common_dir / "g2o.lock",
    )
    return [path for path in paths if os.path.lexists(path)]


def preview_state(repo: Repo) -> dict | None:
    return read_json(repo.git_dir / PREVIEW_FILE, "preview state")


def mirror_state(repo: Repo) -> dict:
    return read_json(repo.common_dir / MIRROR_FILE, "mirror state") or {}


def refuse_busy(repo: Repo) -> None:
    """Write commands start only when no legacy transaction, preview or pending mirror pull is in flight."""
    found = legacy_state(repo)
    if found:
        raise LoopError(
            f"A legacy transaction is still in flight ({', '.join(map(str, found))}). Finish or discard it first; "
            "orca-loop never edits legacy state files."
        )
    if os.path.lexists(repo.git_dir / PREVIEW_FILE):
        raise LoopError(f"A preview is active ({repo.git_dir / PREVIEW_FILE}). Run `land` or `discard` first.")
    if mirror_state(repo).get("pending_anchor"):
        raise LoopError("A mirror pull is pending. Finish it with `mirror mark-synced` or undo it with `mirror abort`.")
