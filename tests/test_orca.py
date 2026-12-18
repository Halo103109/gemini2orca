"""v2 Orca commands: dispatch pre-flight and launch reporting, wait, read, reply and status."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from support import CANARY, RepoCase, git, write

import gitx
import orca

_find_orca = orca.find_orca  # RepoCase replaces it with a fake


class OrcaCase(RepoCase):
    def setUp(self) -> None:
        super().setUp()
        self.body = write(self.tmp / "body.md", "Fix the login page.\nAcceptance: tests pass.\n")

    def dispatch(self, *extra: str) -> tuple[int, str]:
        return self.cli("dispatch", "--title", "Fix login", "--body-file", str(self.body), *extra)

    def creates(self) -> list[list[str]]:
        return self.orca.find("worktree", "create")


class DispatchTest(OrcaCase):
    def test_launch_with_unique_env_and_repo(self) -> None:
        rc, output = self.dispatch("--issue", "7", "--branch", "feat-x", "--model", "opus", "--effort", "high")
        self.assertEqual(rc, 0, output)
        argv = self.creates()[0]
        pairs = dict(zip(argv[2::2], argv[3::2]))
        self.assertEqual(
            {k: pairs[k] for k in ("--environment", "--repo", "--base-branch", "--name", "--agent", "--surface", "--branch", "--issue")},
            {"--environment": "devbox", "--repo": "id:r1", "--base-branch": "main", "--name": "feat-x", "--agent": "claude",
             "--surface": "chat", "--branch": "feat-x", "--issue": "7"},
        )
        prompt = next(a for a in argv if a.startswith("--prompt="))
        for text in ("Fix the login page.", "严禁合并、推送或改写 `main`", "严禁关闭 Issue", "离线单测"):
            self.assertIn(text, prompt)
        self.assertIn("--no-parent", argv)
        self.assertEqual(argv[-1], "--json")
        for line in ("SESSION_ID=orca_session_id:s-1", "BRANCH=feat-x", "REQUEST_ID=req-1"):
            self.assertIn(line, output)
        self.assertFalse(self.orca.find("issue"))

    def test_dry_run_and_outbound_scan_create_nothing(self) -> None:
        self.assertIn("[DRY-RUN]", self.dispatch("--dry-run")[1])
        stdin_scans = [argv for argv in self.gitleaks.calls if argv[1] == "stdin"]
        self.assertTrue(stdin_scans)
        write(self.body, f"Use key {CANARY}\n")
        self.assertIn("SECURITY ABORT (dispatch)", self.dispatch()[1])
        write(self.body, "Database at 192.168.10.5\n")
        self.assertIn("private-ipv4", self.dispatch()[1])
        write(self.body, "fine\n")
        self.assertIn("SECURITY ABORT (dispatch)", self.dispatch("--branch", f"fix-{CANARY}")[1])
        self.gitleaks.version = ""
        self.assertIn("gitleaks is not installed", self.dispatch()[1])
        self.assertEqual(self.creates(), [])

    def test_preflight_failures_create_nothing(self) -> None:
        self.assertIn("Base branch 'develop' does not exist", self.dispatch("--base-branch", "develop")[1])
        envs = {"ok": True, "result": {"environments": [{"name": "a"}, {"name": "b"}]}}
        self.orca.answers["environment list"] = (0, envs)
        self.assertIn("No unique Orca environment (2 are paired; available: a, b)", self.dispatch()[1])
        self.assertIn("No unique Orca repository", self.dispatch("--orca-env", "a", "--orca-repo", "name:nope")[1])
        self.orca.answers["status"] = (1, {"ok": False, "error": {"message": "runtime offline"}})
        self.assertIn("Orca runtime is not ready", self.dispatch()[1])
        self.assertEqual(self.creates(), [])

    def test_repo_without_owner_match_is_ambiguous(self) -> None:
        self.project_config(remote="origin")
        self.orca.answers["repo list"] = (0, {"ok": True, "result": {"repos": [{"id": "z", "displayName": "app"}]}})
        self.assertIn("remote is acme/app: 0 match(es)", self.dispatch()[1])
        self.assertEqual(self.dispatch("--orca-repo", "name:app")[0], 0)

    def test_windows_remote_paths_yield_owner_and_repo(self) -> None:
        git(self.repo, "remote", "set-url", "origin", "C:\\Users\\dev\\acme\\app.git")
        self.assertEqual(orca.remote_slug(gitx.open_repo(str(self.repo)), "origin"), "acme/app")
        record = {"gitRemoteIdentity": {"remoteUrl": "D:\\repos\\Acme\\App.git\\"}}
        self.assertEqual(orca._repo_slugs(record), {"acme/app"})
        self.assertEqual(orca.slug_of("https://github.com/acme/app.git"), "acme/app")

    def test_argument_validation(self) -> None:
        for bad in ("0", "-3", "abc", "1.5"):
            with self.assertRaises(SystemExit):
                self.dispatch("--issue", bad)
        self.assertIn("--effort needs --model", self.dispatch("--effort", "high")[1])
        self.assertIn("--surface must be 'chat' or 'terminal'", self.dispatch("--surface", "web")[1])
        self.assertIn("Invalid --branch", self.dispatch("--branch", "bad branch")[1])
        write(self.body, "x" * 25_000)
        self.assertIn("limit 24000", self.dispatch()[1])
        write(self.body, "   \n")
        self.assertIn("is empty", self.dispatch()[1])
        self.assertEqual(self.creates(), [])

    def test_terminal_fallback_aborts_with_handle_and_no_outbox(self) -> None:
        result = {"launch": {"outcome": {"kind": "terminal", "handle": "term_9"}, "receipt": {"detail": "no chat support"}}}
        self.orca.answers["worktree create"] = (0, {"ok": True, "result": result})
        rc, output = self.dispatch()
        self.assertEqual(rc, 1)
        self.assertIn("terminal agent instead of a chat (handle=term_9; no chat support)", output)
        self.assertNotIn("SESSION_ID=", output)
        self.assertEqual(sorted(p.name for p in (self.repo / ".git").iterdir() if "outbox" in p.name), [])
        # Antigravity defaults to terminal surface (and --surface terminal is accepted explicitly)
        rc2, out2 = self.dispatch("--agent", "antigravity")
        self.assertEqual(rc2, 0, out2)
        self.assertIn("--surface", self.creates()[-1])
        self.assertEqual(self.creates()[-1][self.creates()[-1].index("--surface") + 1], "terminal")
        self.assertIn("SESSION_ID=term_9", out2)
        self.assertIn("TERMINAL_HANDLE=term_9", out2)

    def test_launch_failure_prints_error_and_operation_id_without_retry(self) -> None:
        failure = {"ok": False, "error": {"message": "runtime_timeout", "data": {"operationId": "op-42"}}}
        self.orca.answers["worktree create"] = (1, failure)
        rc, output = self.dispatch()
        self.assertEqual(rc, 1)
        self.assertIn("orca worktree create failed: runtime_timeout", output)
        self.assertIn("--retry-launch op-42", output)
        self.assertEqual(len(self.creates()), 1)


class SessionTest(OrcaCase):
    def test_wait_clamps_and_maps_exit_codes(self) -> None:
        rc, output = self.cli("wait", "--request-id", "req-1", "--timeout", "5000", "--max-timeout", "9000")
        self.assertEqual(rc, 0)
        self.assertIn("clamped to 1800s", output)
        self.assertIn("WAIT_STATUS=done", output)
        self.assertEqual(self.orca.find("agent", "wait")[0][6], "600")
        self.orca.answers["agent wait"] = (2, {"ok": True, "result": {"status": "timed_out"}})
        self.assertEqual(self.cli("wait", "--request-id", "req-1", "--timeout", "1")[0], 2)
        self.orca.answers["agent wait"] = (1, {"ok": False, "error": {"message": "unknown request"}})
        rc, output = self.cli("wait", "--request-id", "req-1", "--json")
        self.assertEqual(rc, 1)
        self.assertFalse(json.loads(output.splitlines()[0])["ok"])
        self.assertEqual(self.cli("wait", "--request-id", "x;rm -rf /")[0], 1)

    def test_read_never_treats_missing_state_as_done(self) -> None:
        output = self.ok("read", "--session", "orca_session_id:s-1", "--limit", "500")
        self.assertIn("[assistant] done", output)
        self.assertIn("STATE=idle", output)
        self.assertEqual(self.orca.find("agent", "read")[0][4:7], ["--id=orca_session_id:s-1", "--limit", "100"])
        entries = [{"kind": "message", "role": "assistant", "text": "evil \x1b[2J"}, {"kind": "tool", "name": "Bash", "state": "running"}]
        self.orca.answers["agent read"] = (0, {"ok": True, "result": {"entries": entries}})
        output = self.ok("read", "--session", "orca_session_id:s-1")
        self.assertIn("evil \\x1b[2J", output)
        self.assertIn("[tool Bash: running]", output)
        self.assertIn("STATE=unknown", output)
        self.assertIn("NOT proof that the agent finished", output)
        self.orca.answers["agent read"] = (0, {"ok": True, "result": {"state": "working", "entries": []}})
        self.assertIn("still running", self.ok("read", "--session", "orca_session_id:s-1"))
        self.assertEqual(json.loads(self.ok("read", "--session", "orca_session_id:s-1", "--json"))["result"]["state"], "working")

    def test_reply_is_scanned_bounded_and_sent_verbatim(self) -> None:
        message = write(self.tmp / "msg.md", "Please also cover the logout path.\n")
        self.assertIn("[DRY-RUN]", self.ok("reply", "--session", "orca_session_id:s-1", "--message-file", str(message), "--dry-run"))
        self.assertEqual(self.orca.find("agent", "send"), [])
        output = self.ok("reply", "--session", "orca_session_id:s-1", "--message-file", str(message))
        self.assertIn("REQUEST_ID=req-2", output)
        argv = self.orca.find("agent", "send")[0]
        self.assertIn("--id=orca_session_id:s-1", argv)
        self.assertIn("--text=Please also cover the logout path.", argv)
        write(message, f"key {CANARY}")
        self.assertIn("SECURITY ABORT (reply)", self.cli("reply", "--session", "orca_session_id:s-1", "--message-file", str(message))[1])
        write(message, "y" * 30_001)
        self.assertIn("limit 30000", self.cli("reply", "--session", "orca_session_id:s-1", "--message-file", str(message))[1])
        self.assertEqual(len(self.orca.find("agent", "send")), 1)

    def test_status_marks_failed_orca_queries(self) -> None:
        output = self.ok("status")
        self.assertIn("Repo mode : single_github", output)
        self.assertIn("feat-x  agent idle", output)
        self.orca.answers["worktree ps"] = (1, "boom")
        self.assertIn("[QUERY FAILED] orca worktree ps exited 1", self.ok("status"))
        self.orca.answers["status"] = (1, {"ok": False})
        self.assertIn("[QUERY FAILED]", json.loads(self.ok("status", "--json"))["orca"])

    def test_terminal_read_and_orchestration_reply_via_stdin(self) -> None:
        out = self.ok("read", "--session", "term_abc")
        self.assertIn("terminal transcript ok", out)
        self.assertIn("STATE=unknown", out)
        msg = write(self.tmp / "term_msg.md", "Please rebase and rerun tests.\n")
        rep = self.ok("reply", "--session", "term_abc", "--message-file", str(msg))
        self.assertIn("[OK] Delivered to term_abc", rep)
        self.assertNotIn("REQUEST_ID=", rep)
        orch = self.orca.find("orchestration", "send")[-1]
        self.assertIn("--body-file", orch)
        self.assertEqual(orch[orch.index("--to") + 1], "term_abc")
        self.assertEqual(self.orca.inputs[-1], b"Please rebase and rerun tests.")
        # Chat session that returns a terminal error falls back via `agent show` -> `orchestration send`
        self.orca.answers["agent send"] = (1, {"ok": False, "error": {"message": "terminal agent refuses send"}})
        rep2 = self.ok("reply", "--session", "orca_session_id:s-term", "--message-file", str(msg))
        self.assertIn("[OK] Delivered to orca_session_id:s-term", rep2)
        self.assertEqual(self.orca.find("orchestration", "send")[-1][self.orca.find("orchestration", "send")[-1].index("--to") + 1], "term_resolved_1")


class FindOrcaTest(unittest.TestCase):
    def test_windows_desktop_install_is_found_when_not_on_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            exe = write(Path(tmp) / "Programs" / "orca" / "resources" / "bin" / "orca.exe", "")
            env = {"LOCALAPPDATA": tmp, "HOME": tmp, "USERPROFILE": tmp, "ORCA_EXE": ""}
            with mock.patch.dict(os.environ, env), mock.patch.object(orca.shutil, "which", return_value=None):
                with mock.patch.object(sys, "platform", "win32"):
                    self.assertEqual(_find_orca(), str(exe))
                with mock.patch.object(sys, "platform", "linux"):
                    self.assertEqual(_find_orca(), "")
