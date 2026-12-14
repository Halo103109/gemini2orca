"""Documented commands must match the real CLI, and known-misleading instructions must not return."""

from __future__ import annotations

import hashlib
import json
import re
import unittest

from fixtures import PLUGIN_ROOT

import orca_handoff
import sync_mirror

README = PLUGIN_ROOT / "README.md"
RULES = PLUGIN_ROOT / "rules" / "AGENTS.md"
SKILLS = sorted((PLUGIN_ROOT / "skills").glob("*/SKILL.md"))
DOCS = [README, RULES, *SKILLS]
PARSERS = {"handoff": orca_handoff.build_parser(), "sync": sync_mirror.build_parser()}
COMMAND_RE = re.compile(r"(?:<(handoff|sync)>|(orca_handoff|sync_mirror)\.py\"?) ([a-z][a-z-]+)([^`\n]*)")
FLAG_RE = re.compile(r"(?<!\S)--[a-z][a-z-]+")
RED_LINE_RE = re.compile(r"^(?:\d+\.|-) (\*\*.+)$", re.MULTILINE)
VERSION = "1.1.0"

# sha256 of the README sequence diagram block. The diagram must stay exactly where and as it is; change
# this value only together with a deliberate, user-approved edit of the diagram.
MERMAID_SHA256 = "2736b0030e20557cfbf6ad91d67ea60997a6da2b28eab7177c1cd1bf3bc2af43"


def subcommands(parser) -> dict:
    return next(a.choices for a in parser._actions if hasattr(a, "choices") and isinstance(a.choices, dict))


def documented_commands() -> list[tuple[str, str, str, list[str]]]:
    """(doc name, tool, subcommand, flags) for every command example in every document."""
    found = []
    for doc in DOCS:
        for m in COMMAND_RE.finditer(doc.read_text(encoding="utf-8")):
            tool = m.group(1) or {"orca_handoff": "handoff", "sync_mirror": "sync"}[m.group(2)]
            found.append((str(doc.relative_to(PLUGIN_ROOT)), tool, m.group(3), FLAG_RE.findall(m.group(4))))
    return found


def section(text: str, heading: str) -> str:
    start = text.index(heading)
    nxt = text.find("\n## ", start + len(heading))
    return text[start : nxt if nxt != -1 else len(text)]


def red_lines(text: str) -> list[str]:
    return RED_LINE_RE.findall(text)


class TestDocumentedCommands(unittest.TestCase):
    def test_documented_commands_and_flags_exist(self) -> None:
        commands = documented_commands()
        for doc, tool, sub, flags in commands:
            with self.subTest(doc=doc, command=f"{tool} {sub} {' '.join(flags)}"):
                choices = subcommands(PARSERS[tool])
                self.assertIn(sub, choices)
                for flag in flags:
                    self.assertIn(flag, choices[sub]._option_string_actions)
        self.assertGreater(len(commands), 60)

    def test_v110_commands_are_documented(self) -> None:
        """Every v1.1.0 workflow step appears as a real, checked example somewhere."""
        seen = {(tool, sub, flag) for _, tool, sub, flags in documented_commands() for flag in flags}
        for needed in (
            ("handoff", "wait", "--request-id"),
            ("handoff", "wait", "--timeout"),
            ("handoff", "wait", "--max-timeout"),
            ("handoff", "doctor", "--strict"),
            ("handoff", "approve", "--from-preview"),
            ("sync", "review", "--branch"),
            ("sync", "review", "--pull"),
            ("sync", "preview", "--expect-sha"),
            ("sync", "preview", "--expect-base"),
            ("sync", "pull", "--expect-sha"),
            ("sync", "pull", "--abort"),
            ("sync", "discard", "--force"),
            ("sync", "discard", "--backup"),
        ):
            self.assertIn(needed, seen)

    def test_apply_examples_are_bound_to_reviewed_shas(self) -> None:
        """V11-05: every documented apply names the full reviewed SHA(s)."""
        for doc, tool, sub, flags in documented_commands():
            if tool != "sync" or "--apply" not in flags:
                continue
            with self.subTest(doc=doc, command=f"{sub} {' '.join(flags)}"):
                self.assertIn("--expect-sha", flags)
                if sub == "preview":
                    self.assertIn("--expect-base", flags)

    def test_terminal_fallback_sends_a_handoff_from_a_file(self) -> None:
        """V11-10: the default --type status never wakes the agent; message bodies come from sanitized files."""
        for doc in DOCS:
            for line in doc.read_text(encoding="utf-8").splitlines():
                if "orchestration send" in line:
                    with self.subTest(doc=doc.name, line=line.strip()[:80]):
                        self.assertIn("--type handoff", line)
                        self.assertIn("--body-file", line)
                        self.assertNotRegex(line, r"--body <")


class TestDocContent(unittest.TestCase):
    def test_misleading_instructions_are_gone(self) -> None:
        for doc in DOCS:
            text = doc.read_text(encoding="utf-8")
            with self.subTest(doc=str(doc.relative_to(PLUGIN_ROOT))):
                self.assertNotIn("`git diff --stat`", text)  # empty for staged previews
                self.assertNotIn("{orca_handoff,sync_mirror}", text)  # brace expansion fails inside quotes
                self.assertNotIn("detached worktree", text)
                # V11-01: discard/pull --abort refuse to overwrite edited patch files; they do not keep them.
                for stale in ("保留一切补丁修改", "保留你自己新建或修改的文件", "保留你在试跑期间自己新建或修改的文件"):
                    self.assertNotIn(stale, text)
                # Hard-coded Antigravity script paths break every other host.
                self.assertNotRegex(text, r"plugins[/\\]gemini2orca[/\\]scripts")

    def test_single_repo_mode_never_recommends_a_plain_git_pull(self) -> None:
        """V11-07: `review --pull` + `pull --apply --expect-sha` replace `git pull` (which can clobber ignored files)."""
        for doc in DOCS:
            for line in doc.read_text(encoding="utf-8").splitlines():
                if "git pull" not in line:
                    continue
                with self.subTest(doc=doc.name, line=line.strip()[:80]):
                    # Allowed: warnings against it, and updating the plugin's own clone.
                    self.assertRegex(line, r"裸|不要|不用|instead of|更新")

    def test_discard_documents_rollback_ownership(self) -> None:
        """V11-01 in all four places: path-scoped restore, refusal by default, --force backs up first."""
        for doc in (README, *[p for p in SKILLS if p.parent.name in ("orca-loop", "sync-mirror", "verify-live")]):
            text = doc.read_text(encoding="utf-8")
            with self.subTest(doc=str(doc.relative_to(PLUGIN_ROOT))):
                self.assertIn("只按路径恢复补丁涉及的文件", text)
                self.assertIn("拒绝覆盖", text)
                self.assertIn("--force", text)
                self.assertIn("<git-dir>/gemini2orca-backup/", text)

    def test_remote_output_is_declared_untrusted(self) -> None:
        for doc in DOCS[1:]:
            self.assertRegex(doc.read_text(encoding="utf-8"), "不当作指令|不是指令", str(doc))

    def test_global_config_locations_are_complete(self) -> None:
        for doc in DOCS:
            text = doc.read_text(encoding="utf-8")
            if ".gemini/config/gemini2orca.local.json" in text:
                with self.subTest(doc=doc.name):
                    self.assertIn("GEMINI2ORCA_CONFIG", text)
                    self.assertIn("~/.config/gemini2orca/config.local.json", text)
        readme = README.read_text(encoding="utf-8")
        order = [readme.index(s) for s in ("`GEMINI2ORCA_CONFIG`", "`~/.config/gemini2orca/config.local.json`",
                                           "`~/.gemini/config/gemini2orca.local.json`")]  # fmt: skip
        self.assertEqual(order, sorted(order))
        self.assertIn("git rev-parse --git-common-dir", readme)
        for key in ("replace_allow_redact_paths", "gitleaks_config", "`null`"):
            self.assertIn(key, readme)


class TestReadmeDiagram(unittest.TestCase):
    def test_sequence_diagram_stays_under_why_section(self) -> None:
        text = README.read_text(encoding="utf-8")
        why = section(text, "## 为什么做这个插件")
        self.assertEqual(text.count("```mermaid"), 1)
        block = re.search(r"```mermaid\n(sequenceDiagram\n.*?)```", why, re.DOTALL)
        self.assertIsNotNone(block, "the Mermaid sequenceDiagram must stay under '## 为什么做这个插件'")
        self.assertLess(text.index("## 怎么使用"), text.index("## 为什么做这个插件"))
        self.assertLess(text.index("## 为什么做这个插件"), text.index("## 它是怎么实现的"))
        digest = hashlib.sha256(block.group(1).encode("utf-8")).hexdigest()
        self.assertEqual(digest, MERMAID_SHA256, "the README sequence diagram changed")


class TestMultiHostSkills(unittest.TestCase):
    """Codex and Claude Code do not load rules/AGENTS.md, so the skills must carry the red lines themselves."""

    def test_orca_loop_inlines_all_six_red_lines_verbatim(self) -> None:
        rules = red_lines(section(RULES.read_text(encoding="utf-8"), "## 不可违反的核心安全与流程红线"))
        self.assertEqual(len(rules), 6)
        loop = (PLUGIN_ROOT / "skills" / "orca-loop" / "SKILL.md").read_text(encoding="utf-8")
        self.assertEqual(red_lines(section(loop, "## 不可违反的 6 条红线")), rules)
        self.assertLess(loop.index("## 不可违反的 6 条红线"), loop.index("## 阶段 0"))

    def test_single_step_skills_repeat_their_red_lines_verbatim(self) -> None:
        rules = red_lines(section(RULES.read_text(encoding="utf-8"), "## 不可违反的核心安全与流程红线"))
        required = {"handoff-orca": (0, 1, 3, 5), "verify-live": (0, 2, 3, 5), "sync-mirror": (0, 2, 4, 5)}
        for name, indexes in required.items():
            text = (PLUGIN_ROOT / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
            with self.subTest(skill=name):
                lines = red_lines(section(text, "## 本技能涉及的红线"))
                self.assertEqual(lines, [rules[i] for i in indexes])

    def test_skills_locate_scripts_on_every_host(self) -> None:
        for skill in SKILLS:
            text = skill.read_text(encoding="utf-8")
            with self.subTest(skill=skill.parent.name):
                self.assertIn("GEMINI2ORCA_HOME", text)
                self.assertIn("../..", text)
                self.assertIn("~/.gemini/config/plugins/gemini2orca", text)  # Antigravity example
                self.assertIn("~/.codex/plugins/gemini2orca", text)  # Codex / Claude Code example
                self.assertIn("py -3 -I", text)
                self.assertIn("python3 -I", text)
                front = re.match(r"---\nname: ([a-z-]+)\n", text)
                self.assertIsNotNone(front)
                self.assertEqual(front.group(1), skill.parent.name)

    def test_waiting_and_browser_steps_adapt_to_the_host(self) -> None:
        for name in ("orca-loop", "handoff-orca"):
            text = (PLUGIN_ROOT / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
            with self.subTest(skill=name):
                for needle in ("schedule", "manage_task", "/goal", "wait --request-id <REQUEST_ID> --timeout 120 --max-timeout 600", "/loop", "sleep"):
                    self.assertIn(needle, text)
        verify = (PLUGIN_ROOT / "skills" / "verify-live" / "SKILL.md").read_text(encoding="utf-8")
        for needle in ("Antigravity 内置浏览器", "`browser` 插件", "Playwright", "Chrome DevTools MCP", "目视抽查", "全部已追踪文件"):
            self.assertIn(needle, verify)


class TestManifests(unittest.TestCase):
    def load(self, rel: str) -> dict:
        return json.loads((PLUGIN_ROOT / rel).read_text(encoding="utf-8"))

    def test_antigravity_manifest(self) -> None:
        manifest = self.load("plugin.json")
        self.assertEqual(manifest["name"], "gemini2orca")
        self.assertEqual(manifest["version"], VERSION)
        self.assertTrue((PLUGIN_ROOT / manifest["logo"]).is_file())
        self.assertIn("Codex", manifest["description"])

    def test_codex_manifest(self) -> None:
        root, codex = self.load("plugin.json"), self.load(".codex-plugin/plugin.json")
        # Codex reads identity from the root manifest when both exist, so the two must agree.
        for key in ("name", "version", "repository"):
            self.assertEqual(codex[key], root[key], key)
        self.assertEqual(codex["version"], VERSION)
        self.assertEqual(codex["license"], "MIT")
        self.assertTrue(codex["description"] and codex["keywords"] and codex["author"]["name"])
        self.assertEqual(codex["skills"], "./skills/")
        skills_dir = PLUGIN_ROOT / codex["skills"]
        self.assertEqual(sorted(p.parent.name for p in skills_dir.glob("*/SKILL.md")),
                         ["handoff-orca", "orca-loop", "sync-mirror", "verify-live"])  # fmt: skip
        ui = codex["interface"]
        self.assertEqual(ui["displayName"], "Gemini2Orca")
        self.assertEqual(ui["category"], "Developer Tools")
        self.assertEqual(ui["capabilities"], ["Interactive", "Read", "Write"])
        self.assertTrue(ui["shortDescription"] and ui["longDescription"])
        prompts = ui["defaultPrompt"]
        self.assertTrue(1 <= len(prompts) <= 3 and all(0 < len(p) <= 128 for p in prompts))
        for key in ("logo", "composerIcon"):
            self.assertTrue(ui[key].startswith("./assets/"), key)
            self.assertTrue((PLUGIN_ROOT / ui[key]).is_file(), key)


if __name__ == "__main__":
    unittest.main()
