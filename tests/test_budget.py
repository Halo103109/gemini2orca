"""Codebase size budget guard (defined in ROADMAP.md Section 5).

Enforced since the v2.0.0 cutover (Phase 2): core, production and test Python must stay within their
non-empty line budgets. SKILL.md and README.md physical line counts are a soft reminder only.
"""

from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENFORCE_BUDGET = True

MAX_CORE_LINES = 1700
MAX_PROD_LINES = 2200
MAX_TEST_LINES = 1600
SOFT_DOC_LINES = {"skills/orca-loop/SKILL.md": 150, "README.md": 200}


def non_empty_lines(path: Path) -> int:
    return sum(1 for line in path.read_text(encoding="utf-8").splitlines() if line.strip())


def collect_counts() -> tuple[int, int, int, dict[str, int]]:
    prod_files = sorted(
        p
        for p in ROOT.rglob("*.py")
        if ".git" not in p.parts and "tests" not in p.parts and "__pycache__" not in p.parts
    )
    test_files = sorted(
        p for p in (ROOT / "tests").rglob("*.py") if "__pycache__" not in p.parts
    )
    by_file = {p.relative_to(ROOT).as_posix(): non_empty_lines(p) for p in [*prod_files, *test_files]}
    prod_total = sum(by_file[p.relative_to(ROOT).as_posix()] for p in prod_files)
    excluded_from_core = {"install.py", "skills/orca-loop/scripts/mirror.py"}
    core_total = sum(
        by_file[p.relative_to(ROOT).as_posix()]
        for p in prod_files
        if p.relative_to(ROOT).as_posix() not in excluded_from_core
    )
    test_total = sum(by_file[p.relative_to(ROOT).as_posix()] for p in test_files)
    return core_total, prod_total, test_total, by_file


class TestBudget(unittest.TestCase):
    def test_code_size_budget(self) -> None:
        core, prod, tests, _ = collect_counts()
        mode = "ENFORCED" if ENFORCE_BUDGET else "REPORT-ONLY"
        print(
            f"\n[budget:{mode}] core={core}/{MAX_CORE_LINES} "
            f"prod={prod}/{MAX_PROD_LINES} tests={tests}/{MAX_TEST_LINES}"
        )
        for rel, limit in SOFT_DOC_LINES.items():
            lines = len((ROOT / rel).read_text(encoding="utf-8").splitlines())
            print(f"[budget:soft] {rel}={lines}/{limit}" + ("" if lines <= limit else " (over the soft limit)"))
        if ENFORCE_BUDGET:
            self.assertLessEqual(core, MAX_CORE_LINES, f"Core Python exceeds {MAX_CORE_LINES} non-empty lines")
            self.assertLessEqual(prod, MAX_PROD_LINES, f"Total production Python exceeds {MAX_PROD_LINES} non-empty lines")
            self.assertLessEqual(tests, MAX_TEST_LINES, f"Total test Python exceeds {MAX_TEST_LINES} non-empty lines")


if __name__ == "__main__":
    unittest.main(verbosity=2)
