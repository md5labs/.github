"""self-check.yml 和本仓工作流清单的一致性测试。只用标准库：python3 -m unittest discover -s tests（在仓根）。

本仓每个可复用工作流（on: workflow_call）都要在 self-check 里自测调用一次，README 的工作流表正好列出它们；
删掉的工作流不能在 self-check 或 README 里留下引用。各仓必过检查认的「security / security」靠 self-check 的 job id
security 加 security.yml 的 job 名 security 拼出来，这里一并守着。"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
SELF_CHECK = WORKFLOWS / "self-check.yml"


def reusable_workflows() -> list[str]:
    return sorted(p.name for p in WORKFLOWS.glob("*.yml") if re.search(r"(?m)^  workflow_call:", p.read_text()))


def self_check_uses() -> list[str]:
    return re.findall(r"(?m)^    uses: \./\.github/workflows/(\S+)$", SELF_CHECK.read_text())


class SelfCheckTest(unittest.TestCase):
    def test_self_check_only_calls_workflows_that_exist(self):
        uses = self_check_uses()
        self.assertTrue(uses)
        for name in uses:
            with self.subTest(name):
                self.assertTrue((WORKFLOWS / name).is_file(), f"self-check 调用的 {name} 不存在")

    def test_every_reusable_workflow_is_self_checked_once(self):
        uses = self_check_uses()
        self.assertEqual(len(uses), len(set(uses)), "self-check 里同一个工作流只调一次")
        self.assertEqual(sorted(uses), reusable_workflows(), "可复用工作流和 self-check 调用的要一一对上")

    def test_readme_lists_exactly_the_reusable_workflows(self):
        listed = re.findall(r"(?m)^\| `\.github/workflows/([^`]+)` \|", (ROOT / "README.md").read_text())
        self.assertEqual(sorted(listed), reusable_workflows())

    def test_security_check_name_stays_security_slash_security(self):
        job = re.search(r"(?ms)^  security:\n(.*?)(?=^  \S|\Z)", SELF_CHECK.read_text())
        self.assertIsNotNone(job, "self-check 里 job id 要是 security")
        self.assertIn("    uses: ./.github/workflows/security.yml\n", job.group(1))
        self.assertRegex((WORKFLOWS / "security.yml").read_text(), r"(?m)^  security:\n    name: security$")

    def test_self_check_runs_this_test(self):
        self.assertIn("test_self_check", SELF_CHECK.read_text())


if __name__ == "__main__":
    unittest.main()
