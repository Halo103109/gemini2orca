"""Unified path, text, and content sanitization engine for Gemini2Orca.

- Single case-insensitive path filter engine, including `.env*` prefixes and common credential files.
- Content scans read Git blobs directly (split on LF only), never the display output of `git diff`.
- UTF-8, UTF-16/32 (with or without BOM) and legacy encodings are scanned; content that cannot be
  decoded and is not a known binary asset is reported as [UNSCANNED] and aborts by default.
- Lines are matched both raw and NFKC-normalized, so full-width punctuation cannot hide a secret.
- Never echoes matched secret plaintext in errors (strictly masked previews only).
- Supports a scoped allowlist bound to (rule_id, path, sha256(line)) with an explicit reason.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from common import (
    ConfigError,
    SecurityError,
    config_file_present,
    load_global_config,
    loads_strict_json,
    redact_diagnostics,
    run_cmd,
    safe_display,
)


# ---------------------------------------------------------------------------
# Path filtering (always case-insensitive)
# ---------------------------------------------------------------------------

_BACKUP_SUFFIX = r"(?:\.(?:bak|backup|old|orig|save|tmp))?"

DEFAULT_PUSH_BLOCKED_PATHS: tuple[str, ...] = (
    # Everything starting with ".env" (files and directories) except the published templates.
    r"(^|/)\.env(?!\.(?:example|sample|template)$)[^/]*(/|$)",
    r"(^|/)(?!(?:example|sample|template)\.env$)[^/]+\.env" + _BACKUP_SUFFIX + r"$",
    # `prod.env.local`, `app.env.prod`: an env file with a suffix (templates keep their exemption).
    r"(^|/)[^/]+\.env\.(?!(?:example|sample|template)$)[^/]+$",
    r"(^|/)secrets?/",
    r"(^|/)data/secrets/",
    r"(^|/)backend/wheels/",
    r"\.(whl|pem|key|ppk|p12|pfx|jks|keystore|tfstate|tfvars|tfvars\.json)" + _BACKUP_SUFFIX + r"$",
    r"\.tfstate\.backup$",
    r"(^|/)id_(rsa|dsa|ecdsa|ed25519)(\.[^/]*)?$",
    r"(^|/)\.(npmrc|pypirc|netrc|git-credentials)" + _BACKUP_SUFFIX + r"$",
    r"(^|/)\.aws/credentials" + _BACKUP_SUFFIX + r"$",
    r"(^|/)\.docker/config\.json$",
    # credentials.json, credentials-prod.json, credentials_backup.json, CREDENTIALS2.JSON (not *example*).
    r"(^|/)credentials?(?![^/]*(?:example|sample|template))[^/]*\.json$",
    r"(^|/)service[-_]?account[^/]*\.json$",
)

# Never sent outwards, but legitimate to receive: submodule URLs usually name internal Git hosts.
DEFAULT_PUSH_ONLY_BLOCKED: tuple[str, ...] = (
    r"(^|/)\.gitmodules$",
)

DEFAULT_PULL_SKIPPED_EXTRA: tuple[str, ...] = (
    r"(^|/)\.stitch/",
)

# Generated text where only high-signal rules run (hashes and coordinates would drown the rest).
HIGH_SIGNAL_ONLY_PATH_RE = re.compile(
    r"(^|/)(package-lock\.json|npm-shrinkwrap\.json|pnpm-lock\.yaml|yarn\.lock|poetry\.lock|uv\.lock|"
    r"Pipfile\.lock|composer\.lock|Gemfile\.lock|Cargo\.lock|go\.sum)$|\.svg$",
    re.IGNORECASE,
)

# Binary formats that may legitimately be undecodable; only embedded tokens/keys are searched for.
KNOWN_BINARY_PATH_RE = re.compile(
    r"\.(png|jpe?g|gif|webp|ico|icns|bmp|tiff?|avif|heic|psd|pdf|zip|tar|t?gz|bz2|xz|7z|zst|jar|"
    r"woff2?|ttf|otf|eot|exe|dll|so|dylib|wasm|class|mp[34]|m4a|wav|ogg|flac|webm|mov|avi|mkv)$",
    re.IGNORECASE,
)

# Paths that can execute code, change dependencies or steer an agent: highlighted during diff review.
HIGH_RISK_PREVIEW_PATH_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"(^|/)(GNUmakefile|Makefile|[^/]+\.mk|justfile|Taskfile\.ya?ml|Jenkinsfile|Dockerfile[^/]*|docker-compose[^/]*\.ya?ml|compose\.ya?ml)$",
        r"(^|/)(package\.json|pyproject\.toml|setup\.py|setup\.cfg|tox\.ini|noxfile\.py|Pipfile|Cargo\.toml|build\.rs|go\.mod|pom\.xml|build\.gradle(\.kts)?)$",
        r"(^|/)requirements[^/]*\.txt$",
        r"(^|/)(conftest|sitecustomize|usercustomize)\.py$|\.pth$",
        r"(^|/)(\.github/(workflows|actions)|\.circleci|\.husky|\.githooks|\.devcontainer|\.vscode)/",
        r"(^|/)(\.gitlab-ci\.ya?ml|\.pre-commit-config\.ya?ml|\.gitattributes|\.gitmodules|\.envrc)$",
        r"(^|/)(AGENTS|CLAUDE|GEMINI)\.md$|(^|/)\.(agents|claude|gemini|cursor)/",
        r"(^|/)(scripts?|tools?|bin)/",
        r"(^|/)(alembic/versions|migrations|prisma/migrations|flyway)/",
        r"(^|/)(\.venv|venv|node_modules)/",
        # Scanner policy: a candidate-supplied gitleaks config or ignore list could silence the scan.
        r"(^|/)\.gitleaks(\.toml|ignore)$",
        r"(^|/)\.gitleaks/",
        r"^[^/]+\.(sh|bash|zsh|fish|ps1|psm1|bat|cmd|py|rb|pl)$",
    )
)


def compile_path_patterns(
    *,
    for_pull: bool = False,
    extra_patterns: Iterable[str] = (),
) -> list[re.Pattern[str]]:
    raw = list(DEFAULT_PUSH_BLOCKED_PATHS)
    raw.extend(DEFAULT_PULL_SKIPPED_EXTRA if for_pull else DEFAULT_PUSH_ONLY_BLOCKED)
    raw.extend(extra_patterns)
    compiled: list[re.Pattern[str]] = []
    for pat in raw:
        try:
            compiled.append(re.compile(pat, re.IGNORECASE))
        except re.error as exc:
            raise ConfigError(f"Invalid path filter regex '{pat}': {exc}") from exc
    return compiled


def _path_variants(rel_path: str) -> tuple[str, ...]:
    """The path itself plus the name a case/Unicode-folding filesystem could resolve it to."""
    norm = rel_path.replace("\\", "/")
    folded = "".join(c for c in unicodedata.normalize("NFKC", norm) if unicodedata.category(c) != "Cf")
    folded = "/".join(part.rstrip(". ") or part for part in folded.split("/"))
    return (norm,) if folded == norm else (norm, folded)


def is_blocked_path(rel_path: str, patterns: Iterable[re.Pattern[str]]) -> bool:
    variants = _path_variants(rel_path)
    return any(p.search(v) for p in patterns for v in variants)


def is_high_risk_preview_path(rel_path: str) -> bool:
    """Also matches the name a folding filesystem would use (trailing dot/space, zero-width, full-width)."""
    variants = _path_variants(rel_path)
    return any(p.search(v) for p in HIGH_RISK_PREVIEW_PATH_PATTERNS for v in variants)


def should_skip_content_scan(rel_path: str, allow_redact_patterns: Iterable[re.Pattern[str]] = ()) -> bool:
    """Content scanning is skipped only for paths the user explicitly opted out of."""
    norm = rel_path.replace("\\", "/")
    return any(p.search(norm) for p in allow_redact_patterns)


# ---------------------------------------------------------------------------
# Text & content scanning (Chinese & underscore safe, masked diagnostics)
# ---------------------------------------------------------------------------

_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"

# Source files where an unquoted right-hand side is an expression, never a literal secret.
_SOURCE_CODE_PATH_RE = re.compile(
    r"\.(py|pyi|js|jsx|mjs|cjs|ts|tsx|vue|svelte|java|kt|kts|go|rs|c|cc|cpp|h|hpp|cs|rb|php|swift|scala|dart)$",
    re.IGNORECASE,
)
_IDENTIFIER_EXPR_RE = re.compile(r"^[A-Za-z_$][A-Za-z_$]*(?:[.\[][A-Za-z_$.\[]*)?$")
_COMMENT_LINE_RE = re.compile(r"^\s*(?:#|//|/?\*|<!--)")

# Avoid false flags on explicit version labels like "v10.0.0.1" or "version 10.1.2.3". A bare "v" counts
# only as a standalone word glued to the number, so `HOST_V=10.1.2.3` or `dev=10.1.2.3` is still flagged.
_VERSION_PREFIX_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_])v|(?<![A-Za-z])ver(?:sion)?[\s:=_-]{0,16})$",
    re.IGNORECASE,
)

_PLACEHOLDER_VALUE_RE = re.compile(
    r"^(?:"
    r"example\w*|dummy\w*|changeme|placeholder\w*|your[_-].*|"
    r"test[_-]?(?:key|token|secret|pass(?:word)?)|fake[_-]?.*|"
    r"replace[_-]?me|\*+|x{3,}|<[^>]+>|\$\{[^}]+\}|\$[A-Z_][A-Z0-9_]*|\{\{?[^{}]*\}\}?|%\([^)]*\)s|"
    r"null|none|true|false|undefined|empty|redacted|todo|tbd"
    r")$",
    re.IGNORECASE,
)


# UI labels and help text ("Enter your password", "Secret key:") quoted next to a credential key.
_LABEL_WORD_RE = re.compile(r"(?i)pass(?:word|wd|phrase)?|secret|token|key|credential")
_LABEL_CHARS_RE = re.compile(r"[A-Za-z][A-Za-z '.:()/-]*")


def _is_label_text(value: str) -> bool:
    """Several plain words that name the credential instead of being one (a passphrase names nothing)."""
    return " " in value and bool(_LABEL_WORD_RE.search(value)) and bool(_LABEL_CHARS_RE.fullmatch(value))


_TYPE_NAME_RE = re.compile(
    r"^(?:string|str|bytes|number|int|float|bool|boolean|any|unknown|object|secretstr|"
    r"optional\[.*\]?|union\[.*\]?)$",
    re.IGNORECASE,
)

_CODE_EXPR_RE = re.compile(
    r"^(?:"
    r"(?:self|this|cls|os|sys|env|process|import|config|cfg|settings|req|request|res|response|"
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
    high_signal: bool = False
    check_version_prefix: bool = False
    # Group holding the secret value: a number, or names tried in order (the first that matched wins;
    # a name other than "bare" means the value was quoted).
    check_placeholder_group: int | tuple[str, ...] | None = None
    skip_code_expr_when_unquoted: bool = False
    # 1: the value must look secret-ish (letters and digits, or long); 2: it must look high-entropy.
    min_value_strength: int = 0


_PRIVATE_HOST = (
    rf"(?:172\.(?:1[6-9]|2\d|3[01])\.{_OCTET}\.{_OCTET}|10\.{_OCTET}\.{_OCTET}\.{_OCTET}|"
    rf"192\.168\.{_OCTET}\.{_OCTET}|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.{_OCTET}\.{_OCTET}|localhost|"
    r"(?:[A-Za-z0-9_-]+\.)+(?:local|internal|corp|lan))"
)

# Key names whose value is a credential. `*_TOKEN` is limited to well-known prefixes: a bare `token`
# variable in ordinary code is far more often a parser or CSRF token than a secret.
_CREDENTIAL_KEY_CORE = (
    r"(?:API|SECRET|ACCESS|PRIVATE|SIGNING|ENCRYPTION|ACCOUNT)[_-]?KEY|"
    r"(?:AUTH|ACCESS|REFRESH|API|BOT|SECRET|SESSION|DEPLOY|PRIVATE|GITHUB|GH|GITLAB|SLACK|WEBHOOK|OAUTH|NPM|"
    r"ADMIN|SERVICE|SIGNING|BEARER|PAT)[_-]?TOKEN|"
    r"CLIENT[_-]?SECRET|DATABASE[_-]?URL|DB[_-]?PASS|PASSWORD|PASSWD|SECRET"
)
_CREDENTIAL_KEY_FULL_RE = re.compile(rf"[A-Z0-9_.-]{{0,64}}?(?:{_CREDENTIAL_KEY_CORE})", re.IGNORECASE)

# A quoted value runs to its closing quote (spaces, commas and brackets included) or to the end of the
# line; an unquoted value stops at whitespace and delimiters.
_ASSIGNED_VALUE = (
    r"(?:\"(?P<dq>(?:[^\"\\\n]|\\.){6,})(?:\"|$)"
    r"|'(?P<sq>(?:[^'\\\n]|\\.){6,})(?:'|$)"
    r"|`(?P<bq>[^`\n]{6,})(?:`|$)"
    r"|(?P<bare>[^\s,\"'`;}{\]\)]{6,}))"
)
_ASSIGNED_VALUE_GROUPS = ("dq", "sq", "bq", "bare")

# High-confidence sensitive URL parameters (kept in step with common.redact_diagnostics).
_SENSITIVE_URL_PARAMS = (
    "access_token", "api_key", "apikey", "secret", "token", "sig", "signature", "auth", "jwt", "password",
    "passwd", "client_secret",
)

DEFAULT_TEXT_RULES: tuple[SanitizeRule, ...] = (
    SanitizeRule(
        rule_id="private_key_block",
        description="Private key block",
        pattern=re.compile(r"-----BEGIN [A-Z0-9 ]*(?:PRIVATE KEY|PGP PRIVATE KEY BLOCK)-----|PuTTY-User-Key-File-\d"),
        high_signal=True,
    ),
    SanitizeRule(
        rule_id="vendor_token",
        description="High-confidence API/Auth token",
        pattern=re.compile(
            r"(?<![0-9A-Za-z])(?:"
            r"gh[pousr]_[A-Za-z0-9]{20,}|"
            r"github_pat_[A-Za-z0-9_]{20,}|"
            r"gl(?:pat|dt|rt|ptt|ft|soat|agent|cbt)-[A-Za-z0-9_-]{16,}|"
            r"sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}|"
            r"[sr]k_(?:live|test)_[A-Za-z0-9]{16,}|"
            r"whsec_[A-Za-z0-9+/=]{24,}|"
            r"npm_[A-Za-z0-9]{20,}|"
            r"hf_[A-Za-z0-9]{20,}|"
            r"GOCSPX-[A-Za-z0-9_-]{16,}|"
            r"ya29\.[A-Za-z0-9_-]{20,}|"
            r"AIza[0-9A-Za-z_-]{30,}|"
            r"(?:AKIA|ASIA)[0-9A-Z]{16}(?![0-9A-Z])|"
            r"xox[abeoprs]-[0-9A-Za-z-]{10,}|"
            r"xapp-\d-[0-9A-Za-z-]{10,}|"
            r"hooks\.slack(?:-gov)?\.com/(?:services|workflows|triggers)/[A-Za-z0-9_/-]{16,}|"
            r"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
            r")"
        ),
        high_signal=True,
    ),
    SanitizeRule(
        rule_id="bearer_header",
        description="Bearer authorization token",
        pattern=re.compile(r"(?i)(?:authorization\s*[:=]\s*)?bearer\s+([A-Za-z0-9._~+/=-]{16,})"),
        high_signal=True,
        check_placeholder_group=1,
    ),
    SanitizeRule(
        rule_id="url_credentials",
        description="URL with embedded credentials",
        # No \b (CJK letters are word characters) and an optional user name (redis://:pass@host).
        pattern=re.compile(r"(?i)[a-z][a-z0-9+.-]{0,30}://[^/\s:@\"']*:([^/\s@\"']+)@[^\s\"']+"),
        high_signal=True,
        check_placeholder_group=1,
    ),
    SanitizeRule(
        rule_id="url_token_userinfo",
        description="URL with an embedded token as user name",
        # `https://<token>@host/...` carries no colon, so url_credentials cannot see it.
        pattern=re.compile(r"(?i)[a-z][a-z0-9+.-]{0,30}://([A-Za-z0-9._~%+=!$-]{20,})@[A-Za-z0-9\[]"),
        high_signal=True,
        check_placeholder_group=1,
        min_value_strength=2,
    ),
    SanitizeRule(
        rule_id="url_sensitive_param",
        description="Credential in URL query or fragment",
        pattern=re.compile(
            r"(?i)[?&#;](?:" + "|".join(_SENSITIVE_URL_PARAMS) + r")=([^&#;\s\"'<>]{6,})"
        ),
        check_placeholder_group=1,
        min_value_strength=1,
    ),
    SanitizeRule(
        rule_id="private_ssh_url",
        description="Private SSH / SCP Git URL",
        pattern=re.compile(
            rf"(?i)(?:ssh://(?:[^/\s@]+@)?{_PRIVATE_HOST}(?![0-9A-Za-z.-])|"
            rf"(?<![0-9A-Za-z._-])[A-Za-z0-9._-]+@{_PRIVATE_HOST}:[^\s]+)"
        ),
        high_signal=True,
    ),
    SanitizeRule(
        rule_id="credential_assignment",
        description="Credential assignment (env/JSON/YAML)",
        # Covers SNAKE_CASE, camelCase and hyphenated keys; the prefix is bounded to stay linear.
        pattern=re.compile(
            r"(?i)(?<![0-9A-Za-z])[\"']?"
            rf"(?:[A-Z0-9_-]{{0,64}}?(?:{_CREDENTIAL_KEY_CORE}))"
            r"[\"']?\s*(?:=|:)\s*" + _ASSIGNED_VALUE
        ),
        check_placeholder_group=_ASSIGNED_VALUE_GROUPS,
        skip_code_expr_when_unquoted=True,
    ),
    SanitizeRule(
        rule_id="private_ipv4",
        description="Private/internal IPv4 address",
        # The trailing guard only rejects a fifth numeric component, so a sentence-ending dot still matches.
        pattern=re.compile(
            rf"(?<![0-9A-Za-z])(?<!\d\.)(?:"
            rf"10\.{_OCTET}\.{_OCTET}\.{_OCTET}|"
            rf"172\.(?:1[6-9]|2\d|3[01])\.{_OCTET}\.{_OCTET}|"
            rf"192\.168\.{_OCTET}\.{_OCTET}|"
            rf"100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.{_OCTET}\.{_OCTET}|"
            rf"169\.254\.{_OCTET}\.{_OCTET}"
            rf")(?![0-9A-Za-z]|\.\d)"
        ),
        high_signal=True,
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

# Rules whose matches are credentials (not merely internal addresses): masked in local console output.
_CREDENTIAL_RULE_IDS = frozenset({
    "private_key_block", "vendor_token", "bearer_header", "url_credentials", "credential_assignment",
    "url_token_userinfo", "url_sensitive_param",
})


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
    if not config_file_present(path, "allowlist"):
        return set()
    try:
        raw = loads_strict_json(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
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


def custom_rule_id(pattern: str) -> str:
    """Stable ID derived from the pattern itself, so reordering the config cannot rebind allowlist entries."""
    return f"custom_redact_{hashlib.sha256(pattern.encode('utf-8')).hexdigest()[:10]}"


def build_text_rules(
    extra_patterns: Iterable[str] = (),
    *,
    for_code_diff: bool = False,
    high_signal_only: bool = False,
) -> list[SanitizeRule]:
    rules = [
        r
        for r in DEFAULT_TEXT_RULES
        if (not for_code_diff or r.for_code_diff) and (not high_signal_only or r.high_signal)
    ]
    for pat in extra_patterns:
        try:
            compiled = re.compile(pat)
        except re.error as exc:
            raise ConfigError(f"Invalid extra_redact_patterns regex '{pat}': {exc}") from exc
        rules.append(SanitizeRule(rule_id=custom_rule_id(pat), description="Custom redact pattern", pattern=compiled))
    return rules


def _line_variants(line: str) -> tuple[str, ...]:
    """Raw line plus its NFKC form without invisible characters (full-width ：＝＠ and digits fold to ASCII)."""
    if line.isascii():
        return (line,)
    folded = "".join(c for c in unicodedata.normalize("NFKC", line) if unicodedata.category(c) != "Cf")
    return (line,) if folded == line else (line, folded)


_SVG_COORDINATE_CHARS = frozenset("MmLlHhVvCcSsQqTtAaZzEe0123456789+-., \t")


def _is_svg_coordinate(line: str, start: int, end: int) -> bool:
    """True when an IPv4-shaped match is part of a run of minified SVG path numbers."""
    while start > 0 and line[start - 1] in _SVG_COORDINATE_CHARS:
        start -= 1
    while end < len(line) and line[end] in _SVG_COORDINATE_CHARS:
        end += 1
    return len(re.findall(r"\d*\.?\d+", line[start:end])) >= 8


def _rule_value(rule: SanitizeRule, match: re.Match[str]) -> tuple[str, bool]:
    """(secret value, whether it was quoted)."""
    group = rule.check_placeholder_group
    if isinstance(group, tuple):
        for name in group:
            value = match.group(name)
            if value is not None:
                return value.strip(), name != "bare"
        return "", False
    return (match.group(group) or "").strip(), False


def _shannon_entropy(value: str) -> float:
    counts: dict[str, int] = {}
    for ch in value:
        counts[ch] = counts.get(ch, 0) + 1
    return -sum(n / len(value) * math.log2(n / len(value)) for n in counts.values()) if value else 0.0


def _value_strength_ok(value: str, level: int) -> bool:
    has_letter = any(c.isalpha() for c in value)
    has_digit = any(c.isdigit() for c in value)
    if level >= 2:
        return len(value) >= 20 and has_letter and has_digit and _shannon_entropy(value) >= 3.0
    if level == 1:
        return (has_letter and has_digit and len(value) >= 8) or len(value) >= 20
    return True


def _is_false_positive(rule: SanitizeRule, match: re.Match[str], line: str, path: str, for_code_diff: bool) -> bool:
    if rule.check_version_prefix:
        if _VERSION_PREFIX_RE.search(line, max(0, match.start() - 32), match.start()):
            return True
        if path.lower().endswith(".svg") and _is_svg_coordinate(line, match.start(), match.end()):
            return True
    if rule.check_placeholder_group is None:
        return False
    value, quoted = _rule_value(rule, match)
    if _PLACEHOLDER_VALUE_RE.match(value):
        return True
    if rule.min_value_strength and not _value_strength_ok(value, rule.min_value_strength):
        return True
    if quoted and rule.skip_code_expr_when_unquoted and _is_label_text(value):
        return True
    if not rule.skip_code_expr_when_unquoted or quoted:
        return False
    if _TYPE_NAME_RE.match(value):
        return True
    # Expressions are exempt only where an unquoted right-hand side is code: in .yaml/.ini/.properties/
    # .conf an unquoted `pa(ss` or `settings.x` is the literal value itself.
    if not for_code_diff or not _SOURCE_CODE_PATH_RE.search(path):
        return False
    if "(" in value or _CODE_EXPR_RE.match(value):
        return True
    return bool(_IDENTIFIER_EXPR_RE.match(value) and not _COMMENT_LINE_RE.match(line))


def _scan_numbered_lines(
    numbered_lines: Iterable[tuple[int, str]],
    location: str,
    *,
    extra_patterns: Iterable[str] = (),
    for_code_diff: bool = False,
    high_signal_only: bool = False,
    allowlist: set[tuple[str, str, str]] | None = None,
) -> list[Finding]:
    rules = build_text_rules(extra_patterns, for_code_diff=for_code_diff, high_signal_only=high_signal_only)
    findings: list[Finding] = []
    norm_loc = location.replace("\\", "/")
    allow = allowlist or set()

    for line_no, line in numbered_lines:
        if not line.strip():
            continue
        variants = _line_variants(line)
        for rule in rules:
            hit = next(
                (
                    m
                    for variant in variants
                    for m in rule.pattern.finditer(variant)
                    if not _is_false_positive(rule, m, variant, norm_loc, for_code_diff)
                ),
                None,
            )
            if hit is None:
                continue
            fp = fingerprint_line(line)
            if (rule.rule_id, norm_loc, fp) in allow:
                continue
            # One finding per rule per line is enough.
            findings.append(
                Finding(
                    rule_id=rule.rule_id,
                    description=rule.description,
                    location=norm_loc,
                    line_no=line_no,
                    masked_preview=mask_secret(hit.group(0)),
                    line_fingerprint=fp,
                )
            )
    return findings


def _fold_text(text: str) -> str:
    """NFKC without invisible format characters: what the scanners also match against."""
    return "".join(c for c in unicodedata.normalize("NFKC", text) if unicodedata.category(c) != "Cf")


def _mask_credentials(text: str) -> str:
    out = redact_diagnostics(text)
    for rule in DEFAULT_TEXT_RULES:
        if rule.rule_id not in _CREDENTIAL_RULE_IDS:
            continue
        out = rule.pattern.sub(
            lambda m, r=rule: m.group(0) if _is_false_positive(r, m, m.string, "", True) else "***", out
        )
    return out


def redact_credentials(text: str) -> str:
    """Mask credentials without escaping anything (for JSON strings and other structured output).

    A credential hidden with full-width punctuation or zero-width characters is detected in the folded
    form; the folded, masked text is returned in that case, so nothing of it survives.
    """
    if not text:
        return ""
    out = _mask_credentials(text)
    if not text.isascii():
        folded = _fold_text(text)
        if folded != text:
            folded_out = _mask_credentials(folded)
            if folded_out != folded:
                return folded_out
    return out


def redact_for_display(text: str) -> str:
    """Mask credentials in text shown on the local console (commit titles, commands, tool errors)."""
    return safe_display(redact_credentials(text))


def redact_json_strings(data: Any) -> Any:
    """Copy of a JSON value with credentials masked in every string (keys included); stays valid JSON."""
    if isinstance(data, str):
        return redact_credentials(data)
    if isinstance(data, list):
        return [redact_json_strings(v) for v in data]
    if isinstance(data, dict):
        return {redact_credentials(str(k)): redact_json_strings(v) for k, v in data.items()}
    return data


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
        enumerate(text.split("\n"), start=1),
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


_JSON_TOKEN_RE = re.compile(r'"(?:[^"\\]|\\.)*"|[{}\[\]:,]|[^\s{}\[\]:,"]+')
_JSON_STRUCTURE_SCAN_LIMIT = 4 * 1024 * 1024
_PROSE_VALUE_RE = re.compile(r"^[^\W\d_]+(?:[ \t]+[^\W\d_]+)+[.!?:]?$")


def _json_credential_values(text: str) -> list[tuple[int, int, str]]:
    """(key line, value line, value) for every `"<credential key>": "<string>"` pair in valid JSON.

    Finds pairs the line scanner cannot see because key and value sit on different lines. Line numbers
    count LF only, like the line scanner (a JSON string cannot contain a raw line break).
    """
    if len(text) > _JSON_STRUCTURE_SCAN_LIMIT:
        return []
    try:
        json.loads(text)
    except ValueError:
        return []
    line_starts = [0] + [i + 1 for i, ch in enumerate(text) if ch == "\n"]

    def _line_of(offset: int) -> int:
        lo, hi = 0, len(line_starts)
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if line_starts[mid] <= offset:
                lo = mid
            else:
                hi = mid
        return lo + 1

    tokens = [(m.group(0), m.start()) for m in _JSON_TOKEN_RE.finditer(text)]
    found: list[tuple[int, int, str]] = []
    for (key_tok, key_at), (colon, _), (val_tok, val_at) in zip(tokens, tokens[1:], tokens[2:]):
        if colon != ":" or not key_tok.startswith('"') or not val_tok.startswith('"'):
            continue
        try:
            key, value = json.loads(key_tok), str(json.loads(val_tok)).strip()
        except ValueError:
            continue
        if not _CREDENTIAL_KEY_FULL_RE.fullmatch(_fold_text(str(key))):
            continue
        if (
            len(value) < 6
            or _PLACEHOLDER_VALUE_RE.match(value)
            or _TYPE_NAME_RE.match(value)
            # Help text split from its key is not a secret ("Enter your secret key", "Shown on login").
            or _is_label_text(value)
            or _PROSE_VALUE_RE.match(value)
        ):
            continue
        found.append((_line_of(key_at), _line_of(val_at), value))
    return found


def _scan_json_structure(
    text: str,
    location: str,
    lines: list[str],
    new_line_numbers: set[int],
    allowlist: set[tuple[str, str, str]],
) -> list[Finding]:
    findings: list[Finding] = []
    for key_line, value_line, value in _json_credential_values(text):
        if key_line not in new_line_numbers and value_line not in new_line_numbers:
            continue
        fp = fingerprint_line(lines[value_line - 1])
        if ("credential_assignment", location, fp) in allowlist:
            continue
        findings.append(
            Finding(
                rule_id="credential_assignment",
                description="Credential assignment (env/JSON/YAML)",
                location=location,
                line_no=value_line,
                masked_preview=mask_secret(value),
                line_fingerprint=fp,
            )
        )
    return findings


def _looks_like_text(text: str) -> bool:
    """Reject decodings dominated by control, unassigned or private-use characters."""
    sample = text[:100_000] + text[-10_000:]
    if not sample:
        return True
    bad = sum(1 for ch in sample if ch not in "\t\n\r\f\v\b\x1b" and unicodedata.category(ch) in ("Cc", "Cn", "Co", "Cs"))
    return bad * 50 <= len(sample)


def decode_text_blob(blob: bytes) -> list[str] | None:
    """Decode a blob into every plausible text reading, or None when it is not text at all."""

    def _try(encoding: str, data: bytes = blob) -> str | None:
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            return None

    for bom, encoding in (
        (b"\xff\xfe\x00\x00", "utf-32"),
        (b"\x00\x00\xfe\xff", "utf-32"),
        (b"\xff\xfe", "utf-16"),
        (b"\xfe\xff", "utf-16"),
    ):
        if blob.startswith(bom):
            text = _try(encoding)
            if text is not None and _looks_like_text(text):
                return [text]

    utf8 = _try("utf-8-sig")
    if b"\x00" not in blob:
        if utf8 is not None:
            return [utf8]
        # Legacy encodings are ASCII supersets; latin-1 keeps every byte, gb18030 keeps CJK boundaries.
        readings = [t for t in (_try("latin-1"), _try("gb18030")) if t is not None]
        return readings if _control_byte_ratio(blob) <= 0.02 else None

    readings = [
        t
        for t in (_try(enc) for enc in ("utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"))
        if t is not None and _looks_like_text(t)
    ]
    if utf8 is not None:
        stripped = utf8.replace("\x00", "")
        if _looks_like_text(stripped):
            readings.append(stripped)
    return readings or None


def _control_byte_ratio(blob: bytes) -> float:
    sample = blob[:100_000] + blob[-10_000:]
    bad = sum(1 for b in sample if b < 32 and b not in (8, 9, 10, 11, 12, 13, 27))
    return bad / len(sample) if sample else 0.0


_EMBEDDED_BINARY_SECRET_RE = re.compile(
    rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----\s*[A-Za-z0-9+/=:]{16,}|"
    rb"(?<![0-9A-Za-z])(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}|glpat-[A-Za-z0-9_-]{20,}|"
    rb"[sr]k_live_[A-Za-z0-9]{20,}|sk-(?:proj|ant)-[A-Za-z0-9_-]{20,})"
)


def scan_blob_change(
    rel_path: str,
    new_blob: bytes,
    old_blob: bytes | None = None,
    *,
    extra_patterns: Iterable[str] = (),
    allow_redact_patterns: Iterable[re.Pattern[str]] = (),
    allowlist: set[tuple[str, str, str]] | None = None,
    opaque_paths: list[str] | None = None,
) -> list[Finding]:
    """Scan every line of `new_blob` that does not already exist in `old_blob`.

    Works on fixed blob contents, so Git display settings, attributes and diff drivers are irrelevant.
    Known binary assets are appended to `opaque_paths`; any other undecodable blob is a finding.
    """
    if should_skip_content_scan(rel_path, allow_redact_patterns):
        return []
    norm = rel_path.replace("\\", "/")
    readings = decode_text_blob(new_blob)

    if readings is None:
        fp = hashlib.sha256(new_blob).hexdigest()[:16]
        if KNOWN_BINARY_PATH_RE.search(norm):
            rule_id, description, preview = "embedded_binary_secret", "Credential embedded in binary asset", "***"
            known = set(_EMBEDDED_BINARY_SECRET_RE.findall(old_blob or b""))
            hit = any(m not in known for m in _EMBEDDED_BINARY_SECRET_RE.findall(new_blob))
            if opaque_paths is not None:
                opaque_paths.append(norm)
        else:
            rule_id, description, preview = "unscanned_content", "Undecodable content cannot be scanned", "[UNSCANNED]"
            hit = True
        if not hit or (rule_id, norm, fp) in (allowlist or set()):
            return []
        return [Finding(rule_id, description, norm, 0, preview, fp)]

    old_lines: set[str] = set()
    for text in (decode_text_blob(old_blob) or []) if old_blob else []:
        old_lines.update(text.split("\n"))

    findings: dict[tuple[str, int], Finding] = {}
    high_signal_only = bool(HIGH_SIGNAL_ONLY_PATH_RE.search(norm))
    structured = norm.lower().endswith(".json") and not high_signal_only
    for text in readings:
        lines = text.split("\n")
        added = [(i, line) for i, line in enumerate(lines, start=1) if line not in old_lines]
        for finding in _scan_numbered_lines(
            added,
            norm,
            extra_patterns=extra_patterns,
            for_code_diff=True,
            high_signal_only=high_signal_only,
            allowlist=allowlist,
        ):
            findings.setdefault((finding.rule_id, finding.line_no), finding)
        if structured:
            new_numbers = {i for i, _ in added}
            for finding in _scan_json_structure(text, norm, lines, new_numbers, allowlist or set()):
                findings.setdefault((finding.rule_id, finding.line_no), finding)
    return list(findings.values())


def scan_blob_content(
    rel_path: str,
    blob: bytes,
    *,
    extra_patterns: Iterable[str] = (),
    allow_redact_patterns: Iterable[re.Pattern[str]] = (),
    allowlist: set[tuple[str, str, str]] | None = None,
) -> list[Finding]:
    """Scan a complete blob (no previous version)."""
    return scan_blob_change(
        rel_path,
        blob,
        extra_patterns=extra_patterns,
        allow_redact_patterns=allow_redact_patterns,
        allowlist=allowlist,
    )


_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def scan_unified_diff_added_lines(
    rel_path: str,
    diff_text: str,
    *,
    extra_patterns: Iterable[str] = (),
    allow_redact_patterns: Iterable[re.Pattern[str]] = (),
    allowlist: set[tuple[str, str, str]] | None = None,
) -> list[Finding]:
    """Scan ONLY newly added lines ('+' lines) in a unified diff, tracking hunk boundaries.

    `+++`/`---` are file headers only outside a hunk; inside one, `+++ x` is an added line `++ x`.
    """
    if should_skip_content_scan(rel_path, allow_redact_patterns):
        return []
    added_lines: list[tuple[int, str]] = []
    cur_line = old_left = new_left = 0
    for raw_line in diff_text.split("\n"):
        in_hunk = old_left > 0 or new_left > 0
        if not in_hunk:
            m = _HUNK_HEADER_RE.match(raw_line)
            if m:
                old_left = int(m.group(1)) if m.group(1) is not None else 1
                cur_line = int(m.group(2))
                new_left = int(m.group(3)) if m.group(3) is not None else 1
                continue
            if raw_line.startswith(("+++", "---")):
                continue
        # Lines beyond the declared hunk length are still scanned rather than trusted to be headers.
        if raw_line.startswith("+"):
            added_lines.append((cur_line, raw_line[1:]))
            cur_line += 1
            new_left -= 1
        elif raw_line.startswith("-"):
            old_left -= 1
        elif not raw_line.startswith("\\"):
            cur_line += 1
            old_left -= 1
            new_left -= 1

    return _scan_numbered_lines(
        added_lines,
        rel_path,
        extra_patterns=extra_patterns,
        for_code_diff=True,
        high_signal_only=bool(HIGH_SIGNAL_ONLY_PATH_RE.search(rel_path.replace("\\", "/"))),
        allowlist=allowlist,
    )


# ---------------------------------------------------------------------------
# Optional gitleaks second scan
# ---------------------------------------------------------------------------

_GITLEAKS_LEAK_EXIT = 42


# Used when the global config names no `gitleaks_config`: gitleaks' own rule set, nothing from the tree.
_CONTROLLED_GITLEAKS_CONFIG = """title = "gemini2orca controlled default"

[extend]
useDefault = true
"""


def _gitleaks_env() -> dict[str, str]:
    """Environment without GITLEAKS_* overrides (GITLEAKS_CONFIG would replace the controlled policy)."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GITLEAKS_")}
    env.setdefault("LC_ALL", "C.UTF-8")
    return env


def gitleaks_status(*, cwd: str | None = None) -> dict[str, str]:
    """Return {'exe', 'version'}; both empty when gitleaks is not installed, version empty when it cannot run."""
    exe = shutil.which("gitleaks")
    if not exe:
        return {"exe": "", "version": ""}
    with tempfile.TemporaryDirectory(prefix="g2o_gitleaks_") as scratch:
        res = run_cmd([exe, "version"], check=False, timeout=30, cwd=cwd or scratch, env=_gitleaks_env())
    return {"exe": exe, "version": res.stdout.strip() if res.returncode == 0 else ""}


def _configured_gitleaks_config() -> Path | None:
    """`gitleaks_config` from the global config (the only place it may be set), or None."""
    path, _source, data = load_global_config()
    raw = (data or {}).get("gitleaks_config")
    if raw is None or not str(raw).strip():
        return None
    configured = Path(os.path.expanduser(str(raw).strip()))
    if not configured.is_absolute():
        configured = path.parent / configured
    if not config_file_present(configured, "gitleaks_config"):
        raise ConfigError(f"FAIL-CLOSED: gitleaks_config '{configured}' (set in {path}) does not exist.")
    return configured


def run_required_gitleaks(directory: Path, *, gitleaks_config: Path | str | None = None) -> None:
    """Scan `directory` with gitleaks. Called only when enabled, so every failure mode aborts.

    The scan runs under a controlled policy that nothing in the scanned tree can change: an empty private
    working directory, no GITLEAKS_* variables, an explicit `--config` (the global `gitleaks_config` or a
    built-in default, never the tree's `.gitleaks.toml`) and an explicit empty `--gitleaks-ignore-path`.
    A `.gitleaksignore` at the root of the tree is refused, because gitleaks honours it in addition.
    """
    target_dir = Path(os.path.abspath(directory))
    if os.path.lexists(target_dir / ".gitleaksignore"):
        raise SecurityError(
            "SANITIZATION ABORT (gitleaks): the candidate tree contains a root '.gitleaksignore', which gitleaks "
            "would honour and use to silence findings. Remove it from the published tree (or block it with "
            "'extra_blocked_paths') before pushing."
        )
    config_path = Path(gitleaks_config) if gitleaks_config else _configured_gitleaks_config()
    with tempfile.TemporaryDirectory(prefix="g2o_gitleaks_") as scratch:
        status = gitleaks_status(cwd=scratch)
        if not status["exe"]:
            raise SecurityError(
                "SANITIZATION ABORT (gitleaks): 'enable_gitleaks' is true but gitleaks is not installed or not on PATH. "
                "Install gitleaks, or set 'enable_gitleaks' to false to accept built-in scanning only."
            )
        if config_path is None:
            config_path = Path(scratch) / "gitleaks.toml"
            config_path.write_text(_CONTROLLED_GITLEAKS_CONFIG, encoding="utf-8", newline="\n")
        ignore_path = Path(scratch) / "empty.gitleaksignore"
        ignore_path.write_text("", encoding="utf-8")
        m = re.search(r"(\d+)\.(\d+)", status["version"])
        has_dir_command = bool(m) and (int(m.group(1)), int(m.group(2))) >= (8, 19)
        target = (
            ["dir", str(target_dir)] if has_dir_command else ["detect", "--no-git", "--source", str(target_dir)]
        )
        res = run_cmd(
            [
                status["exe"],
                *target,
                "--config",
                str(config_path),
                "--gitleaks-ignore-path",
                str(ignore_path),
                "--redact",
                "--no-banner",
                "--exit-code",
                str(_GITLEAKS_LEAK_EXIT),
            ],
            check=False,
            cwd=scratch,
            env=_gitleaks_env(),
        )
    if res.returncode == _GITLEAKS_LEAK_EXIT:
        raise SecurityError(
            "SANITIZATION ABORT (gitleaks): gitleaks detected potential secret(s) in the candidate mirror tree. "
            "Run gitleaks locally to inspect and redact before pushing."
        )
    if res.returncode != 0:
        detail = redact_for_display((res.stderr or res.stdout).strip())[-500:]
        raise SecurityError(
            f"SANITIZATION ABORT (gitleaks): the scan itself failed (exit {res.returncode}), so nothing was verified: {detail}"
        )
