"""Unified path, text, and incremental-content sanitization engine for Gemini2Orca.

Fixes all Round-1/Round-2 P0 sanitization defects:
- Single case-insensitive path filter engine (no PS vs Python drift).
- Blocks root AND subdirectory .env* files plus high-risk key/credential files.
- Never uses \\b before/after Chinese or underscore-prefixed identifiers.
- Covers JSON/YAML colons, vendor tokens, JWT/Bearer, URL credentials, SCP SSH, private IPv4/IPv6.
- Never echoes matched secret plaintext in errors (strictly masked previews only).
- Supports scoped allowlist bound to (rule_id, path, sha256(line)) with explicit reason.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from common import ConfigError, SecurityError, run_cmd


# ---------------------------------------------------------------------------
# Path filtering (always case-insensitive)
# ---------------------------------------------------------------------------

DEFAULT_PUSH_BLOCKED_PATHS: tuple[str, ...] = (
    r"(^|/)\.env$",
    r"(^|/)\.env\.(?!example$|sample$|template$)",
    r"(^|/)secrets?/",
    r"(^|/)data/secrets/",
    r"(^|/)backend/wheels/",
    r"\.(whl|pem|key|p12|pfx|jks|keystore|tfstate|tfstate\.backup)$",
    r"(^|/)id_(rsa|dsa|ecdsa|ed25519)$",
    r"(^|/)\.(npmrc|pypirc|netrc)$",
    r"(^|/)credentials?(\.[^/]+)?\.json$",
)

DEFAULT_PULL_SKIPPED_EXTRA: tuple[str, ...] = (
    r"(^|/)\.stitch/",
)

# Files skipped during diff *content* scanning (never skipped from *path* blocking)
CONTENT_SCAN_SKIP_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(^|/)(package-lock\.json|pnpm-lock\.yaml|yarn\.lock|poetry\.lock|Cargo\.lock|go\.sum)$", re.IGNORECASE),
    re.compile(r"\.(svg|png|jpg|jpeg|gif|webp|ico|pdf|zip|tar|gz|woff2?|ttf|eot|exe|dll|so|dylib)$", re.IGNORECASE),
)

# High-risk file patterns highlighted during preview diff review
HIGH_RISK_PREVIEW_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(^|/)(Makefile|Dockerfile|docker-compose[^/]*\.ya?ml)$", re.IGNORECASE),
    re.compile(r"(^|/)(package\.json|pyproject\.toml|setup\.py|setup\.cfg|Cargo\.toml|go\.mod|pom\.xml)$", re.IGNORECASE),
    re.compile(r"(^|/)\.github/workflows/", re.IGNORECASE),
    re.compile(r"(^|/)(scripts?|tools?|bin)/", re.IGNORECASE),
    re.compile(r"(^|/)(alembic/versions|migrations|prisma/migrations|flyway)/", re.IGNORECASE),
    re.compile(r"(^|/)(\.venv|venv|node_modules)/", re.IGNORECASE),
)


def compile_path_patterns(
    *,
    for_pull: bool = False,
    extra_patterns: Iterable[str] = (),
) -> list[re.Pattern[str]]:
    raw = list(DEFAULT_PUSH_BLOCKED_PATHS)
    if for_pull:
        raw.extend(DEFAULT_PULL_SKIPPED_EXTRA)
    raw.extend(extra_patterns)
    compiled: list[re.Pattern[str]] = []
    for pat in raw:
        try:
            compiled.append(re.compile(pat, re.IGNORECASE))
        except re.error as exc:
            raise ConfigError(f"Invalid path filter regex '{pat}': {exc}") from exc
    return compiled


def is_blocked_path(rel_path: str, patterns: Iterable[re.Pattern[str]]) -> bool:
    norm = rel_path.replace("\\", "/")
    return any(p.search(norm) for p in patterns)


def is_high_risk_preview_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/")
    return any(p.search(norm) for p in HIGH_RISK_PREVIEW_PATH_PATTERNS)


def should_skip_content_scan(rel_path: str, allow_redact_patterns: Iterable[re.Pattern[str]] = ()) -> bool:
    norm = rel_path.replace("\\", "/")
    if any(p.search(norm) for p in CONTENT_SCAN_SKIP_PATH_PATTERNS):
        return True
    if any(p.search(norm) for p in allow_redact_patterns):
        return True
    return False


# ---------------------------------------------------------------------------
# Text & content scanning (Chinese & underscore safe, masked diagnostics)
# ---------------------------------------------------------------------------

_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"

# Avoid false flags on explicit version labels like "v10.0.0.1" or "version 10.1.2.3"
_VERSION_PREFIX_RE = re.compile(r"(?:^|[^A-Za-z])(?:v|ver|version|build|rel|release)[\s:=_-]*$", re.IGNORECASE)

_PLACEHOLDER_VALUE_RE = re.compile(
    r"^(?:"
    r"example\w*|dummy\w*|changeme|placeholder\w*|your[_-].*|"
    r"test[_-]?(?:key|token|secret|pass(?:word)?)|fake[_-]?.*|"
    r"replace[_-]?me|\*+|x{3,}|<[^>]+>|\$\{[^}]+\}|\$[A-Z_][A-Z0-9_]*|"
    r"null|none|true|false|undefined|empty|redacted|todo|tbd"
    r")$",
    re.IGNORECASE,
)


_CODE_EXPR_OR_TYPE_RE = re.compile(
    r"^(?:"
    r"string|str|bytes|number|int|float|bool|boolean|any|unknown|object|secretstr|"
    r"optional\[.*\]|union\[.*\]|"
    r"(?:self|this|cls|os|sys|env|process|config|cfg|settings|req|request|res|response|"
    r"payload|data|body|params|query|headers|user|ctx|context|args|kwargs|form|model|item|obj)\.[A-Za-z0-9_.]+"
    r")$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class SanitizeRule:
    rule_id: str
    description: str
    pattern: re.Pattern[str]
    for_code_diff: bool = True
    check_version_prefix: bool = False
    check_placeholder_group: int | None = None
    skip_code_expr_when_unquoted: bool = False


DEFAULT_TEXT_RULES: tuple[SanitizeRule, ...] = (
    SanitizeRule(
        rule_id="private_key_block",
        description="Private key block",
        pattern=re.compile(r"-----BEGIN [A-Z0-9 ]*(?:PRIVATE KEY|PGP PRIVATE KEY BLOCK)-----"),
    ),
    SanitizeRule(
        rule_id="vendor_token",
        description="High-confidence API/Auth token",
        pattern=re.compile(
            r"(?<![0-9A-Za-z_-])(?:"
            r"gh[pousr]_[A-Za-z0-9]{20,}|"
            r"github_pat_[A-Za-z0-9_]{20,}|"
            r"sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}|"
            r"AIza[0-9A-Za-z_-]{30,}|"
            r"(?:AKIA|ASIA)[0-9A-Z]{16}|"
            r"xox[baprs]-[0-9A-Za-z-]{10,}|"
            r"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
            r")(?![0-9A-Za-z_-])"
        ),
    ),
    SanitizeRule(
        rule_id="bearer_header",
        description="Bearer authorization token",
        pattern=re.compile(r"(?i)(?:authorization\s*[:=]\s*)?bearer\s+([A-Za-z0-9._~+/=-]{16,})"),
        check_placeholder_group=1,
    ),
    SanitizeRule(
        rule_id="url_credentials",
        description="URL with embedded credentials",
        pattern=re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^/\s:@\"']+:([^/\s@\"']+)@[^\s\"']+"),
        check_placeholder_group=1,
    ),
    SanitizeRule(
        rule_id="private_ssh_url",
        description="Private SSH / SCP Git URL",
        pattern=re.compile(
            r"(?i)(?:"
            r"ssh://[^/\s@]+@(?:172\.(?:1[6-9]|2\d|3[01])\.|10\.|192\.168\.|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.|localhost|[^/\s]+\.(?:local|internal|corp|lan))|"
            r"(?<![0-9A-Za-z])git@(?:172\.(?:1[6-9]|2\d|3[01])\.[^\s:/]+|10\.[^\s:/]+|192\.168\.[^\s:/]+|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.[^\s:/]+|localhost|[^/\s:]+\.(?:local|internal|corp|lan)):[^\s]+"
            r")"
        ),
    ),
    SanitizeRule(
        rule_id="credential_assignment",
        description="Credential assignment (env/JSON/YAML)",
        pattern=re.compile(
            r"(?i)(?<![0-9A-Za-z])[\"']?"
            r"(?:[A-Z0-9_]*?(?:API_KEY|SECRET_KEY|ACCESS_KEY|CLIENT_SECRET|AUTH_TOKEN|ACCESS_TOKEN|PRIVATE_KEY|DATABASE_URL|DB_PASSWORD|PASSWORD|PASSWD|SECRET))"
            r"[\"']?\s*(?:=|:)\s*(?P<quote>[\"'])?([^\s,\"'`;}{\]\)]{6,})"
        ),
        check_placeholder_group=2,
        skip_code_expr_when_unquoted=True,
    ),
    SanitizeRule(
        rule_id="private_ipv4",
        description="Private/internal IPv4 address",
        pattern=re.compile(
            rf"(?<![0-9A-Za-z.])(?:"
            rf"10\.{_OCTET}\.{_OCTET}\.{_OCTET}|"
            rf"172\.(?:1[6-9]|2\d|3[01])\.{_OCTET}\.{_OCTET}|"
            rf"192\.168\.{_OCTET}\.{_OCTET}|"
            rf"100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.{_OCTET}\.{_OCTET}|"
            rf"169\.254\.{_OCTET}\.{_OCTET}"
            rf")(?![0-9A-Za-z.])"
        ),
        check_version_prefix=True,
    ),
    SanitizeRule(
        rule_id="private_ipv6",
        description="Private/link-local IPv6 address",
        pattern=re.compile(r"(?i)(?<![0-9A-Fa-f:])(?:fc[0-9a-f]{2}|fd[0-9a-f]{2}|fe80):[0-9a-f:]{2,}(?![0-9A-Fa-f:])"),
    ),
    SanitizeRule(
        rule_id="private_wheel_file",
        description="Wheel package filename",
        pattern=re.compile(r"(?i)(?<![0-9A-Za-z._-])[A-Za-z0-9._-]+\.whl(?![0-9A-Za-z])"),
        for_code_diff=False,
    ),
)


@dataclass(frozen=True)
class Finding:
    rule_id: str
    description: str
    location: str
    line_no: int
    masked_preview: str
    line_fingerprint: str


def mask_secret(text: str) -> str:
    """Never reveal secret plaintext (not even a prefix) in logs or exception messages."""
    clean = text.strip()
    return f"*** (len={len(clean)})"


def fingerprint_line(line: str) -> str:
    return hashlib.sha256(line.strip().encode("utf-8")).hexdigest()[:16]


def load_allowlist(git_common_dir: Path | None) -> set[tuple[str, str, str]]:
    """Load scoped local allowlist entries: (rule_id, path, line_fingerprint)."""
    if git_common_dir is None:
        return set()
    path = git_common_dir / "gemini2orca-allowlist.json"
    if not path.exists():
        return set()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ConfigError(f"FAIL-CLOSED: Cannot parse allowlist '{path}': {exc}") from exc
    if not isinstance(raw, list):
        raise ConfigError(f"FAIL-CLOSED: Allowlist '{path}' must be a JSON array.")
    allowed: set[tuple[str, str, str]] = set()
    for idx, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ConfigError(f"FAIL-CLOSED: Allowlist entry #{idx} in '{path}' must be an object.")
        rid = str(entry.get("rule_id") or "").strip()
        ep = str(entry.get("path") or "").replace("\\", "/").strip()
        fp = str(entry.get("fingerprint") or "").strip()
        reason = str(entry.get("reason") or "").strip()
        if not (rid and ep and fp and reason):
            raise ConfigError(
                f"FAIL-CLOSED: Allowlist entry #{idx} in '{path}' requires rule_id, path, fingerprint, and reason."
            )
        allowed.add((rid, ep, fp))
    return allowed


def build_text_rules(extra_patterns: Iterable[str] = (), *, for_code_diff: bool = False) -> list[SanitizeRule]:
    rules = [r for r in DEFAULT_TEXT_RULES if (not for_code_diff or r.for_code_diff)]
    for idx, pat in enumerate(extra_patterns):
        try:
            rules.append(
                SanitizeRule(
                    rule_id=f"custom_redact_{idx + 1}",
                    description="Custom redact pattern",
                    pattern=re.compile(pat),
                )
            )
        except re.error as exc:
            raise ConfigError(f"Invalid extra_redact_patterns regex '{pat}': {exc}") from exc
    return rules


def _scan_numbered_lines(
    numbered_lines: Iterable[tuple[int, str]],
    location: str,
    *,
    extra_patterns: Iterable[str] = (),
    for_code_diff: bool = False,
    allowlist: set[tuple[str, str, str]] | None = None,
) -> list[Finding]:
    rules = build_text_rules(extra_patterns, for_code_diff=for_code_diff)
    findings: list[Finding] = []
    norm_loc = location.replace("\\", "/")
    allow = allowlist or set()

    for line_no, line in numbered_lines:
        if not line.strip():
            continue
        fp = fingerprint_line(line)
        for rule in rules:
            for match in rule.pattern.finditer(line):
                if rule.check_version_prefix:
                    prefix = line[max(0, match.start() - 16) : match.start()]
                    if _VERSION_PREFIX_RE.search(prefix):
                        continue
                if rule.check_placeholder_group is not None:
                    val = match.group(rule.check_placeholder_group) or ""
                    stripped_val = val.strip()
                    if _PLACEHOLDER_VALUE_RE.match(stripped_val):
                        continue
                    if for_code_diff and rule.skip_code_expr_when_unquoted:
                        quote = match.groupdict().get("quote")
                        if not quote and ("(" in stripped_val or _CODE_EXPR_OR_TYPE_RE.match(stripped_val)):
                            continue
                if (rule.rule_id, norm_loc, fp) in allow:
                    continue
                findings.append(
                    Finding(
                        rule_id=rule.rule_id,
                        description=rule.description,
                        location=norm_loc,
                        line_no=line_no,
                        masked_preview=mask_secret(match.group(0)),
                        line_fingerprint=fp,
                    )
                )
                break  # one finding per rule per line is enough
    return findings


def scan_text(
    text: str,
    location: str,
    *,
    extra_patterns: Iterable[str] = (),
    for_code_diff: bool = False,
    allowlist: set[tuple[str, str, str]] | None = None,
) -> list[Finding]:
    if not text:
        return []
    return _scan_numbered_lines(
        enumerate(text.splitlines(), start=1),
        location,
        extra_patterns=extra_patterns,
        for_code_diff=for_code_diff,
        allowlist=allowlist,
    )


def assert_sanitized_text(
    text: str,
    field_name: str,
    *,
    extra_patterns: Iterable[str] = (),
    for_code_diff: bool = False,
    allowlist: set[tuple[str, str, str]] | None = None,
) -> None:
    findings = scan_text(
        text,
        field_name,
        extra_patterns=extra_patterns,
        for_code_diff=for_code_diff,
        allowlist=allowlist,
    )
    if findings:
        summary = "; ".join(
            f"[{f.rule_id}] {f.location}:{f.line_no} ({f.description}, preview={f.masked_preview}, fp={f.line_fingerprint})"
            for f in findings[:8]
        )
        more = f" (+{len(findings) - 8} more)" if len(findings) > 8 else ""
        raise SecurityError(
            f"SANITIZATION ABORT: potential sensitive content detected: {summary}{more}. "
            "Redact sensitive data before sending to Orca or pushing to mirror."
        )


def scan_blob_content(
    rel_path: str,
    blob: bytes,
    *,
    extra_patterns: Iterable[str] = (),
    allow_redact_patterns: Iterable[re.Pattern[str]] = (),
    allowlist: set[tuple[str, str, str]] | None = None,
) -> list[Finding]:
    """Scan a text blob (skipping binary files & lockfiles) for secret leaks."""
    if should_skip_content_scan(rel_path, allow_redact_patterns):
        return []
    # Skip binary blobs
    if b"\x00" in blob[:8192]:
        return []
    text = blob.decode("utf-8", errors="ignore")
    return scan_text(
        text,
        rel_path,
        extra_patterns=extra_patterns,
        for_code_diff=True,
        allowlist=allowlist,
    )


def scan_unified_diff_added_lines(
    rel_path: str,
    diff_text: str,
    *,
    extra_patterns: Iterable[str] = (),
    allow_redact_patterns: Iterable[re.Pattern[str]] = (),
    allowlist: set[tuple[str, str, str]] | None = None,
) -> list[Finding]:
    """Scan ONLY newly added lines ('+' lines) in a unified diff."""
    if should_skip_content_scan(rel_path, allow_redact_patterns):
        return []
    added_lines: list[tuple[int, str]] = []
    cur_line = 0
    for raw_line in diff_text.splitlines():
        if raw_line.startswith("@@"):
            m = re.search(r"\+(\d+)", raw_line)
            if m:
                cur_line = int(m.group(1))
            continue
        if raw_line.startswith("+++") or raw_line.startswith("---"):
            continue
        if raw_line.startswith("+"):
            added_lines.append((cur_line, raw_line[1:]))
            cur_line += 1
        elif not raw_line.startswith("-"):
            cur_line += 1

    if not added_lines:
        return []

    return _scan_numbered_lines(
        added_lines,
        rel_path,
        extra_patterns=extra_patterns,
        for_code_diff=True,
        allowlist=allowlist,
    )


def run_optional_gitleaks(directory: Path) -> None:
    """Optionally run gitleaks if installed on host and enabled via config."""
    exe = shutil.which("gitleaks")
    if not exe:
        return
    res = run_cmd([exe, "detect", "--no-git", "--source", str(directory), "--redact", "--exit-code", "1"], check=False)
    if res.returncode != 0:
        raise SecurityError(
            "SANITIZATION ABORT (gitleaks): gitleaks detected potential secret(s) in staged mirror tree. "
            "Run gitleaks locally to inspect and redact before pushing."
        )
