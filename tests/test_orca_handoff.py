"""Unit & workflow tests for orca_handoff.py (mocked Orca/gh, real Git repo)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fixtures  # noqa: F401  (hermetic HOME/Git environment and scripts/ on sys.path)
from fixtures import call_main

import orca_handoff  # noqa: E402
from common import RunResult  # noqa: E402


def _init_git_repo(path: Path, remotes: dict[str, str]) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(path), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "t@e.com"], check=True, capture_output=True)
    (path / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "init"], check=True, capture_output=True)
    for name, url in remotes.items():
        subprocess.run(["git", "-C", str(path), "remote", "add", name, url], check=True, capture_output=True)


class TestOrcaDiscovery(unittest.TestCase):
    def test_exact_repo_matching_no_substring_collision(self) -> None:
        repos_payload = {
            "ok": True,
            "result": {
                "repos": [
                    {
                        "id": "repo-2",
                        "displayName": "app-v2",
                        "repoIcon": {"label": "acme/app-v2"},
                        "gitRemoteIdentity": {"remoteUrl": "https://github.com/acme/app-v2.git"},
                    },
                    {
                        "id": "repo-1",
                        "displayName": "app",
                        "repoIcon": {"label": "acme/app"},
                        "gitRemoteIdentity": {"remoteUrl": "https://github.com/acme/app.git"},
                    },
                ]
            },
        }
        with mock.patch.object(orca_handoff, "_invoke_orca_json", return_value=repos_payload):
            info = orca_handoff.discover_orca_repo("orca", "prod", "acme/app", Path("/tmp/other"))
            self.assertEqual(info["selector"], "id:repo-1")
            self.assertEqual(info["display_name"], "app")

            # Must NOT substring-match acme/app-v2 when looking for acme/app if acme/app is absent
            repos_only_v2 = {"ok": True, "result": {"repos": [repos_payload["result"]["repos"][0], {"id": "repo-3", "displayName": "other"}]}}
            with mock.patch.object(orca_handoff, "_invoke_orca_json", return_value=repos_only_v2):
                miss = orca_handoff.discover_orca_repo("orca", "prod", "acme/app", Path("/tmp/other_dir"))
                self.assertEqual(miss["selector"], "")
                self.assertEqual(miss["source"], "ambiguous")

    def test_discover_orca_env_handles_mixed_timestamps_and_nulls(self) -> None:
        payload = {
            "ok": True,
            "result": {
                "environments": [
                    {"name": "old", "lastUsedAt": "2025-01-01T00:00:00Z"},
                    {"name": "newest", "lastUsedAt": "2026-12-01T12:00:00Z"},
                    {"name": "never", "lastUsedAt": None},
                ]
            },
        }
        with mock.patch.object(orca_handoff, "_invoke_orca_json", return_value=payload):
            env = orca_handoff.discover_orca_env("orca")
            self.assertEqual(env["name"], "newest")


class TestOrcaHandoffCommands(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name) / "myproj"
        # The base-branch check runs `git ls-remote` against GitHub; tests never touch the network.
        patcher = mock.patch.object(orca_handoff, "ls_remote_branch", return_value="a" * 40)
        patcher.start()
        self.addCleanup(patcher.stop)
        _init_git_repo(
            self.repo,
            {
                "origin": "https://user:secret_pass@internal.corp/team/myproj.git",
                "github": "https://github.com/acme/myproj.git",
            },
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_dispatch_preflights_orca_before_creating_github_issue(self) -> None:
        gh_issue_called = False

        def fake_run_cmd(argv, **_kwargs):
            nonlocal gh_issue_called
            if argv[0] == "gh" and len(argv) > 1 and argv[1] == "issue":
                gh_issue_called = True
            if argv[0] == "gh" and len(argv) > 1 and argv[1] == "auth":
                return RunResult(0, "logged in", "")
            if argv[0] == "orca" and argv[1:3] == ["status", "--json"]:
                return RunResult(1, "", "offline")
            return RunResult(0, "{}", "")

        with (
            mock.patch.object(orca_handoff, "resolve_orca_exe", return_value="orca"),
            mock.patch.object(orca_handoff, "resolve_gh_exe", return_value="gh"),
            mock.patch.object(orca_handoff, "run_cmd", side_effect=fake_run_cmd),
        ):
            rc, _out, _err = call_main(orca_handoff, [
                "dispatch",
                "--repo-path",
                str(self.repo),
                "--orca-env",
                "vps",
                "--orca-repo",
                "id:123",
                "--title",
                "Fix bug",
                "--body",
                "Clean description",
            ])
            self.assertEqual(rc, 1)
            self.assertFalse(gh_issue_called, "gh issue create must NOT run when Orca preflight fails!")

    def test_reply_uses_equals_syntax_for_leading_dash_messages(self) -> None:
        captured: list[list[str]] = []

        def fake_run_cmd(argv, **_kwargs):
            captured.append(argv)
            if argv[0] == "orca" and argv[1:3] == ["status", "--json"]:
                return RunResult(0, '{"ok": true}', "")
            return RunResult(0, '{"ok": true}', "")

        with (
            mock.patch.object(orca_handoff, "resolve_orca_exe", return_value="orca"),
            mock.patch.object(orca_handoff, "resolve_gh_exe", return_value="gh"),
            mock.patch.object(orca_handoff, "run_cmd", side_effect=fake_run_cmd),
        ):
            rc, _out, _err = call_main(orca_handoff, [
                "reply",
                "--repo-path",
                str(self.repo),
                "--orca-env",
                "vps",
                "--session",
                "orca_session_id:12345678-1234-1234-1234-1234567890ab",
                "--message",
                "--- Retest report\nFailed on step 2",
            ])
            self.assertEqual(rc, 0)
            send_cmd = [c for c in captured if c[1:3] == ["agent", "send"]][0]
            self.assertIn("--id=orca_session_id:12345678-1234-1234-1234-1234567890ab", send_cmd)
            self.assertIn("--text=--- Retest report\nFailed on step 2", send_cmd)

    def test_approve_requires_sha_and_evidence_and_supports_from_preview(self) -> None:
        captured: list[list[str]] = []

        def fake_run_cmd(argv, **_kwargs):
            captured.append(argv)
            if argv[0] == "orca" and argv[1:3] == ["status", "--json"]:
                return RunResult(0, '{"ok": true}', "")
            return RunResult(0, '{"ok": true}', "")

        with (
            mock.patch.object(orca_handoff, "resolve_orca_exe", return_value="orca"),
            mock.patch.object(orca_handoff, "resolve_gh_exe", return_value="gh"),
            mock.patch.object(orca_handoff, "run_cmd", side_effect=fake_run_cmd),
        ):
            # Missing verified_sha -> MUST fail
            rc_no_sha, _out, _err = call_main(orca_handoff, [
                "approve",
                "--repo-path",
                str(self.repo),
                "--orca-env",
                "vps",
                "--session",
                "orca_session_id:12345678-1234-1234-1234-1234567890ab",
                "--message",
                "All tests passed",
            ])
            self.assertEqual(rc_no_sha, 1)

            # Missing evidence -> MUST fail
            rc_no_msg, _out, _err = call_main(orca_handoff, [
                "approve",
                "--repo-path",
                str(self.repo),
                "--orca-env",
                "vps",
                "--session",
                "orca_session_id:12345678-1234-1234-1234-1234567890ab",
                "--verified-sha",
                "abcdef1234567",
            ])
            self.assertEqual(rc_no_msg, 1)

            # Active preview + evidence -> MUST embed exact SHA & base SHA
            (self.repo / ".git" / "gemini2orca-preview.json").write_text(
                json.dumps({
                    "branch": "feat/x",
                    "feature_sha": "1111111222222233333334444444555555566666",
                    "base_sha": "aaaaaaa0000000bbbbbbb1111111ccccccc22222",
                    "state": "active",
                }),
                encoding="utf-8",
            )
            rc_ok, _out, err_ok = call_main(orca_handoff, [
                "approve",
                "--repo-path",
                str(self.repo),
                "--orca-env",
                "vps",
                "--session",
                "orca_session_id:12345678-1234-1234-1234-1234567890ab",
                "--from-preview",
                "--issue",
                "42",
                "--message",
                "Unit tests + live API smoke passed",
            ])
            self.assertEqual(rc_ok, 0, err_ok)
            send_cmd = [c for c in captured if c[1:3] == ["agent", "send"]][0]
            text_arg = [a for a in send_cmd if a.startswith("--text=")][0]
            self.assertIn("1111111222222233333334444444555555566666", text_arg)
            self.assertIn("aaaaaaa0000000bbbbbbb1111111ccccccc22222", text_arg)
            self.assertIn("Issue #42", text_arg)

    def test_doctor_masks_credentials_and_avoids_picking_upstream(self) -> None:
        upstream_repo = Path(self._tmp.name) / "forked"
        _init_git_repo(
            upstream_repo,
            {
                "origin": "https://user:secret_pw@gitlab.internal/team/repo.git",
                "upstream": "https://github.com/vendor/upstream.git",
            },
        )
        with (
            mock.patch.object(orca_handoff, "resolve_orca_exe", return_value=None),
            mock.patch.object(orca_handoff, "resolve_gh_exe", return_value=None),
        ):
            rc, out, err = call_main(orca_handoff, ["doctor", "--repo-path", str(upstream_repo), "--json"])
            self.assertEqual(rc, 0, err)
            data = json.loads(out)
            self.assertEqual(data["repo_mode"], "ambiguous")
            self.assertEqual(data["mirror_remote"], "")
            self.assertNotIn("secret_pw", out + err)


if __name__ == "__main__":
    unittest.main()
