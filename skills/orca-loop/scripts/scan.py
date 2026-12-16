"""Outbound safety: blocked paths, high-risk review paths, private-network text checks and a controlled gitleaks run.

Generic secret detection is gitleaks' job (v8.19+, `stdin` for text and `dir` for trees, original file names).
This module adds only what gitleaks does not cover: private/intranet addresses, credentials embedded in URLs and
the user's own `extra_redact_patterns`. Nothing in the scanned content can change the gitleaks policy.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import gitx
from gitx import SecurityError

BLOCKED_PATTERNS = tuple(re.compile(p, re.IGNORECASE) for p in (
    r"(^|/)\.env(?!\.(example|sample|template)$)[^/]*(/|$)",
    r"(^|/)[^/]+\.env$",
    r"(^|/)secrets?/",
    r"\.(pem|key|p12|pfx|tfvars)$",
    r"(^|/)id_(rsa|dsa|ecdsa|ed25519)$",
    r"(^|/)\.(npmrc|pypirc|git-credentials|gitmodules|gitleaksignore)$",
    r"(^|/)\.gitleaks\.toml$",
    r"(^|/)credentials[^/]*\.json$",
))

# Paths that can run code, change dependencies or steer an agent: highlighted for a careful diff review.
HIGH_RISK_PATTERNS = tuple(re.compile(p, re.IGNORECASE) for p in (
    r"(^|/)(scripts?|bin|tools)/",
    r"(^|/)(GNUmakefile|Makefile|[^/]*\.mk|justfile|Dockerfile[^/]*|docker-compose[^/]*\.ya?ml|compose\.ya?ml)$",
    r"(^|/)(package\.json|pyproject\.toml|setup\.py|setup\.cfg|Pipfile|Cargo\.toml|go\.mod|requirements[^/]*\.txt)$",
    r"(^|/)(conftest|sitecustomize|usercustomize)\.py$|\.pth$",
    r"(^|/)(\.husky|\.githooks|\.devcontainer|\.vscode|\.github/workflows|\.github/actions)/",
    r"(^|/)(\.gitattributes|\.gitlab-ci\.ya?ml|\.pre-commit-config\.ya?ml|\.envrc)$",
    r"(^|/)(AGENTS|CLAUDE|GEMINI|SKILL)\.md$|(^|/)\.(agents|claude|cursor|gemini)/",
    r"(^|/)(migrations|alembic)/",
))

_PRIVATE_NETWORKS = tuple(ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",  # RFC 1918
    "100.64.0.0/10",  # RFC 6598 CGNAT shared space (ipaddress' is_private does not include it)
    "169.254.0.0/16",  # RFC 3927 IPv4 link-local
    "fc00::/7",  # RFC 4193 unique local
    "fe80::/10",  # IPv6 link-local
))
# Look-behinds skip version strings such as v1.2.3.4; brackets, ports and CIDR suffixes are allowed around.
_IPV4_RE = re.compile(r"(?<![\w.])((?:\d{1,3}\.){3}\d{1,3})(?!\w|\.\d)")
_IPV6_RE = re.compile(r"(?<![\w:.])\[?((?:[0-9a-f]{0,4}:){2,7}(?:(?:\d{1,3}\.){3}\d{1,3}|[0-9a-f]{0,4}))", re.IGNORECASE)
_URL_CREDENTIALS_RE = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s/@:]+:[^\s/@]+@")
# Intranet host names, also as SSH/SCP targets (user@build.corp:repo.git); `config.local.json` is a file name.
_INTRANET_RE = re.compile(r"(?i)(?<![\w.-])(?:[a-z0-9-]+\.)+(?:internal|corp|lan|local|intranet)(?![\w-]|\.\w)")

MIN_GITLEAKS = (8, 19)
LEAK_EXIT = 42
_DEFAULT_POLICY = "[extend]\nuseDefault = true\n"


def _normalize(path: str) -> str:
    """Forward slashes, and no trailing dots or spaces (Windows drops them: `.env.` is `.env`)."""
    return "/".join(part.rstrip(". ") or part for part in path.replace("\\", "/").split("/"))


def is_blocked_path(path: str, extra: tuple | list = ()) -> bool:
    norm = _normalize(path)
    return any(pattern.search(norm) for pattern in (*BLOCKED_PATTERNS, *extra))


def is_high_risk(path: str) -> bool:
    norm = _normalize(path)
    return any(pattern.search(norm) for pattern in HIGH_RISK_PATTERNS)


def _private_ip(raw: str) -> bool:
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return any(ip.version == net.version and ip in net for net in _PRIVATE_NETWORKS)


def network_findings(text: str, extra: tuple | list = ()) -> list[str]:
    """Rule names with line numbers (never the matched values) for private-network data in `text`."""
    hits = []
    for number, line in enumerate(text.splitlines(), 1):
        rules = set()
        if any(_private_ip(m.group(1)) for m in _IPV4_RE.finditer(line)):
            rules.add("private-ipv4")
        if any(_private_ip(m.group(1)) for m in _IPV6_RE.finditer(line)):
            rules.add("private-ipv6")
        if _URL_CREDENTIALS_RE.search(line):
            rules.add("url-credentials")
        if _INTRANET_RE.search(line):
            rules.add("intranet-host")
        rules.update(f"extra_redact_patterns[{i}]" for i, pattern in enumerate(extra) if pattern.search(line))
        hits.extend(f"{rule} at line {number}" for rule in sorted(rules))
    return hits


def install_hint() -> str:
    if sys.platform == "darwin":
        return "brew install gitleaks"
    if sys.platform == "win32":
        return "winget install --id Gitleaks.Gitleaks -e"
    return ("download gitleaks_<version>_linux_x64.tar.gz from https://github.com/gitleaks/gitleaks/releases, "
            "verify its checksum and put `gitleaks` on PATH")


def _env() -> dict[str, str]:
    """No GITLEAKS_* variables: GITLEAKS_CONFIG and friends would replace the controlled policy."""
    return {k: v for k, v in os.environ.items() if not k.upper().startswith("GITLEAKS_")}


def find_gitleaks(conf=None) -> tuple[str, str]:
    """(path, version); the version is '' when gitleaks is missing or does not run."""
    configured = getattr(conf, "gitleaks_bin", None) if conf is not None else None
    exe = str(configured) if configured else (shutil.which("gitleaks") or "")
    if not exe:
        return "", ""
    with tempfile.TemporaryDirectory(prefix="orca_loop_gl_") as tmp:
        proc = gitx.run([exe, "version"], cwd=tmp, env=_env(), timeout=60)
    return exe, gitx.text(proc.stdout).strip() if proc.returncode == 0 else ""


def version_ok(version: str) -> bool:
    match = re.search(r"(\d+)\.(\d+)", version)
    return bool(match) and (int(match.group(1)), int(match.group(2))) >= MIN_GITLEAKS


def require_gitleaks(conf=None) -> str:
    exe, version = find_gitleaks(conf)
    if not exe:
        raise SecurityError(
            f"FAIL-CLOSED: gitleaks is not installed, so nothing is sent unscanned. Install it: {install_hint()} "
            '(or set global "gitleaks_bin" for an offline binary, or "secret_scan": false for non-sensitive repos).'
        )
    if not version_ok(version):
        raise SecurityError(f"FAIL-CLOSED: gitleaks at {exe} reports version '{version or 'unknown'}'; 8.19+ is required.")
    return exe


def _warn_disabled(conf, label: str) -> None:
    if not getattr(conf, "warn_scan_disabled", True):
        return
    src = getattr(conf, "sources", {}).get("secret_scan", "config")
    msg = (f"[WARN] secret_scan is disabled ({src}); outbound {label} was not scanned. "
           'Set "warn_scan_disabled": false in config to silence this reminder.')
    print(f"\033[33m{msg}\033[0m" if sys.stderr.isatty() else msg, file=sys.stderr)


def _run_gitleaks(argv: list[str], data: bytes | None, cwd: str) -> subprocess.CompletedProcess:
    return gitx.run(argv, cwd=cwd, data=data, env=_env())


def _gitleaks(target: list[str], data: bytes | None, conf, label: str, root: str = "") -> None:
    """Run gitleaks' default rules, then the global `gitleaks_config` as an additional check (never instead)."""
    exe = require_gitleaks(conf)
    with tempfile.TemporaryDirectory(prefix="orca_loop_gl_") as tmp:
        default = Path(tmp, "default.toml")
        default.write_text(_DEFAULT_POLICY, encoding="utf-8")
        ignore = Path(tmp, "empty.gitleaksignore")
        ignore.write_text("", encoding="utf-8")
        for number, policy in enumerate([default, *([conf.gitleaks_config] if conf.gitleaks_config else [])]):
            report = Path(tmp, f"report-{number}.json")
            argv = [
                exe, *target, "--config", str(policy), "--gitleaks-ignore-path", str(ignore),
                "--ignore-gitleaks-allow", "--redact", "--no-banner", "--exit-code", str(LEAK_EXIT),
                "--report-format", "json", "--report-path", str(report),
            ]
            proc = _run_gitleaks(argv, data, tmp)
            if proc.returncode == LEAK_EXIT:
                raise SecurityError(f"SECURITY ABORT ({label}): gitleaks found {_describe(report, root)}. Nothing was sent.")
            if proc.returncode != 0:
                detail = gitx.clean(gitx.text(proc.stderr or proc.stdout).strip())[-400:]
                raise SecurityError(f"SECURITY ABORT ({label}): gitleaks failed (exit {proc.returncode}), nothing was verified: {detail}")


def _describe(report: Path, root: str) -> str:
    """RuleID and file:line of each finding; the secret itself is never read back or shown."""
    try:
        findings = json.loads(report.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "potential secrets (the report was unreadable)"
    items = []
    root_norm = root.replace("\\", "/").rstrip("/") if root else ""
    for finding in findings[:20]:
        file = str(finding.get("File") or "").replace("\\", "/")
        if root_norm and file.lower().startswith(root_norm.lower() + "/"):
            file = file[len(root_norm) + 1:]
        where = f"{file}:{finding.get('StartLine')}" if file else f"line {finding.get('StartLine')}"
        items.append(gitx.clean(f"{finding.get('RuleID')} at {where}"))
    return f"{len(findings)} finding(s): " + "; ".join(items)


def check_text(text: str, label: str, conf) -> None:
    """Fail closed unless outbound `text` passes the network checks and gitleaks (via stdin)."""
    if not getattr(conf, "secret_scan", True):
        _warn_disabled(conf, label)
        return
    hits = network_findings(text, conf.extra_redact_patterns)
    if hits:
        raise SecurityError(f"SECURITY ABORT ({label}): {', '.join(hits[:20])}. Remove or generalise these; nothing was sent.")
    _gitleaks(["stdin"], text.encode("utf-8"), conf, label)


def check_tree(directory: Path, conf, label: str) -> None:
    """Fail closed unless the materialized tree passes the network checks (UTF-8 files) and `gitleaks dir`."""
    if not getattr(conf, "secret_scan", True):
        _warn_disabled(conf, label)
        return
    for name in (".gitleaks.toml", ".gitleaksignore"):
        if os.path.lexists(directory / name):
            raise SecurityError(f"SECURITY ABORT ({label}): the candidate tree contains {name}, which could silence gitleaks.")
    hits = []
    for path in sorted(directory.rglob("*")):
        if path.is_file() and not path.is_symlink():
            try:
                content = path.read_bytes().decode("utf-8")
            except UnicodeDecodeError:
                continue
            rel = path.relative_to(directory).as_posix()
            hits.extend(f"{gitx.clean(rel)}: {hit}" for hit in network_findings(content, conf.extra_redact_patterns))
    if hits:
        raise SecurityError(f"SECURITY ABORT ({label}): {'; '.join(hits[:20])}. Nothing was pushed.")
    _gitleaks(["dir", str(directory)], None, conf, label, root=str(directory))
