"""Unit tests for the v2.0 multi-host installer (install.py)."""
from __future__ import annotations
import contextlib, io, json, os, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import install


class TestInstaller(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "测试 目录" / "home with space"
        self.home.mkdir(parents=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(Path, "home", return_value=self.home), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = install.main(list(args))
        return rc, out.getvalue(), err.getvalue()

    def test_default_link_idempotent_and_uninstall_keeps_source(self) -> None:
        dst = self.home / ".agents/skills/orca-loop"
        rc, out, _ = self._run("--host", "codex")
        self.assertEqual(rc, 0, out)
        self.assertTrue(install._is_link(dst) and dst.resolve() == install.SRC.resolve())
        rc2, out2, _ = self._run("--host", "codex")
        self.assertEqual(rc2, 0)
        self.assertIn("up to date", out2)
        rc_chk, out_chk, _ = self._run("--host", "codex", "--check")
        self.assertEqual(rc_chk, 0)
        self.assertIn("linked", out_chk)
        rc_un, _, _ = self._run("--host", "codex", "--uninstall")
        self.assertEqual(rc_un, 0)
        self.assertFalse(dst.exists() or install._is_link(dst))
        self.assertTrue((install.SRC / "SKILL.md").is_file())

    def test_copy_mode_manifest_check_and_uninstall(self) -> None:
        dst = self.home / ".claude/skills/orca-loop"
        rc, _, _ = self._run("--host", "claude", "--copy")
        self.assertEqual(rc, 0)
        self.assertFalse(install._is_link(dst))
        self.assertTrue((dst / "SKILL.md").is_file() and (dst / "references/verify.md").is_file())
        meta = json.loads((dst / install.MANIFEST).read_text(encoding="utf-8"))
        self.assertEqual((meta["managed_by"], meta["version"]), ("gemini2orca", install.VERSION))
        self.assertIn("SKILL.md", meta["files"])
        self.assertIn("references/mirror.md", meta["files"])
        rc_chk, out_chk, _ = self._run("--host", "claude", "--check")
        self.assertEqual(rc_chk, 0)
        self.assertIn("copied [ok]", out_chk)
        rc_un, _, _ = self._run("--host", "claude", "--uninstall")
        self.assertEqual(rc_un, 0)
        self.assertFalse(dst.exists())

    def test_link_oserror_falls_back_to_managed_copy(self) -> None:
        dst = self.home / ".cursor/skills/orca-loop"
        with mock.patch.object(install, "_link_dir", side_effect=OSError("symlink blocked")):
            rc, out, _ = self._run("--host", "cursor")
        self.assertEqual(rc, 0)
        self.assertIn("falling back to copy", out)
        self.assertTrue((dst / install.MANIFEST).is_file())
        self.assertEqual(self._run("--host", "cursor", "--check")[0], 0)

    def test_conflict_and_modified_copy_protection(self) -> None:
        unmanaged = self.home / ".agents/skills/orca-loop"
        unmanaged.mkdir(parents=True)
        marker = unmanaged / "custom.txt"
        marker.write_text("keep", encoding="utf-8")
        self.assertNotEqual(self._run("--host", "codex")[0], 0)
        self.assertNotEqual(self._run("--host", "codex", "--check")[0], 0)
        self.assertNotEqual(self._run("--host", "codex", "--uninstall")[0], 0)
        self.assertEqual(marker.read_text(encoding="utf-8"), "keep")

        managed = self.home / ".claude/skills/orca-loop"
        self.assertEqual(self._run("--host", "claude", "--copy")[0], 0)
        (managed / "SKILL.md").write_text("user edit", encoding="utf-8")
        rc_ins, _, err_ins = self._run("--host", "claude", "--copy")
        self.assertNotEqual(rc_ins, 0)
        self.assertIn("SKILL.md", err_ins)
        rc_chk, out_chk, _ = self._run("--host", "claude", "--check")
        self.assertNotEqual(rc_chk, 0)
        self.assertIn("copied [modified]", out_chk)
        self.assertNotEqual(self._run("--host", "claude", "--uninstall")[0], 0)
        self.assertEqual((managed / "SKILL.md").read_text(encoding="utf-8"), "user edit")

    def test_auto_detection_native_antigravity_and_legacy_hint(self) -> None:
        (self.home / ".gemini/config/plugins/gemini2orca").mkdir(parents=True)
        rc, out, _ = self._run("--host", "auto")
        self.assertEqual(rc, 0)
        self.assertIn("skipping duplicate", out)
        self.assertFalse((self.home / ".gemini/config/skills/orca-loop").exists())

        legacy = self.home / ".agents/skills/handoff-orca"
        legacy.mkdir(parents=True)
        (self.home / ".codex").mkdir(exist_ok=True)
        rc2, out2, _ = self._run("--host", "auto")
        self.assertEqual(rc2, 0)
        self.assertIn("handoff-orca", out2)
        self.assertTrue(legacy.is_dir())

    def test_cli_subprocess_with_cjk_home_and_all_hosts(self) -> None:
        env = {**os.environ, "HOME": str(self.home), "USERPROFILE": str(self.home)}
        r = subprocess.run(
            [sys.executable, "-I", "-B", str(ROOT / "install.py"), "--host", "all"],
            env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for rel in install.HOSTS.values():
            self.assertTrue((self.home / rel / "SKILL.md").is_file())

    def test_post_install_gitleaks_hint_only_when_missing(self) -> None:
        with mock.patch("shutil.which", return_value=None):
            rc, out, _ = self._run("--host", "codex")
            self.assertEqual(rc, 0)
            self.assertIn("gitleaks not on PATH", out)
            self.assertNotIn("gitleaks not on PATH", self._run("--host", "codex", "--check")[1])
        with mock.patch("shutil.which", return_value="/usr/bin/gitleaks"):
            self.assertNotIn("gitleaks not on PATH", self._run("--host", "codex")[1])


if __name__ == "__main__":
    unittest.main()
