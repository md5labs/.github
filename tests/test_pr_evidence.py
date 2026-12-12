"""pr_evidence.py 的测试。只用标准库：python3 -m unittest discover -s tests（在 org-dot-github 目录下）。"""

from __future__ import annotations

import importlib.util
import io
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github" / "scripts" / "pr_evidence.py"
TEMPLATE = ROOT / ".github" / "pull_request_template.md"

_spec = importlib.util.spec_from_file_location("pr_evidence", SCRIPT)
pe = importlib.util.module_from_spec(_spec)
sys.modules["pr_evidence"] = pe
_spec.loader.exec_module(pe)


def template_example() -> str:
    text = TEMPLATE.read_text(encoding="utf-8")
    m = re.search(r"<!-- 例子开始[^\n]*\n(.*?)例子结束 -->", text, re.S)
    assert m, "模板里找不到例子"
    return m.group(1)


GOOD = """## 目标

查别人的报告页加上「这条不对」按钮，点了以后这一条马上对所有人撤下。

## 验收清单

1. [spec] 登录用户点「这条不对」，这一条对所有人撤下
   - 证据：tests/web/test_flags.py::test_ac1_flag_hides_item tests/web/test_flags.py::TestQuota::test_ac1_quota
2. [vm-run] 在机器里点一次，页面上这一条消失
   - 证据：[录屏](https://app.devin.ai/sessions/abc/recording)
3. [prod-check] 上线后点一条测试人物的条目，生产页面上消失
   - 证据：部署 Bot 用内测号点一次，截图回帖
"""


class ParseTest(unittest.TestCase):
    def test_template_example_passes(self):
        res = pe.parse_body(template_example())
        self.assertEqual(res.errors, [])
        self.assertEqual(len(res.items), 6)
        self.assertEqual(
            res.spec_ids,
            [
                "tests/billing/stripe/test_fulfill.py::test_ac1_paid_session_credits_wallet",
                "tests/billing/stripe/test_fulfill.py::test_ac2_duplicate_webhook_credits_once",
                "tests/billing/stripe/test_fulfill.py::test_ac3_receipt_mail_sent",
            ],
        )

    def test_normal_body(self):
        res = pe.parse_body(GOOD)
        self.assertEqual(res.errors, [])
        self.assertEqual(res.warnings, [])
        self.assertEqual(
            res.spec_ids,
            ["tests/web/test_flags.py::test_ac1_flag_hides_item", "tests/web/test_flags.py::TestQuota::test_ac1_quota"],
        )

    def test_missing_evidence_is_reported(self):
        body = GOOD.replace(
            "   - 证据：tests/web/test_flags.py::test_ac1_flag_hides_item tests/web/test_flags.py::TestQuota::test_ac1_quota\n",
            "   - 证据：跑过了\n",
        ).replace("   - 证据：[录屏](https://app.devin.ai/sessions/abc/recording)\n", "")
        res = pe.parse_body(body)
        self.assertEqual(len(res.errors), 2, res.errors)
        self.assertIn("第 1 条是 [spec]", res.errors[0])
        self.assertIn("第 2 条是 [vm-run]", res.errors[1])
        self.assertEqual(res.spec_ids, [])

    def test_untouched_template_fails(self):
        res = pe.parse_body(TEMPLATE.read_text(encoding="utf-8"))
        joined = "\n".join(res.errors)
        self.assertIn("「## 目标」一节是空的", joined)
        self.assertIn("第 1 条没写用户能看到的行为", joined)
        self.assertIn("第 1 条是 [spec]", joined)
        self.assertIn("第 2 条是 [vm-run]", joined)
        self.assertIn("第 3 条是 [prod-check]", joined)

    def test_missing_sections(self):
        res = pe.parse_body("修了个 bug")
        self.assertEqual(len(res.errors), 2)
        res = pe.parse_body(None)
        self.assertEqual(len(res.errors), 2)

    def test_unknown_kind_gap_and_too_many(self):
        body = "## 目标\n做点事\n## 验收清单\n1. [unit] 什么\n   - 证据：x\n3. [manual] 什么\n   - 证据：用户看过\n"
        joined = "\n".join(pe.parse_body(body).errors)
        self.assertIn("第 1 条没写证据类型", joined)
        self.assertIn("编号要从 1 连续", joined)
        many = "## 目标\n做点事\n## 验收清单\n" + "".join(
            f"{i}. [manual] 行为 {i}\n   - 证据：用户看过\n" for i in range(1, 9)
        )
        self.assertIn("最多 7 条", "\n".join(pe.parse_body(many).errors))

    def test_unverified_reason(self):
        body = "## 目标\n做点事\n## 验收清单\n1. [manual] 手机上显示正常\n   - 未验原因：要真机\n2. [spec] 行为\n   - 未验原因：懒\n"
        res = pe.parse_body(body)
        self.assertEqual(len(res.errors), 1)
        self.assertIn("不能用「未验原因」代替", res.errors[0])
        self.assertIn("只有 2 条", res.warnings[0])

    def test_shell_metacharacters_never_reach_ids(self):
        body = "## 目标\nx\n## 验收清单\n1. [spec] y\n   - 证据：tests/a.py::t;rm$(id) tests/b.py::u&&x\n"
        ids = pe.parse_body(body).spec_ids
        self.assertEqual(ids, ["tests/a.py::t", "tests/b.py::u"])


JUNIT = """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest">
<testcase classname="tests.web.test_flags" name="test_ac1_flag_hides_item" time="0.1"/>
<testcase classname="tests.web.test_flags.TestQuota" name="test_ac1_quota[a]" time="0.1"/>
<testcase classname="tests.web.test_flags.TestQuota" name="test_ac1_quota[b]" time="0.1"><skipped message="no db"/></testcase>
<testcase classname="tests.web.test_flags" name="test_ac2_broken" time="0.1"><failure message="boom"/></testcase>
<testcase classname="github.com/md5labs/uploadme/internal/report" name="TestStatusGate/court" time="0.1"/>
</testsuite></testsuites>
"""


class VerifyTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        Path(self.dir.name, "pytest.xml").write_text(JUNIT, encoding="utf-8")
        self.cases = pe.load_cases(Path(self.dir.name))

    def tearDown(self):
        self.dir.cleanup()

    def test_passed(self):
        res = pe.verify(
            ["tests/web/test_flags.py::test_ac1_flag_hides_item", "internal/report::TestStatusGate"], self.cases
        )
        self.assertEqual(res.errors, [])

    def test_skipped_failed_and_missing_do_not_count(self):
        res = pe.verify(
            [
                "tests/web/test_flags.py::TestQuota::test_ac1_quota",
                "tests/web/test_flags.py::test_ac2_broken",
                "tests/web/test_flags.py::test_ac3_never_written",
            ],
            self.cases,
        )
        self.assertEqual(len(res.errors), 3, res.errors)
        self.assertIn("skipped", res.errors[0])
        self.assertIn("failed", res.errors[1])
        self.assertIn("没跑到", res.errors[2])

    def test_no_junit_at_all(self):
        res = pe.verify(["tests/web/test_flags.py::test_ac1_flag_hides_item"], [])
        self.assertIn("没跑到", res.errors[0])


class CliTest(unittest.TestCase):
    def run_cli(self, *args, body=None):
        env = dict(os.environ, PR_BODY=body or "")
        env.pop("GITHUB_STEP_SUMMARY", None)
        return subprocess.run([sys.executable, str(SCRIPT), *args], env=env, capture_output=True, text=True)

    def test_parse_and_verify_exit_codes(self):
        with tempfile.TemporaryDirectory() as d:
            ids, out = Path(d, "ids.txt"), Path(d, "out.txt")
            ok = self.run_cli("parse", "--ids-out", str(ids), "--github-output", str(out), body=GOOD)
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
            self.assertEqual(out.read_text(), "has_spec=true\n")
            self.assertEqual(len(ids.read_text().splitlines()), 2)
            bad = self.run_cli("parse", body="## 目标\nx\n## 验收清单\n1. [spec] y\n")
            self.assertEqual(bad.returncode, 1)
            self.assertIn("::error::", bad.stdout)
            Path(d, "junit").mkdir()
            Path(d, "junit", "r.xml").write_text(JUNIT, encoding="utf-8")
            ids.write_text("tests/web/test_flags.py::test_ac1_flag_hides_item\n")
            self.assertEqual(self.run_cli("verify", "--ids", str(ids), "--junit-dir", str(Path(d, "junit"))).returncode, 0)
            ids.write_text("tests/web/test_flags.py::test_ac2_broken\n")
            self.assertEqual(self.run_cli("verify", "--ids", str(ids), "--junit-dir", str(Path(d, "junit"))).returncode, 1)

    def test_ac2_verify_collected_junit(self):
        for has_report in (True, False):
            with self.subTest(has_report=has_report), tempfile.TemporaryDirectory() as d:
                ids = Path(d, "ids.txt")
                ids.write_text("tests/web/test_flags.py::test_ac1_flag_hides_item\n")
                data = io.BytesIO()
                with tarfile.open(fileobj=data, mode="w") as archive:
                    if has_report:
                        report = JUNIT.encode()
                        entry = tarfile.TarInfo("./nested/pytest.xml")
                        entry.size = len(report)
                        archive.addfile(entry, io.BytesIO(report))
                env = dict(os.environ)
                env.pop("GITHUB_STEP_SUMMARY", None)
                result = subprocess.run(
                    [sys.executable, str(SCRIPT), "verify", "--ids", str(ids), "--junit-tar"],
                    input=data.getvalue(), env=env, capture_output=True,
                )
                self.assertEqual(result.returncode, 0 if has_report else 1, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
