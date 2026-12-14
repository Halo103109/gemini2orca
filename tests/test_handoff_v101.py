"""Regression tests for the v1.0.1 findings in orca_handoff.py (fake Orca/gh, real Git repository)."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fixtures import SECRET, call_main, commit_local, git, git_out, init_repo

import orca_handoff
from common import RunResult

SESSION = "orca_session_id:12345678-1234-1234-1234-1234567890ab"
REMOTE_REPO = {
    "id": "r1",
    "displayName": "app",
    "gitRemoteIdentity": {"remoteUrl": "https://github.com/acme/app.git"},
}


def envelope(result: dict) -> RunResult:
    return RunResult(0, json.dumps({"ok": True, "result": result}), "")


class FakeTools:
    """Answers `orca` and `gh` invocations and records them."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.repos: list[dict] = [REMOTE_REPO]
        self.repo_list: RunResult | None = None
        self.launch: RunResult | BaseException = envelope({"launch": {"outcome": {"kind": "structured", "sessionId": SESSION}}})
        self.gh_auth = RunResult(0, "", "")

    def __call__(self, argv, **_kwargs) -> RunResult:
        self.calls.append(list(argv))
        tool, rest = argv[0], argv[1:]
        if tool == "orca":
            if rest[:2] == ["environment", "list"]:
                return envelope({"environments": [{"name": "vps"}]})
            if rest[:2] == ["repo", "list"]:
                return self.repo_list or envelope({"repos": self.repos})
            if rest[:2] == ["worktree", "create"]:
                if isinstance(self.launch, BaseException):
                    raise self.launch
                return self.launch
            return envelope({})
        if tool == "gh":
            if rest[0] == "auth":
                return self.gh_auth
            if rest[:2] == ["issue", "create"]:
                return RunResult(0, "https://github.com/acme/app/issues/7\n", "")
            return RunResult(0, "{}", "")
        raise AssertionError(f"unexpected command {argv}")

    def find(self, tool: str, *prefix: str) -> list[list[str]]:
        return [c for c in self.calls if c[0] == tool and c[1 : 1 + len(prefix)] == list(prefix)]


class HandoffCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name).resolve() / "app"
        init_repo(self.repo)
        git(self.repo, "commit", "--allow-empty", "-m", "root")
        self.head = commit_local(self.repo, {"a.txt": "a\n"})
        git(self.repo, "remote", "add", "github", "https://github.com/acme/app.git")
        self.tools = FakeTools()
        for patcher in (
            mock.patch.object(orca_handoff, "resolve_orca_exe", return_value="orca"),
            mock.patch.object(orca_handoff, "resolve_gh_exe", return_value="gh"),
            mock.patch.object(orca_handoff, "run_cmd", side_effect=self.tools),
            mock.patch.object(orca_handoff, "gitleaks_status", return_value={"exe": "", "version": ""}),
            # The base-branch check runs `git ls-remote` against GitHub; tests never touch the network.
            mock.patch.object(orca_handoff, "ls_remote_branch", return_value="a" * 40),
            mock.patch.object(orca_handoff, "is_python_isolated", return_value=True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_cli(self, command: str, *args: str) -> tuple[int, str, str]:
        return call_main(orca_handoff, [command, "--repo-path", str(self.repo), *args])

    def dispatch(self, *args: str) -> tuple[int, str, str]:
        return self.run_cli("dispatch", "--title", "Fix bug", "--body", "Steps", *args)


    def write_preview(self, **fields) -> dict:
        record = {"branch": "feat/x", "feature_sha": self.head, "base_sha": "b" * 40, "state": "active", **fields}
        (self.repo / ".git" / "gemini2orca-preview.json").write_text(json.dumps(record), encoding="utf-8")
        return record


class TestLaunchResult(HandoffCase):
    """P1-4: Orca 1.4.300 reports chats as `structured`."""

    def test_structured_chat_prints_session_and_branch_without_warning(self) -> None:
        self.tools.launch = envelope({
            "worktree": {"branch": "refs/heads/team/fix-7"},
            "launch": {"outcome": {"kind": "structured", "handle": "x", "sessionId": SESSION}},
        })
        rc, out, err = self.dispatch("--no-issue")
        self.assertEqual(rc, 0, err)
        self.assertIn(f"SESSION_ID={SESSION}", out)
        self.assertIn("BRANCH=team/fix-7", out)
        self.assertNotIn("[WARN]", err)

    def test_terminal_outcomes_warn(self) -> None:
        for result in (
            {"launch": {"outcome": {"kind": "terminal", "handle": "term-1"}, "receipt": {"detail": "agent_has_no_chat"}}},
            {"agentTerminalHandle": "term-1"},
        ):
            with self.subTest(result=result):
                self.tools.launch = envelope(result)
                rc, _, err = self.dispatch("--no-issue")
                self.assertEqual(rc, 0)
                self.assertIn("launched a terminal agent (handle=term-1", err)
                self.assertIn("orca orchestration send --on vps --to term-1", err)

    def test_requested_terminal_does_not_warn(self) -> None:
        self.tools.launch = envelope({"launch": {"outcome": {"kind": "terminal", "handle": "t"}}})
        _, _, err = self.dispatch("--no-issue", "--surface", "terminal")
        self.assertNotIn("[WARN]", err)


class TestDispatchGates(HandoffCase):
    """P1-9: nothing is created until the remote target is proven, and a failed launch is recoverable."""

    def assert_no_side_effects(self) -> None:
        self.assertEqual(self.tools.find("gh", "issue"), [])
        self.assertEqual(self.tools.find("gh", "label"), [])
        self.assertEqual(self.tools.find("orca", "worktree", "create"), [])

    def test_unreachable_or_wrong_remote_stops_before_issue_creation(self) -> None:
        error = {"ok": False, "error": {"message": "runtime offline"}}
        for repo_list in (RunResult(1, json.dumps(error), ""), RunResult(0, json.dumps(error), ""), RunResult(1, "", "x")):
            self.tools.repo_list = repo_list
            rc, _, err = self.dispatch("--orca-repo", "id:r1")
            self.assertEqual(rc, 1)
            self.assertIn("did not answer", err)
        self.tools.repo_list = None
        rc, _, err = self.dispatch("--orca-repo", "id:unknown")
        self.assertEqual(rc, 1)
        self.assertIn("matches 0 repos", err)
        self.assert_no_side_effects()

    def test_other_projects_are_never_a_fallback(self) -> None:
        other = {"id": "x", "gitRemoteIdentity": {"remoteUrl": "https://github.com/acme/other.git"}}
        for repos in ([{**other, "displayName": "app"}], [{**other, "displayName": "other"}]):
            with self.subTest(repos=repos):
                self.tools.repos = repos
                rc, _, err = self.dispatch()
                self.assertEqual(rc, 1)
                self.assertIn("Could not uniquely match", err)
        self.assert_no_side_effects()
        self.tools.repos = [{"id": "x", "displayName": "whatever"}]  # sole repo without any identity
        self.assertEqual(self.dispatch("--no-issue")[0], 0)

    def test_invalid_combinations(self) -> None:
        for expected, args in (
            ("--effort requires --model", ["--effort", "high"]),
            ("must not create a second Issue", ["--retry-launch", "op-1"]),
            ("--issue-only", ["--retry-launch", "op-1", "--issue-only", "--issue", "7"]),
            ("Invalid --model", ["--model=--web"]),
            ("Invalid label", ["--label=--web"]),
            ("Invalid orca_env", ["--orca-env=-x"]),
        ):
            with self.subTest(args=args):
                rc, _, err = self.dispatch(*args)
                self.assertEqual(rc, 1)
                self.assertIn(expected, err)
        self.assert_no_side_effects()

    def test_failed_launch_prints_a_replay_that_reuses_issue_and_name(self) -> None:
        failure = {"ok": False, "error": {"message": "lost", "data": {"operationId": "op-42"}}}
        self.tools.launch = RunResult(1, json.dumps(failure), "")
        rc, _, err = self.dispatch("--model", "m1", "--effort", "high")
        self.assertEqual(rc, 1)
        name = self.tools.find("orca", "worktree", "create")[0]
        name = name[name.index("--name") + 1]
        for part in ("Issue #7 already exists", "--issue 7", f"--name {name}", "--retry-launch=op-42", "--model=m1", "--effort=high"):
            self.assertIn(part, err)

        first = self.tools.find("orca", "worktree", "create")[0]
        self.tools.launch = envelope({"launch": {"outcome": {"kind": "structured", "sessionId": SESSION}}})
        rc, _, err = self.dispatch(
            "--issue", "7", "--name", name, "--retry-launch", "op-42", "--model", "m1", "--effort", "high"
        )
        self.assertEqual(rc, 0, err)
        second = self.tools.find("orca", "worktree", "create")[1]
        self.assertEqual(second, [*first, "--retry-launch", "op-42"])
        self.assertEqual(len(self.tools.find("gh", "issue", "create")), 1)

    def test_interrupted_launch_still_prints_recovery(self) -> None:
        self.tools.launch = KeyboardInterrupt()
        rc, _, err = self.dispatch()
        self.assertEqual(rc, 130)
        self.assertIn("Issue #7 already exists", err)
        self.assertIn("may already be running", err)

    def test_dry_run_has_no_side_effects(self) -> None:
        self.assertEqual(self.dispatch("--dry-run")[0], 0)
        self.assert_no_side_effects()

    def test_secret_in_body_is_never_sent_or_echoed(self) -> None:
        rc, out, err = self.run_cli("dispatch", "--title", "t", "--body", f"apiKey: {SECRET}")
        self.assertEqual(rc, 1)
        self.assertNotIn(SECRET, out + err)
        self.assert_no_side_effects()


class TestApprove(HandoffCase):
    """P1-8: approval names exactly one full commit, and skipped files are acknowledged."""

    def approve(self, *args: str) -> tuple[int, str, str]:
        return self.run_cli("approve", "--session", SESSION, "--message", "passed", *args)

    def sent_text(self) -> str:
        return next(a for a in self.tools.find("orca", "agent", "send")[-1] if a.startswith("--text="))

    def test_sha_is_expanded_or_refused(self) -> None:
        self.assertEqual(self.approve("--verified-sha", self.head[:10])[0], 0)
        self.assertIn(self.head, self.sent_text())
        for bad in ("deadbeef00", "HEAD"):
            self.assertEqual(self.approve("--verified-sha", bad)[0], 1)
        self.assertEqual(len(self.tools.find("orca", "agent", "send")), 1)

    def test_conflicting_sources_are_refused(self) -> None:
        self.write_preview()
        other = git_out(self.repo, "rev-parse", "HEAD~1")
        rc, _, err = self.approve("--from-preview", "--verified-sha", other)
        self.assertEqual(rc, 1)
        self.assertIn("conflicts with --verified-sha", err)
        rc, _, err = self.approve("--from-preview", "--base-sha", "c" * 40)
        self.assertIn("conflicts with --base-sha", err)
        self.assertEqual(self.approve("--from-preview", "--verified-sha", self.head)[0], 0)

    def test_skipped_paths_need_acknowledgement(self) -> None:
        self.write_preview(skipped_paths=["certs/server.pem"])
        for source in (["--from-preview"], ["--verified-sha", self.head]):
            rc, _, err = self.approve(*source)
            self.assertEqual(rc, 1)
            self.assertIn("[SKIP] certs/server.pem", err)
            self.assertIn("--ack-skipped", err)
        self.assertEqual(self.tools.find("orca", "agent", "send"), [])
        self.assertEqual(self.approve("--from-preview", "--ack-skipped")[0], 0)
        self.assertIn("certs/server.pem", self.sent_text())

    def test_unusable_previews_are_refused(self) -> None:
        for fields, expected in (({"state": "applying"}, "interrupted"), ({"feature_sha": "abc1234"}, "no full feature_sha")):
            self.write_preview(**fields)
            rc, _, err = self.approve("--from-preview")
            self.assertEqual(rc, 1)
            self.assertIn(expected, err)
        (self.repo / ".git" / "gemini2orca-preview.json").write_text("{broken", encoding="utf-8")
        self.assertIn("FAIL-CLOSED", self.approve("--from-preview")[2])

    def test_message_file_with_bom(self) -> None:
        msg = self.repo.parent / "evidence.md"
        msg.write_bytes(b"\xef\xbb\xbf" + "通过".encode("utf-8"))
        rc, _, err = self.run_cli("approve", "--session", SESSION, "--verified-sha", self.head, "--message-file", str(msg))
        self.assertEqual(rc, 0, err)
        self.assertNotIn("﻿", self.sent_text())
        msg.write_bytes(b"\xff\xfe\xff")
        rc, _, err = self.run_cli("approve", "--session", SESSION, "--verified-sha", self.head, "--message-file", str(msg))
        self.assertEqual(rc, 1)
        self.assertIn("[ERROR]", err)


class TestDoctor(HandoffCase):
    def doctor(self, *args: str) -> tuple[int, dict]:
        rc, out, _ = self.run_cli("doctor", "--json", *args)
        return rc, json.loads(out)

    def configure(self, **values) -> None:
        (self.repo / ".git" / "gemini2orca.local.json").write_text(json.dumps(values), encoding="utf-8")

    def test_strict_json_exit_code(self) -> None:
        rc, data = self.doctor("--strict")
        self.assertEqual((rc, data["ready"]), (0, True))
        self.tools.repos = []
        self.assertEqual(self.doctor("--strict")[0], 1)
        self.assertEqual(self.doctor()[0], 0)

    def test_gitleaks_status(self) -> None:
        self.configure(enable_gitleaks=True)
        rc, data = self.doctor("--strict")
        self.assertEqual((rc, data["gitleaks_enabled"], data["gitleaks_exe"]), (1, True, ""))
        self.assertIn("enabled but not installed", self.run_cli("doctor")[1])

    def test_corrupt_preview_is_reported(self) -> None:
        (self.repo / ".git" / "gemini2orca-preview.json").write_text("{broken", encoding="utf-8")
        rc, data = self.doctor("--strict")
        self.assertEqual(rc, 1)
        self.assertIn("FAIL-CLOSED", data["preview_error"])

    def test_verify_commands_are_masked(self) -> None:
        self.configure(verify={"api_smoke_cmd": f"curl -H 'X: 1' --env API_KEY={SECRET}"})
        for args in ((), ("--json",)):
            self.assertNotIn(SECRET, self.run_cli("doctor", *args)[1])

    def test_gh_checks_only_the_active_github_com_account(self) -> None:
        self.doctor()
        self.assertEqual(self.tools.find("gh", "auth")[0][1:], ["auth", "status", "--active", "--hostname", "github.com"])

        def old_gh(argv, **kwargs):
            if argv[:2] == ["gh", "auth"] and "--active" in argv:
                return RunResult(1, "", "unknown flag: --active")
            return self.tools(argv, **kwargs)

        with mock.patch.object(orca_handoff, "run_cmd", side_effect=old_gh):
            self.assertIs(self.doctor()[1]["gh_logged_in"], True)

    def test_status_does_not_present_failures_as_empty(self) -> None:
        def failing(argv, **kwargs):
            if argv[1:3] in (["worktree", "ps"], ["issue", "list"]):
                return RunResult(1, "", "network down")
            return self.tools(argv, **kwargs)

        with mock.patch.object(orca_handoff, "run_cmd", side_effect=failing):
            self.assertEqual(self.run_cli("status")[1].count("[QUERY FAILED]"), 2)

    def test_stdin_is_decoded_as_utf8(self) -> None:
        stdin = io.TextIOWrapper(io.BytesIO("中文正文".encode("utf-8")), encoding="ascii", errors="replace")
        with mock.patch.object(orca_handoff.sys, "stdin", stdin):
            rc, _, err = self.run_cli("dispatch", "--title", "t", "--stdin", "--no-issue")
        self.assertEqual(rc, 0, err)
        prompt = next(a for a in self.tools.find("orca", "worktree", "create")[0] if a.startswith("--prompt="))
        self.assertIn("中文正文", prompt)


if __name__ == "__main__":
    unittest.main()
