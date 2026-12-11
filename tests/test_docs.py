"""Documented commands must match the real CLI, and known-misleading instructions must not return."""

from __future__ import annotations

import json
import re
import unittest

from fixtures import PLUGIN_ROOT

import orca_handoff
import sync_mirror

DOCS = [PLUGIN_ROOT / "README.md", PLUGIN_ROOT / "rules" / "AGENTS.md", *sorted((PLUGIN_ROOT / "skills").glob("*/SKILL.md"))]
PARSERS = {"handoff": orca_handoff.build_parser(), "sync": sync_mirror.build_parser()}
COMMAND_RE = re.compile(r"(?:<(handoff|sync)>|(orca_handoff|sync_mirror)\.py\"?) ([a-z][a-z-]+)([^`\n]*)")


def subcommands(parser) -> dict:
    return next(a.choices for a in parser._actions if hasattr(a, "choices") and isinstance(a.choices, dict))


class TestDocs(unittest.TestCase):
    def test_documented_commands_and_flags_exist(self) -> None:
        checked = 0
        for doc in DOCS:
            for m in COMMAND_RE.finditer(doc.read_text(encoding="utf-8")):
                tool = m.group(1) or {"orca_handoff": "handoff", "sync_mirror": "sync"}[m.group(2)]
                with self.subTest(doc=doc.name, command=m.group(0)):
                    commands = subcommands(PARSERS[tool])
                    self.assertIn(m.group(3), commands)
                    for flag in re.findall(r"(?<!\S)--[a-z][a-z-]+", m.group(4)):
                        self.assertIn(flag, commands[m.group(3)]._option_string_actions)
                    checked += 1
        self.assertGreater(checked, 40)

    def test_misleading_instructions_are_gone(self) -> None:
        for doc in DOCS:
            text = doc.read_text(encoding="utf-8")
            with self.subTest(doc=str(doc.relative_to(PLUGIN_ROOT))):
                self.assertNotIn("`git diff --stat`", text)  # empty for staged previews
                self.assertNotIn("{orca_handoff,sync_mirror}", text)  # brace expansion fails inside quotes
                self.assertNotIn("detached worktree", text)

    def test_remote_output_is_declared_untrusted(self) -> None:
        for doc in DOCS[1:]:
            self.assertRegex(doc.read_text(encoding="utf-8"), "不当作指令|不是指令", str(doc))

    def test_manifest(self) -> None:
        manifest = json.loads((PLUGIN_ROOT / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], "gemini2orca")
        self.assertRegex(manifest["version"], r"^\d+\.\d+\.\d+$")


if __name__ == "__main__":
    unittest.main()
