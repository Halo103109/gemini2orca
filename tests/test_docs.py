"""Documented commands match the real orca_loop CLI, the four manifests agree, and no stale legacy instruction returns."""

import json
import re
import unittest

from support import SCRIPTS

import orca_loop

SKILL_DIR = SCRIPTS.parent
ROOT = SKILL_DIR.parent.parent
README, RULES, SKILL = ROOT / "README.md", ROOT / "rules" / "AGENTS.md", SKILL_DIR / "SKILL.md"
CURRENT = [README, RULES, SKILL, *sorted((SKILL_DIR / "references").glob("*.md"))]
DOCS = [*CURRENT, ROOT / "docs" / "migration.md"]  # the migration guide may name legacy commands in its table
COMMAND_RE = re.compile(r"(?:<orca-loop>|orca_loop\.py\"?) ([a-z][a-z-]*)([^`\n|]*)")
FLAG_RE = re.compile(r"(?<!\S)\[?(--[a-z][a-z-]*)")
STALE = ("sync_mirror.py", "orca_handoff.py", "GEMINI2ORCA_HOME", "handoff-orca", "verify-live", "sync-mirror",
         "g2o.py", "gemini2orca")
MANIFESTS = ("plugin.json", ".codex-plugin/plugin.json", ".claude-plugin/plugin.json", ".claude-plugin/marketplace.json")
SECTIONS = ("## 怎么使用", "## 为什么做这个插件", "## 安装与配置", "## 常用命令速查", "## 注意事项")


def documented_commands() -> list[tuple[str, tuple[str, ...], list[str]]]:
    """(doc, subcommand path, flags) per example; `<orca-loop> a / b --x` and `<orca-loop> mirror a / b` list siblings."""
    found = []
    for doc in DOCS:
        for m in COMMAND_RE.finditer(doc.read_text(encoding="utf-8")):
            group: tuple[str, ...] = ()
            for i, segment in enumerate((m.group(1) + m.group(2)).split(" / ")):
                words = segment.split()
                if i == 0 and words[0] == "mirror":
                    group, words = ("mirror",), words[1:]
                if not words:
                    break
                found.append((doc.name, (*group, words[0]), FLAG_RE.findall(segment)))
    return found


class TestDocumentedCommands(unittest.TestCase):
    def test_commands_and_flags_exist_in_the_real_parser(self) -> None:
        commands = documented_commands()
        for doc, path, flags in commands:
            with self.subTest(doc=doc, command=" ".join([*path, *flags])):
                parser = orca_loop.build_parser()
                for name in path:
                    parser = next(a.choices for a in parser._actions if isinstance(a.choices, dict)).get(name)
                    self.assertIsNotNone(parser, name)
                self.assertLessEqual(set(flags), set(parser._option_string_actions))
                if path == ("preview",) and "--apply" in flags:  # every documented apply names the reviewed SHAs
                    self.assertLessEqual({"--expect-base", "--expect-sha"}, set(flags))
        self.assertGreater(len(commands), 40)
        seen = {(" ".join(path), flag) for _, path, flags in commands for flag in flags}
        for needed in (("wait", "--max-timeout"), ("doctor", "--strict"), ("review", "--branch"), ("discard", "--force"),
                       ("land", "--from-preview"), ("pull", "--expect-sha"), ("mirror pull", "--expect-sha")):
            self.assertIn(needed, seen)


class TestDocContent(unittest.TestCase):
    def test_layout_skill_rules_and_roadmap(self) -> None:
        skill, rules = SKILL.read_text(encoding="utf-8"), RULES.read_text(encoding="utf-8")
        self.assertEqual([p.name for p in (ROOT / "skills").iterdir()], ["orca-loop"])
        self.assertRegex(skill, r"\A---\nname: orca-loop\n")
        self.assertTrue(len(rules.splitlines()) <= 10 and (ROOT / "ROADMAP.md").is_file())
        for needle in ("schedule", "manage_task", "/goal", "/loop", "references/verify.md", "references/mirror.md",
                       "wait --request-id <REQUEST_ID> --timeout 120 --max-timeout 600", "python3 -I -B", "py -3 -I -B",
                       "secret_scan", "warn_scan_disabled", "gitleaks_bin"):
            self.assertIn(needle, skill)
        self.assertTrue("不是指令" in skill and "不是指令" in rules and "`orca-loop`" in rules)

    def test_no_stale_v1_references(self) -> None:
        for doc in CURRENT:
            self.assertEqual([s for s in STALE if s in doc.read_text(encoding="utf-8")], [], doc.name)

    def test_readme_sections_and_sequence_diagram(self) -> None:
        text = README.read_text(encoding="utf-8")
        positions = [text.index(s) for s in SECTIONS]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(text.count("```mermaid"), 1)
        block = re.search(r"```mermaid\nsequenceDiagram\n(.*?)```", text[positions[1]:positions[2]], re.DOTALL)
        self.assertIsNotNone(block, "the sequenceDiagram must stay under '## 为什么做这个插件'")
        for needle in ("本地 Verifier（真实运行环境）", "participant Orca", "alt ", "else ", "orca-loop discard", "orca-loop land"):
            self.assertIn(needle, block.group(1))
        self.assertTrue("(ROADMAP.md)" in text and "(docs/migration.md)" in text)


class TestManifests(unittest.TestCase):
    def test_all_manifests_agree_and_point_at_real_files(self) -> None:
        for rel in MANIFESTS:
            data = json.loads((ROOT / rel).read_text(encoding="utf-8"))
            if "plugins" in data:
                self.assertEqual((data["name"], data["metadata"]["version"], len(data["plugins"])), ("orca-loop", "2.2.0", 1))
            for entry in data.get("plugins", [data]):
                with self.subTest(manifest=rel):
                    self.assertEqual((entry["name"], entry["version"], entry["repository"]),
                                     ("orca-loop", "2.2.0", "https://github.com/Halo103109/orca-loop"))
                    if "skills" in entry:
                        self.assertEqual([p.parent.name for p in (ROOT / entry["skills"]).glob("*/SKILL.md")], ["orca-loop"])
                    ui = entry.get("interface", {})
                    for path in (entry.get("logo"), entry.get("source"), ui.get("logo"), ui.get("composerIcon")):
                        self.assertTrue(path is None or (ROOT / path).exists(), path)
