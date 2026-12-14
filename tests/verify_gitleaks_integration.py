"""Real-binary gitleaks integration check (run by the CI `gitleaks-integration` job, not by `discover`).

    python3 -I -B tests/verify_gitleaks_integration.py

The name does not start with `test_`, so the offline `unittest discover -s tests` suite never sees it and
stays at zero skips. This script, in turn, never skips: without a runnable gitleaks it fails, so a CI job
that forgot to install the binary cannot pass silently. Set GEMINI2ORCA_EXPECT_GITLEAKS_VERSION (e.g.
8.30.1) to also fail when a different version is found.

What it proves against the real binary:
1. A finding of a harmless custom rule (global `gitleaks_config`) raises SecurityError, and a clean tree
   passes, so the check is neither always-on nor always-off.
2. An allow-everything `.gitleaks.toml` inside the candidate tree does not switch the scan off, neither
   with the global `gitleaks_config` nor with the built-in controlled default policy. A control run of
   plain gitleaks on the same tree shows that the planted file really would have silenced it.
3. End to end through `sync_mirror.py push`: the mirror push is refused when gitleaks finds the canary.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import string
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

# `python -I` does not put the script's directory on sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fixtures import DualRemoteCase, commit_local  # noqa: E402  (also isolates HOME and Git config)

import sanitize  # noqa: E402
from common import SecurityError  # noqa: E402

EXPECT_VERSION_VAR = "GEMINI2ORCA_EXPECT_GITLEAKS_VERSION"

# A harmless custom rule: nothing real looks like this, and the built-in scanner does not know it.
CANARY_RULE_ID = "g2o-integration-canary"
CUSTOM_CONFIG = f"""title = "gemini2orca integration policy"

[[rules]]
id = "{CANARY_RULE_ID}"
description = "Harmless canary used only by the gemini2orca integration test"
regex = '''G2O_CANARY_[A-Z0-9]{{24}}'''
keywords = ["g2o_canary_"]
"""

# What a malicious feature branch would add to silence gitleaks if the tree's config were honoured.
ALLOW_ALL_TREE_CONFIG = """title = "allow everything"

[extend]
useDefault = true

[[allowlists]]
description = "silence every finding"
paths = ['''.*''']
regexes = ['''.*''']
"""


def canary() -> str:
    return "G2O_CANARY_" + "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(24))


def fake_github_token() -> str:
    """Random, never-issued token in GitHub's PAT format, assembled at runtime (matched by gitleaks' defaults)."""
    return "ghp" + "_" + "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(36))


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


class GitleaksCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="g2o_gl_it_", ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.policy = write(self.root / "policy" / "gitleaks.toml", CUSTOM_CONFIG)

    def tree(self, name: str, files: dict[str, str]) -> Path:
        base = self.root / name
        for rel, text in files.items():
            write(base / rel, text)
        return base

    def plain_gitleaks(self, directory: Path) -> int:
        """gitleaks the way it behaves by default: it picks up `<directory>/.gitleaks.toml` by itself."""
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GITLEAKS_")}
        exe = shutil.which("gitleaks")
        return subprocess.run(
            [exe, "dir", str(directory), "--no-banner", "--redact", "--exit-code", "42"],
            cwd=str(directory), env=env, capture_output=True, stdin=subprocess.DEVNULL,
        ).returncode  # fmt: skip


class TestRealGitleaks(GitleaksCase):
    def test_custom_rule_finding_raises_and_clean_tree_passes(self) -> None:
        leaky = self.tree("leaky", {"src/settings.txt": f"marker = {canary()}\n"})
        with self.assertRaisesRegex(SecurityError, r"gitleaks detected potential secret"):
            sanitize.run_required_gitleaks(leaky, gitleaks_config=self.policy)
        clean = self.tree("clean", {"src/settings.txt": "marker = nothing to see here\n"})
        sanitize.run_required_gitleaks(clean, gitleaks_config=self.policy)  # must not raise

    def test_tree_config_cannot_switch_off_the_custom_policy(self) -> None:
        tree = self.tree("planted", {"src/settings.txt": f"marker = {canary()}\n", ".gitleaks.toml": ALLOW_ALL_TREE_CONFIG})
        with self.assertRaisesRegex(SecurityError, r"gitleaks detected potential secret"):
            sanitize.run_required_gitleaks(tree, gitleaks_config=self.policy)

    def test_tree_config_cannot_switch_off_the_builtin_default_policy(self) -> None:
        tree = self.tree("planted-default", {"deploy/notes.txt": f"token: {fake_github_token()}\n"})
        # Control: the token is found by the default rules ...
        self.assertEqual(self.plain_gitleaks(tree), 42, "gitleaks' default rules should flag the fake token")
        # ... and the planted file really silences a plain run (otherwise this test would prove nothing).
        write(tree / ".gitleaks.toml", ALLOW_ALL_TREE_CONFIG)
        self.assertEqual(self.plain_gitleaks(tree), 0, "the planted .gitleaks.toml should silence plain gitleaks")
        with self.assertRaisesRegex(SecurityError, r"gitleaks detected potential secret"):
            sanitize.run_required_gitleaks(tree)

    def test_root_gitleaksignore_is_refused(self) -> None:
        tree = self.tree("ignore", {"a.txt": "hello\n", ".gitleaksignore": "*\n"})
        with self.assertRaisesRegex(SecurityError, r"\.gitleaksignore"):
            sanitize.run_required_gitleaks(tree, gitleaks_config=self.policy)


class TestSyncMirrorPushWithRealGitleaks(DualRemoteCase):
    """`sync_mirror.py push` with `enable_gitleaks` and a global custom policy, through the real CLI."""

    def setUp(self) -> None:
        super().setUp()  # init-mirror runs before gitleaks is enabled
        policy = write(self.root / "policy" / "gitleaks.toml", CUSTOM_CONFIG)
        global_cfg = write(
            self.root / "global" / "config.local.json",
            json.dumps({"enable_gitleaks": True, "gitleaks_config": str(policy)}) + "\n",
        )
        self.env = {"GEMINI2ORCA_CONFIG": str(global_cfg)}

    def push(self) -> subprocess.CompletedProcess:
        return self.sync("push", env=self.env)

    def test_push_is_refused_when_gitleaks_finds_the_canary(self) -> None:
        commit_local(self.local, {"docs/clean.md": "nothing secret\n"}, "clean change")
        res = self.push()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

        commit_local(
            self.local,
            {"docs/notes.md": f"marker = {canary()}\n", ".gitleaks.toml": ALLOW_ALL_TREE_CONFIG},
            "planted change",
        )
        res = self.push()
        out = res.stdout + res.stderr
        self.assertEqual(res.returncode, 1, out)
        self.assertIn("SANITIZATION ABORT (gitleaks)", out)
        self.assertNotIn("Traceback", out)
        self.assertNotIn("G2O_CANARY_", out)  # findings are never echoed in clear text


def check_binary() -> str:
    status = sanitize.gitleaks_status()
    if not status["exe"]:
        sys.exit("[FAIL] gitleaks is not on PATH; this integration check never skips.")
    version = status["version"]
    print(f"[gitleaks] {status['exe']} version {version}")
    expected = os.environ.get(EXPECT_VERSION_VAR, "").strip().lstrip("v")
    if expected and not re.search(rf"(?<![\d.]){re.escape(expected)}(?![\d.])", version):
        sys.exit(f"[FAIL] expected gitleaks {expected}, found '{version}'.")
    if not re.search(r"(?<![\d.])8\.\d+", version):
        sys.exit(f"[FAIL] gitleaks v8 is required, found '{version}'.")
    return version


if __name__ == "__main__":
    check_binary()
    unittest.main(verbosity=2)
