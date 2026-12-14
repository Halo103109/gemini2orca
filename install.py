"""Cross-platform multi-host installer for the gemini2orca orca-loop skill."""
from __future__ import annotations
import argparse, hashlib, json, os, shutil, subprocess, sys
from pathlib import Path

VERSION, MANIFEST = "2.1.0", ".g2o-install.json"
LEGACY = ("handoff-orca", "verify-live", "sync-mirror")
SRC = Path(__file__).resolve().parent / "skills" / "orca-loop"
HOSTS = {
    "codex": ".agents/skills/orca-loop", "claude": ".claude/skills/orca-loop",
    "antigravity": ".gemini/config/skills/orca-loop", "cursor": ".cursor/skills/orca-loop",
}


def _is_link(p: Path) -> bool:
    if p.is_symlink() or (hasattr(os.path, "isjunction") and os.path.isjunction(p)): return True
    try: return sys.platform == "win32" and bool(os.lstat(p).st_file_attributes & 0x400)
    except OSError: return False


def _link_dir(src: Path, dst: Path) -> None:
    if sys.platform != "win32": return os.symlink(src, dst, target_is_directory=True)
    r = subprocess.run(["cmd", "/c", "mklink", "/J", str(dst), str(src)], capture_output=True, text=True, errors="replace")
    if r.returncode != 0: raise OSError(r.stderr.strip() or r.stdout.strip() or "mklink /J failed")


def _hashes(root: Path) -> dict[str, str]:
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file() and p.name != MANIFEST and "__pycache__" not in p.parts and p.suffix != ".pyc"}


def _copy_managed(src: Path, dst: Path) -> None:
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    meta = {"managed_by": "gemini2orca", "version": VERSION, "source": str(src), "files": _hashes(dst)}
    (dst / MANIFEST).write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _inspect(dst: Path, src: Path) -> tuple[str, list[str]]:
    if not dst.exists() and not _is_link(dst): return "missing", []
    if _is_link(dst): return ("linked", []) if dst.exists() and dst.resolve() == src.resolve() else ("conflict", [str(dst)])
    try: meta = json.loads((dst / MANIFEST).read_text(encoding="utf-8")) if dst.is_dir() else {}
    except (OSError, json.JSONDecodeError): meta = {}
    if isinstance(meta, dict) and meta.get("managed_by") == "gemini2orca" and isinstance(meta.get("files"), dict):
        cur, exp = _hashes(dst), meta["files"]
        diff = sorted(k for k in set(cur) | set(exp) if cur.get(k) != exp.get(k))
        return ("modified", diff) if diff else ("copied", [])
    return "conflict", [str(dst)]


def _targets(host: str, home: Path) -> tuple[list[tuple[str, Path]], bool]:
    paths = {k: home / rel for k, rel in HOSTS.items()}
    native_ag = (home / ".gemini/config/plugins/gemini2orca").exists()
    if host != "auto":
        if host == "antigravity" and native_ag: print("[note] Native Antigravity plugin exists; installing skill as requested.")
        return (list(paths.items()) if host == "all" else [(host, paths[host])]), native_ag
    probes = (("codex", (".codex", ".agents")), ("claude", (".claude",)), ("antigravity", (".gemini",)), ("cursor", (".cursor",)))
    chosen = [(n, paths[n]) for n, ds in probes if any((home / d).exists() for d in ds) and not (n == "antigravity" and native_ag)]
    if native_ag and (home / ".gemini").exists(): print("[note] Native Antigravity plugin present; skipping duplicate skill registration.")
    if {"codex", "cursor"} <= {h for h, _ in chosen}: print("[note] Modern Cursor also discovers ~/.agents/skills; installing ~/.cursor/skills/orca-loop too.")
    if not chosen and not native_ag:
        print("[note] No host detected; defaulting to codex (~/.agents/skills/orca-loop).")
        chosen = [("codex", paths["codex"])]
    return chosen, native_ag


def _apply(name: str, dst: Path, args: argparse.Namespace) -> bool:
    state, diff = _inspect(dst, SRC)
    extra = f" ({', '.join(diff)})" if state == "modified" else ""
    rm_link = os.rmdir if sys.platform == "win32" else Path.unlink
    if args.check:
        lbl = {"linked": "linked", "copied": "copied [ok]", "modified": "copied [modified]"}.get(state, state)
        print(f"[{name}] {lbl}: {dst}{extra}")
        return state in ("linked", "copied")
    if state in ("conflict", "modified"):
        print(f"[{name}] REFUSED ({state}): {dst}{extra}", file=sys.stderr)
        return False
    if args.uninstall:
        if state == "linked": rm_link(dst)
        elif state == "copied": shutil.rmtree(dst)
        print(f"[{name}] {'missing' if state == 'missing' else 'removed ' + state}: {dst}")
        return True
    if state == "linked" and not args.copy:
        print(f"[{name}] linked (up to date): {dst}")
        return True
    if state == "linked": rm_link(dst)
    elif state == "copied": shutil.rmtree(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    mode = "copied"
    if not args.copy:
        try: _link_dir(SRC, dst); mode = "linked"
        except OSError as exc: print(f"[warn] Link failed ({exc}); falling back to copy.")
    if mode == "copied": _copy_managed(SRC, dst)
    print(f"[{name}] {mode}: {dst}")
    return True


def main(argv: list[str] | None = None) -> int:
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"): s.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Install gemini2orca orca-loop skill for AI coding hosts.")
    ap.add_argument("--host", choices=("auto", "antigravity", "codex", "claude", "cursor", "all"), default="auto")
    for f in ("--copy", "--check", "--uninstall"): ap.add_argument(f, action="store_true")
    args = ap.parse_args(argv)
    if args.check and args.uninstall: ap.error("--check and --uninstall cannot be combined")
    if not SRC.is_dir():
        print(f"[error] Source skill not found: {SRC}", file=sys.stderr)
        return 1
    targets, native_ag = _targets(args.host, Path.home())
    ok = True if (not targets and native_ag) else all([_apply(n, d, args) for n, d in targets])
    for parent in dict.fromkeys(d.parent for _, d in targets if d.parent.is_dir()):
        found = [n for n in LEGACY if (parent / n).exists() or _is_link(parent / n)]
        if found: print(f"[hint] Obsolete v1 skills in {parent}: {', '.join(found)} (remove manually)")
    if ok and not args.check and not args.uninstall and not shutil.which("gitleaks"):
        cmd = ("winget install --id Gitleaks.Gitleaks -e" if sys.platform == "win32" else
               "brew install gitleaks" if sys.platform == "darwin" else "gitleaks v8 Releases")
        print(f"[hint] gitleaks not on PATH (needed for default secret scanning): {cmd}; or set gitleaks_bin / secret_scan in config.")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
