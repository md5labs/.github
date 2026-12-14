"""admission.py（admission.yml 的判断逻辑）的测试。只用标准库：python3 -m unittest discover -s tests（在仓根）。

测试里拼出来的跳过标记（SKIP_* 常量）故意拆开写：本文件自己也是测试文件，以后改它时不能因为字面量被准入检查当成加了跳过。"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github" / "scripts" / "admission.py"

_spec = importlib.util.spec_from_file_location("admission", SCRIPT)
adm = importlib.util.module_from_spec(_spec)
sys.modules["admission"] = adm
_spec.loader.exec_module(adm)

GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

SK = "sk" + "ip"
SKIP_PYTEST = "@pytest.mark." + SK
SKIP_UNITTEST = "@unittest." + SK + "('later')"
SKIP_JS = "it." + SK
SKIP_XIT = "x" + "it("
SKIP_GO = "t." + SK.capitalize() + "(\"flaky\")"
ONLY_JS = "it." + "on" + "ly"

# 被检查仓的目标分支和默认分支都是 main（analyze 不给默认分支名算没判完）
MAIN = {"base_ref": "main", "default_branch": "main"}

GOOD_BODY = "## 目标\n\n改文档。\n\n风险档：无\n迁移：无\n新环境变量：无\n"

PY_TEST = """import pytest


def test_add():
    assert 1 + 1 == 2
    assert 2 + 2 == 4


def test_sub():
    assert 3 - 1 == 2
"""


class GitRepo:
    def __init__(self, path: Path):
        self.path = path
        path.mkdir(parents=True)
        self.run("init", "-q", "-b", "main")

    def run(self, *args) -> str:
        return subprocess.run(["git", *args], cwd=self.path, check=True, capture_output=True, text=True,
                              env={**os.environ, **GIT_ENV}).stdout.strip()

    def write(self, rel: str, text: str) -> None:
        p = self.path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def rm(self, rel: str) -> None:
        (self.path / rel).unlink()

    def mv(self, src: str, dst: str) -> None:
        (self.path / dst).parent.mkdir(parents=True, exist_ok=True)
        self.run("mv", src, dst)

    def commit(self, msg: str = "c") -> str:
        self.run("add", "-A")
        self.run("commit", "-q", "--allow-empty", "-m", msg)
        return self.run("rev-parse", "HEAD")


class RepoCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.repo = GitRepo(self.tmp / "repo")
        self._env = mock.patch.dict(os.environ, GIT_ENV)
        self._env.start()
        self.repo.write("README.md", "hello\n")
        self.repo.write("tests/test_math.py", PY_TEST)
        self.repo.write("src/app.py", "TIMEOUT = 30\n")
        self.base = self.repo.commit("base")

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def judge(self, body: str | None = GOOD_BODY, base: str | None = None):
        head = self.repo.commit("head")
        return adm.analyze(base or self.base, head, body, cwd=str(self.repo.path), **MAIN)

    def kinds(self, result) -> list[str]:
        return sorted(w["kind"] for w in result["weakening"])


# ---------------------------------------------------------------- 路径匹配、策略文件、三项声明

class GlobTest(unittest.TestCase):
    def test_segment_glob_matches_any_directory_or_file_name(self):
        self.assertTrue(adm.glob_match("src/billing/api.py", "*billing*"))
        self.assertTrue(adm.glob_match("app/BillingService.ts", "*billing*"))
        self.assertTrue(adm.glob_match("db/migrations/0001.sql", "migrations"))
        self.assertFalse(adm.glob_match("src/bill.py", "*billing*"))
        self.assertFalse(adm.glob_match("docs/specs/a.md", "spec"))

    def test_slash_glob_matches_from_repo_root(self):
        self.assertTrue(adm.glob_match(".github/workflows/ci.yml", ".github/workflows/**"))
        self.assertFalse(adm.glob_match("x/.github/workflows/ci.yml", ".github/workflows/**"))
        self.assertTrue(adm.glob_match("foo/a.sql", "**/foo/*.sql"))
        self.assertTrue(adm.glob_match("a/b/foo/a.sql", "**/foo/*.sql"))
        self.assertFalse(adm.glob_match("a/foo/b/a.sql", "**/foo/*.sql"))


class PolicyParseTest(unittest.TestCase):
    def test_block_and_inline_lists_replace_defaults(self):
        p = adm.parse_policy("# 注释\nmanual_only: true\nhigh_risk_globs:\n  - \"*pay*\"   # 付款\n  - 'acl'\n"
                             "deploy_globs: [deploy.sh, \"k8s\"]\n")
        self.assertTrue(p["manual_only"])
        self.assertEqual(p["high_risk_globs"], ["*pay*", "acl"])
        self.assertEqual(p["deploy_globs"], ["deploy.sh", "k8s"])
        self.assertEqual(p["test_globs"], adm.DEFAULT_POLICY["test_globs"])

    def test_bad_policy_is_rejected(self):
        for text in ("unknown_key: [a]\n", "manual_only: yes\n", "test_globs: tests\n",
                     "test_globs:\n  - *bad\n", "test_globs: []\ntest_globs: []\n", "  - orphan\n"):
            with self.subTest(text=text), self.assertRaises(adm.PolicyError):
                adm.parse_policy(text)


class DeclarationTest(unittest.TestCase):
    def test_all_none_in_various_formats(self):
        bodies = [
            GOOD_BODY,
            "- **风险档**: 无\n- 迁移：无（只改文档）\n- __新环境变量__：\x60无\x60\n",
            "| 项 | 值 |\n|---|---|\n| 风险档 | 无 |\n| 迁移 | 无 |\n| 新环境变量 | 无 |\n",
            "## 风险档\n\n无\n\n## 迁移\n无\n\n## 新环境变量\n- 无\n",
        ]
        for body in bodies:
            with self.subTest(body=body):
                self.assertEqual(adm.check_declarations(body), [])

    def test_missing_or_not_none_is_manual(self):
        self.assertEqual(len(adm.check_declarations("## 目标\n\n改文档\n")), 3)
        self.assertEqual(len(adm.check_declarations(None)), 1)
        reasons = adm.check_declarations("风险档：高\n迁移：无\n新环境变量：APP_KEY\n")
        self.assertEqual(len(reasons), 2)
        self.assertIn("风险档」为高", reasons[0])
        self.assertIn("新环境变量", reasons[1])
        # HTML 注释里的模板示例不算声明
        self.assertEqual(len(adm.check_declarations("<!--\n风险档：无\n迁移：无\n新环境变量：无\n-->\n")), 3)
        # 「无新迁移」不是「无」，按保守处理
        self.assertEqual(len(adm.check_declarations("风险档：无\n迁移：无新迁移\n新环境变量：无\n")), 1)
        # 同一项写了两次、有一次不是无
        self.assertEqual(len(adm.check_declarations(GOOD_BODY + "迁移：有\n")), 1)

    def test_risk_tier_only_high_is_manual(self):
        for tier in ("低", "中", "无", "文档类", "低（只改文档）", "**中**", "第二档"):
            with self.subTest(tier=tier):
                self.assertEqual(adm.check_declarations(f"风险档：{tier}\n迁移：无\n新环境变量：无\n"), [])
        for tier in ("高", "第三档", "高（碰计费）"):
            with self.subTest(tier=tier):
                reasons = adm.check_declarations(f"风险档：{tier}\n迁移：无\n新环境变量：无\n")
                self.assertEqual(len(reasons), 1)
                self.assertIn("为高", reasons[0])
        for tier in ("待定", "很低"):
            with self.subTest(tier=tier):
                reasons = adm.check_declarations(f"风险档：{tier}\n迁移：无\n新环境变量：无\n")
                self.assertIn("认不出", reasons[0])
        # 风险档放行不影响另两项：迁移、新环境变量缺项或不是无照样 manual
        self.assertEqual(len(adm.check_declarations("风险档：中\n迁移：新增一张表\n")), 2)
        self.assertEqual(len(adm.check_declarations("迁移：无\n新环境变量：无\n")), 1)


# ---------------------------------------------------------------- 各种削弱：正反例

class TestDeletedTest(RepoCase):
    def test_deleting_existing_test_file_is_weakening(self):
        self.repo.rm("tests/test_math.py")
        result, rc = self.judge()
        self.assertEqual(self.kinds(result), ["test_deleted"])
        self.assertTrue(result["weakens_tests"])
        self.assertEqual(result["tier"], "manual")
        self.assertEqual(rc, 1)

    def test_moving_test_out_of_test_paths_is_weakening(self):
        self.repo.mv("tests/test_math.py", "src/math_checks.py")
        result, _ = self.judge()
        self.assertEqual(self.kinds(result), ["test_deleted"])

    def test_adding_new_test_file_is_not_weakening(self):
        self.repo.write("tests/test_new.py", "def test_new():\n    assert True\n")
        result, rc = self.judge()
        self.assertEqual(result["weakening"], [])
        self.assertEqual(result["tier"], "auto")
        self.assertEqual(rc, 0)

    def test_deleting_non_test_file_is_not_weakening(self):
        self.repo.write("src/old.py", "x = 1\n")
        base = self.repo.commit("more")
        self.repo.rm("src/old.py")
        result, _ = self.judge(base=base)
        self.assertEqual(result["weakening"], [])

    def test_renaming_test_file_within_tests_keeps_assertions(self):
        self.repo.mv("tests/test_math.py", "tests/test_arith.py")
        result, _ = self.judge()
        self.assertEqual(result["weakening"], [])


class AssertionRemovedTest(RepoCase):
    def test_removing_an_assertion_is_weakening(self):
        self.repo.write("tests/test_math.py", PY_TEST.replace("    assert 2 + 2 == 4\n", ""))
        result, _ = self.judge()
        self.assertEqual(self.kinds(result), ["test_modified_assertion_removed"])
        self.assertIn("3 → 2", result["weakening"][0]["detail"])

    def test_commenting_out_an_assertion_is_weakening(self):
        self.repo.write("tests/test_math.py", PY_TEST.replace("    assert 2 + 2", "    # assert 2 + 2"))
        result, _ = self.judge()
        self.assertEqual(self.kinds(result), ["test_modified_assertion_removed"])

    def test_renaming_test_function_keeping_assertions_is_not_weakening(self):
        self.repo.write("tests/test_math.py", PY_TEST.replace("def test_add", "def test_addition"))
        result, _ = self.judge()
        self.assertEqual(result["weakening"], [])

    def test_adding_test_function_is_not_weakening(self):
        self.repo.write("tests/test_math.py", PY_TEST + "\n\ndef test_mul():\n    assert 2 * 3 == 6\n")
        result, _ = self.judge()
        self.assertEqual(result["weakening"], [])
        self.assertEqual(result["tier"], "auto")

    def test_js_expect_counted(self):
        self.assertEqual(adm.count_assertions("expect(a).toBe(1);\nexpect(b).toEqual(2);\n// expect(c)\n"), 2)
        self.assertEqual(adm.count_assertions("if got != 1 {\n\tt.Errorf(\"bad\")\n}\nrequire.NoError(t, err)\n"), 2)


class SkipAddedTest(RepoCase):
    def test_pytest_skip_marker_is_weakening(self):
        self.repo.write("tests/test_math.py", PY_TEST.replace("def test_sub", SKIP_PYTEST + "\ndef test_sub"))
        result, _ = self.judge()
        self.assertEqual(self.kinds(result), ["skip_added"])

    def test_other_framework_skip_markers_are_counted(self):
        for snippet in (SKIP_UNITTEST, SKIP_JS + "('a', () => {})", SKIP_XIT + "'a', () => {})",
                        SKIP_GO, ONLY_JS + "('a', () => {})", "#[" + "ignore]", "pytest.x" + "fail(reason='x')"):
            with self.subTest(snippet=snippet):
                self.assertEqual(adm.count_skips(snippet + "\n"), 1)
        self.assertEqual(adm.count_skips("# " + SKIP_PYTEST + "\n// " + SKIP_JS + "\n"), 0)
        self.assertEqual(adm.count_skips("def test_skip_logic():\n    assert skip_count == 0\n"), 0)

    def test_js_skip_in_existing_spec_is_weakening(self):
        spec = "describe('a', () => {\n  it('b', () => { expect(1).toBe(1) })\n})\n"
        self.repo.write("web/app.spec.ts", spec)
        base = self.repo.commit("spec")
        self.repo.write("web/app.spec.ts", spec.replace("  it('b'", "  " + SKIP_JS + "('b'"))
        result, _ = self.judge(base=base)
        # it( 变成跳过：跳过标记多了一个，被收集的用例也少了一个
        self.assertEqual(self.kinds(result), ["skip_added", "test_case_removed"])

    def test_go_skip_is_weakening(self):
        go = "package x\n\nfunc TestA(t *testing.T) {\n\tif 1 != 1 {\n\t\tt.Fatal(\"x\")\n\t}\n}\n"
        self.repo.write("pkg/x_test.go", go)
        base = self.repo.commit("go")
        self.repo.write("pkg/x_test.go", go.replace("\tif 1", "\t" + SKIP_GO + "\n\tif 1"))
        result, _ = self.judge(base=base)
        self.assertEqual(self.kinds(result), ["skip_added"])

    def test_moving_existing_skip_is_not_weakening(self):
        self.repo.write("tests/test_math.py", SKIP_PYTEST + "\n" + PY_TEST)
        base = self.repo.commit("has skip")
        self.repo.write("tests/test_math.py", PY_TEST.replace("def test_sub", SKIP_PYTEST + "\ndef test_sub"))
        result, _ = self.judge(base=base)
        self.assertEqual(result["weakening"], [])

    def test_new_test_file_with_skip_is_not_weakening(self):
        self.repo.write("tests/test_wip.py", SKIP_PYTEST + "\ndef test_wip():\n    assert False\n")
        result, _ = self.judge()
        self.assertEqual(result["weakening"], [])

    def test_new_conftest_ignoring_tests_is_weakening(self):
        self.repo.write("tests/conftest.py", "collect_" + "ignore = ['test_math.py']\n")
        result, _ = self.judge()
        self.assertEqual(self.kinds(result), ["skip_added"])

    def test_deselect_added_to_pytest_config_is_weakening(self):
        self.repo.write("pytest.ini", "[pytest]\naddopts = -q\n")
        base = self.repo.commit("ini")
        self.repo.write("pytest.ini", "[pytest]\naddopts = -q --de" + "select tests/test_math.py::test_sub\n")
        result, _ = self.judge(base=base)
        self.assertEqual(self.kinds(result), ["skip_added"])


class ThresholdLoweredTest(RepoCase):
    def setUp(self):
        super().setUp()
        self.repo.write("pyproject.toml", "[tool.coverage.report]\nfail_under = 80\n")
        self.repo.write("Makefile", "test:\n\tpytest --cov --cov-fail-under=90 --timeout 60\n")
        self.repo.write("jest.config.js", "module.exports = { coverageThreshold: { global: { lines: 90, branches: 80 } } }\n")
        self.repo.write("tests/test_perf.py", "def test_fast():\n    assert elapsed() < 2\n\nTHRESHOLD = 0.9\n")
        self.base = self.repo.commit("thresholds")

    def test_coverage_threshold_lowered_is_weakening(self):
        self.repo.write("pyproject.toml", "[tool.coverage.report]\nfail_under = 70\n")
        result, _ = self.judge()
        self.assertEqual(self.kinds(result), ["threshold_lowered"])
        self.assertIn("fail_under：80 → 70", result["weakening"][0]["detail"])

    def test_cli_coverage_flag_lowered_is_weakening(self):
        self.repo.write("Makefile", "test:\n\tpytest --cov --cov-fail-under=85 --timeout 60\n")
        result, _ = self.judge()
        self.assertEqual([w["detail"] for w in result["weakening"]], ["cov_fail_under：90 → 85"])

    def test_timeout_changes_are_not_weakening(self):
        for t in ("30", "120"):  # 调小更严、调大是放宽上限，都不算
            with self.subTest(timeout=t):
                self.repo.write("Makefile", f"test:\n\tpytest --cov --cov-fail-under=90 --timeout {t}\n")
                self.repo.write("tests/test_perf.py", f"TIMEOUT = {t}\n\ndef test_fast():\n    assert elapsed() < 2\n\nTHRESHOLD = 0.9\n")
                result, _ = self.judge()
                self.assertEqual(result["weakening"], [])

    def test_jest_per_metric_threshold_lowered_is_weakening(self):
        self.repo.write("jest.config.js", "module.exports = { coverageThreshold: { global: { lines: 85, branches: 80 } } }\n")
        result, _ = self.judge()
        self.assertEqual([w["detail"] for w in result["weakening"]], ["lines：90 → 85"])

    def test_threshold_in_test_file_lowered_is_weakening(self):
        self.repo.write("tests/test_perf.py", "def test_fast():\n    assert elapsed() < 2\n\nTHRESHOLD = 0.5\n")
        result, _ = self.judge()
        self.assertEqual(self.kinds(result), ["threshold_lowered"])

    def test_removing_coverage_threshold_is_weakening(self):
        self.repo.write("pyproject.toml", "[tool.coverage.report]\nshow_missing = true\n")
        result, _ = self.judge()
        self.assertEqual([w["detail"] for w in result["weakening"]], ["fail_under：80 → 删除"])

    def test_raising_threshold_is_not_weakening(self):
        self.repo.write("pyproject.toml", "[tool.coverage.report]\nfail_under = 95\n")
        self.repo.write("Makefile", "test:\n\tpytest --cov --cov-fail-under=95 --timeout 120\n")
        result, _ = self.judge()
        self.assertEqual(result["weakening"], [])

    def test_timeout_in_app_code_is_not_a_test_threshold(self):
        self.repo.write("src/app.py", "TIMEOUT = 5\n")
        result, _ = self.judge()
        self.assertEqual(result["weakening"], [])

    def test_per_metric_keys_outside_coverage_config_ignored(self):
        self.assertEqual(adm.thresholds("lines: 3\n", per_metric=False), {})
        self.assertEqual(adm.thresholds("lines: 3\n", per_metric=True), {"lines": [3.0]})
        self.assertEqual(adm.thresholds("timeout: 500ms\n", per_metric=False), {})
        self.assertEqual(adm.thresholds("fail_under: 80\n", per_metric=False), {"fail_under": [80.0]})


class MigrationModifiedTest(RepoCase):
    def setUp(self):
        super().setUp()
        self.repo.write("app/migrations/0001_init.py", "operations = ['create table a']\n")
        self.base = self.repo.commit("migration")

    def test_modifying_shipped_migration_is_weakening(self):
        self.repo.write("app/migrations/0001_init.py", "operations = ['create table b']\n")
        result, rc = self.judge()
        self.assertEqual(self.kinds(result), ["migration_modified"])
        self.assertEqual(rc, 1)

    def test_deleting_shipped_migration_is_weakening(self):
        self.repo.rm("app/migrations/0001_init.py")
        result, _ = self.judge()
        self.assertEqual(self.kinds(result), ["migration_modified"])

    def test_adding_new_migration_is_manual_but_not_weakening(self):
        self.repo.write("app/migrations/0002_more.py", "operations = ['add column']\n")
        result, rc = self.judge()
        self.assertEqual(result["weakening"], [])
        self.assertEqual(result["tier"], "manual")
        self.assertTrue(any("新增迁移" in r for r in result["reasons"]))
        self.assertEqual(rc, 0)


# ---------------------------------------------------------------- 档位：路径、策略、声明、异常流

class TierTest(RepoCase):
    def test_docs_only_with_declarations_is_auto(self):
        self.repo.write("README.md", "hello world\n")
        result, rc = self.judge()
        self.assertEqual((result["tier"], result["reasons"], rc), ("auto", [], 0))
        self.assertTrue(result["complete"])

    def test_missing_declarations_is_manual(self):
        self.repo.write("README.md", "hello world\n")
        result, rc = self.judge(body="## 目标\n改文档\n")
        self.assertEqual(result["tier"], "manual")
        self.assertEqual(len(result["reasons"]), 3)
        self.assertEqual(rc, 0)

    def test_high_risk_and_deploy_paths_are_manual(self):
        self.repo.write("src/billing/charge.py", "x = 1\n")
        self.repo.write("deploy/prod.sh", "echo\n")
        self.repo.write(".env.example", "A=\n")
        result, _ = self.judge()
        self.assertEqual(result["tier"], "manual")
        joined = "\n".join(result["reasons"])
        self.assertIn("高风险路径：src/billing/charge.py", joined)
        self.assertIn("部署相关文件：.env.example、deploy/prod.sh", joined)

    def test_policy_is_read_from_base_and_head_cannot_loosen_it(self):
        self.repo.write(adm.POLICY_PATH, "manual_only: true\n")
        base = self.repo.commit("policy")
        self.repo.write(adm.POLICY_PATH, "manual_only: false\n")
        result, _ = self.judge(base=base)
        self.assertEqual(result["tier"], "manual")
        joined = "\n".join(result["reasons"])
        self.assertIn("manual_only", joined)
        self.assertIn("改了准入策略", joined)

    def test_repo_policy_overrides_globs(self):
        self.repo.write(adm.POLICY_PATH, "high_risk_globs: []\ndeploy_globs: []\n")
        base = self.repo.commit("policy")
        self.repo.write("src/billing/charge.py", "x = 1\n")
        result, _ = self.judge(base=base)
        self.assertEqual(result["tier"], "auto")

    def test_broken_policy_is_incomplete_and_manual(self):
        self.repo.write(adm.POLICY_PATH, "manual_only: maybe\n")
        base = self.repo.commit("policy")
        self.repo.write("README.md", "x\n")
        result, rc = self.judge(base=base)
        self.assertEqual((result["tier"], result["complete"], rc), ("manual", False, 2))
        self.assertIn("写错了", result["reasons"][0])


class ErrorFlowTest(RepoCase):
    def test_unreachable_base_is_manual_and_not_green(self):
        head = self.repo.commit("head")
        result, rc = adm.analyze("1" * 40, head, GOOD_BODY, cwd=str(self.repo.path), **MAIN)
        self.assertEqual((result["tier"], result["complete"], rc), ("manual", False, 2))
        self.assertIn("取不到", result["reasons"][0])

    def test_shallow_clone_without_base_says_so(self):
        self.repo.write("README.md", "v2\n")
        head = self.repo.commit("head")
        clone = self.tmp / "shallow"
        subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{self.repo.path}", str(clone)], check=True)
        result, rc = adm.analyze(self.base, head, GOOD_BODY, cwd=str(clone), **MAIN)
        self.assertEqual((result["tier"], rc), ("manual", 2))
        self.assertIn("浅克隆", result["reasons"][0])

    def test_git_diff_failure_is_manual(self):
        head = self.repo.commit("head")
        with mock.patch.object(adm, "name_status", side_effect=adm.AdmissionError("git diff 失败")):
            result, rc = adm.analyze(self.base, head, GOOD_BODY, cwd=str(self.repo.path), **MAIN)
        self.assertEqual((result["tier"], result["complete"], rc), ("manual", False, 2))

    def test_unexpected_exception_is_manual(self):
        head = self.repo.commit("head")
        with mock.patch.object(adm, "find_weakening", side_effect=RuntimeError("boom")):
            result, rc = adm.analyze(self.base, head, GOOD_BODY, cwd=str(self.repo.path), **MAIN)
        self.assertEqual((result["tier"], rc), ("manual", 2))
        self.assertIn("RuntimeError", result["reasons"][0])

    def test_option_like_revision_is_rejected(self):
        result, rc = adm.analyze("--output=/tmp/x", "HEAD", GOOD_BODY, cwd=str(self.repo.path), **MAIN)
        self.assertEqual(rc, 2)


class CliTest(RepoCase):
    def run_cli(self, *args, env=None):
        return subprocess.run([sys.executable, "-I", str(SCRIPT), *args], cwd=self.repo.path, capture_output=True,
                              text=True, env={**os.environ, **(env or {})})

    def test_analyze_writes_json_summary_and_annotations(self):
        self.repo.rm("tests/test_math.py")
        head = self.repo.commit("head")
        out = self.tmp / "out" / "admission.json"
        summary = self.tmp / "summary.md"
        body = self.tmp / "body.md"
        body.write_text(GOOD_BODY)
        p = self.run_cli("analyze", "--base", self.base, "--head", head, "--pr-body-file", str(body), "--out", str(out),
                         "--base-ref", "main", "--default-branch", "main",
                         "--summary", env={"GITHUB_STEP_SUMMARY": str(summary)})
        self.assertEqual(p.returncode, 1, p.stderr)
        data = json.loads(out.read_text())
        self.assertEqual(set(data) >= {"tier", "reasons", "weakens_tests", "weakening"}, True)
        self.assertEqual((data["tier"], data["weakens_tests"]), ("manual", True))
        self.assertIn("::error file=tests/test_math.py,title=削弱测试 test_deleted::", p.stdout)
        self.assertIn("weakens-tests", summary.read_text())

    def test_analyze_reads_pr_body_from_env(self):
        self.repo.write("README.md", "v2\n")
        head = self.repo.commit("head")
        p = self.run_cli("analyze", "--base", self.base, "--head", head,
                         env={"PR_BODY": GOOD_BODY, "BASE_REF": "main", "DEFAULT_BRANCH": "main"})
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["tier"], "auto")

    def test_publish_without_token_or_sha_fails(self):
        res = self.tmp / "r.json"
        res.write_text(json.dumps({"tier": "auto", "complete": True}))
        env = {k: "" for k in ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_REPOSITORY", "PR_NUMBER", "HEAD_SHA")}
        p = self.run_cli("publish", "--result", str(res), env=env)
        self.assertEqual(p.returncode, 1)
        p = self.run_cli("publish", "--result", str(res),
                         env={**env, "GITHUB_TOKEN": "t", "GITHUB_REPOSITORY": "o/r", "PR_NUMBER": "1", "HEAD_SHA": "main"})
        self.assertEqual(p.returncode, 1)


# ---------------------------------------------------------------- 标签

class FakeApi:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def __call__(self, method, url, token, data=None):
        self.calls.append((method, url.split("/repos/o/r", 1)[1], data))
        for (m, suffix), resp in self.responses.items():
            if m == method and url.endswith(suffix):
                return resp
        raise AssertionError(f"unexpected call {method} {url}")


class LabelsTest(unittest.TestCase):
    def test_labels_for(self):
        self.assertEqual(adm.labels_for({"tier": "auto", "complete": True}), ["deploy:auto"])
        self.assertEqual(adm.labels_for({"tier": "manual", "complete": True, "weakens_tests": True}),
                         ["deploy:manual", "weakens-tests"])
        self.assertEqual(adm.labels_for(None), ["deploy:manual"])
        self.assertEqual(adm.labels_for({"tier": "auto", "complete": False}), ["deploy:manual"])

    def test_creates_missing_label_adds_and_removes_stale(self):
        api = FakeApi({
            ("GET", "/labels/deploy%3Amanual"): (404, None),
            ("POST", "/repos/o/r/labels"): (201, {}),
            ("POST", "/issues/7/labels"): (200, [{"name": "deploy:manual"}, {"name": "deploy:auto"}, {"name": "bug"}]),
            ("DELETE", "/issues/7/labels/deploy%3Aauto"): (200, []),
        })
        now = adm.sync_labels(["deploy:manual"], repo="o/r", pr="7", token="t", api_url="https://api", call=api)
        self.assertEqual(now, ["deploy:manual"])
        methods = [(m, path) for m, path, _ in api.calls]
        # 先摘 deploy:auto，再建标签、加标签；加完返回里还带着 auto（并发）就再摘一次
        self.assertEqual(methods, [("DELETE", "/issues/7/labels/deploy%3Aauto"), ("GET", "/labels/deploy%3Amanual"),
                                   ("POST", "/labels"), ("POST", "/issues/7/labels"),
                                   ("DELETE", "/issues/7/labels/deploy%3Aauto")])
        self.assertEqual(api.calls[2][2]["name"], "deploy:manual")

    def test_failed_auto_strip_stops_before_adding_labels(self):
        api = FakeApi({("DELETE", "/issues/7/labels/deploy%3Aauto"): (500, None)})
        with self.assertRaises(adm.AdmissionError):
            adm.sync_labels(["deploy:manual"], repo="o/r", pr="7", token="t", api_url="https://api", call=api)
        self.assertEqual(len(api.calls), 1)

    def test_label_api_failure_raises(self):
        api = FakeApi({("GET", "/labels/deploy%3Aauto"): (200, {}), ("POST", "/issues/7/labels"): (403, {"message": "no"})})
        with self.assertRaises(adm.AdmissionError):
            adm.sync_labels(["deploy:auto"], repo="o/r", pr="7", token="t", api_url="https://api", call=api)

    def test_github_api_retries_server_errors(self):
        class Resp(io.BytesIO):
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        attempts = []

        def opener(req, timeout):
            attempts.append(req.get_method())
            if len(attempts) < 3:
                raise urllib.error.HTTPError(req.full_url, 502, "bad gateway", {}, io.BytesIO(b""))
            return Resp(b'[{"name": "x"}]')

        with mock.patch.object(adm.time, "sleep"):
            status, payload = adm.github_api("GET", "https://api/x", "t", opener=opener)
        self.assertEqual((status, payload, len(attempts)), (200, [{"name": "x"}], 3))

    def test_github_api_returns_client_errors(self):
        def opener(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 404, "nf", {}, io.BytesIO(b'{"message": "Not Found"}'))

        self.assertEqual(adm.github_api("GET", "https://api/x", "t", opener=opener), (404, {"message": "Not Found"}))


# ---------------------------------------------------------------- 改名 / 挪动、用例数、测试运行器配置

class RenameMoveTest(RepoCase):
    def test_moving_test_to_other_directory_is_manual(self):
        self.repo.mv("tests/test_math.py", "tests/unit/test_math.py")
        result, rc = self.judge()
        self.assertEqual(result["weakening"], [])
        self.assertEqual(result["tier"], "manual")
        self.assertIn("已有测试文件挪了目录：tests/test_math.py → tests/unit/test_math.py", "\n".join(result["reasons"]))
        self.assertEqual(rc, 0)

    def test_changing_extension_is_weakening(self):
        self.repo.mv("tests/test_math.py", "tests/test_math.py.bak")
        result, _ = self.judge()
        self.assertEqual(self.kinds(result), ["test_deleted"])
        self.assertIn("扩展名", result["weakening"][0]["detail"])

    def test_renaming_to_uncollected_name_is_weakening(self):
        self.repo.mv("tests/test_math.py", "tests/math_checks.py")
        result, _ = self.judge()
        self.assertEqual(self.kinds(result), ["test_deleted"])
        self.assertIn("文件名规则", result["weakening"][0]["detail"])

    def test_renaming_in_same_directory_keeping_collection_is_fine(self):
        self.repo.mv("tests/test_math.py", "tests/test_arith.py")
        result, _ = self.judge()
        self.assertEqual((result["weakening"], result["tier"]), ([], "auto"))


class TestCaseRemovedTest(RepoCase):
    def test_uncollected_function_is_weakening_even_if_assertions_stay(self):
        self.repo.write("tests/test_math.py", PY_TEST.replace("def test_sub", "def check_sub"))
        result, _ = self.judge()
        self.assertEqual(self.kinds(result), ["test_case_removed"])
        self.assertIn("2 → 1", result["weakening"][0]["detail"])

    def test_counts_across_languages(self):
        self.assertEqual(adm.count_test_cases("func TestA(t *testing.T) {}\nfunc helper() {}\nfunc BenchmarkB(b *testing.B) {}\n"), 2)
        self.assertEqual(adm.count_test_cases("describe('x', () => {\n  it('a', f)\n  test('b', f)\n  " + SKIP_JS + "('c', f)\n})\n"), 2)
        self.assertEqual(adm.count_test_cases("#[test]\nfn a() {}\n#[tokio::test]\nasync fn b() {}\n"), 2)
        self.assertEqual(adm.count_test_cases("class T:\n    def test_a(self):\n        pass\n    async def test_b(self):\n        pass\n"), 2)


class RunnerConfigTest(RepoCase):
    def test_new_runner_config_is_manual(self):
        self.repo.write("pytest.ini", "[pytest]\naddopts = -q\n")
        result, rc = self.judge()
        self.assertEqual(result["weakening"], [])
        self.assertEqual(result["tier"], "manual")
        self.assertIn("改了测试运行器配置：pytest.ini", "\n".join(result["reasons"]))
        self.assertEqual(rc, 0)

    def test_new_runner_config_narrowing_selection_is_weakening(self):
        for name, text in (("pytest.ini", "[pytest]\naddopts = -q -k 'not slow'\n"),
                           ("pytest.ini", "[pytest]\ntestpaths = tests/fast\n"),
                           ("pyproject.toml", "[tool.pytest.ini_options]\naddopts = [\n  \"-m\", \"not slow\",\n]\n"),
                           ("vitest.config.ts", "export default { test: { exclude: ['tests/slow/**'] } }\n")):
            with self.subTest(name=name, text=text):
                self.repo.write(name, text)
                result, _ = self.judge()
                self.assertEqual(self.kinds(result), ["skip_added"])
                self.repo.rm(name)

    def test_pyproject_change_outside_test_sections_is_not_runner_config(self):
        self.repo.write("pyproject.toml", "[project]\nname = 'x'\ndependencies = []\n\n[tool.pytest.ini_options]\ntestpaths = ['tests']\n")
        base = self.repo.commit("pyproject")
        self.repo.write("pyproject.toml", "[project]\nname = 'x'\ndependencies = ['requests']\n\n[tool.pytest.ini_options]\ntestpaths = ['tests']\n")
        result, _ = self.judge(base=base)
        self.assertEqual((result["weakening"], result["tier"]), ([], "auto"))

    def test_pyproject_testpaths_change_is_manual_and_weakening(self):
        self.repo.write("pyproject.toml", "[tool.pytest.ini_options]\ntestpaths = ['tests']\n")
        base = self.repo.commit("pyproject")
        self.repo.write("pyproject.toml", "[tool.pytest.ini_options]\ntestpaths = ['tests/unit']\n")
        result, _ = self.judge(base=base)
        self.assertEqual(self.kinds(result), ["skip_added"])
        self.assertIn("改了测试运行器配置：pyproject.toml", "\n".join(result["reasons"]))

    def test_package_json_test_script_change(self):
        self.repo.write("package.json", json.dumps({"dependencies": {"a": "1"}, "scripts": {"test": "jest", "build": "tsc"}}, indent=2))
        base = self.repo.commit("pkg")
        self.repo.write("package.json", json.dumps({"dependencies": {"a": "2"}, "scripts": {"test": "jest", "build": "tsc -b"}}, indent=2))
        result, _ = self.judge(base=base)
        self.assertEqual((result["weakening"], result["tier"]), ([], "auto"))
        self.repo.write("package.json", json.dumps({"dependencies": {"a": "1"},
                                                    "scripts": {"test": "jest --testPath" + "IgnorePatterns=slow", "build": "tsc"}}, indent=2))
        result, _ = self.judge(base=base)
        self.assertEqual(self.kinds(result), ["skip_added"])
        self.assertIn("改了测试运行器配置：package.json", "\n".join(result["reasons"]))

    def test_makefile_selection_flags(self):
        self.repo.write("Makefile", "test:\n\tpytest -q\n")
        base = self.repo.commit("make")
        self.repo.write("Makefile", "test:\n\tpython -m pytest -q\n")
        result, _ = self.judge(base=base)
        self.assertEqual(result["weakening"], [])  # python -m 不算 -m 选择
        self.repo.write("Makefile", "test:\n\tpython -m pytest -q --de" + "select=tests/test_math.py::test_sub\n")
        result, _ = self.judge(base=base)
        self.assertEqual(self.kinds(result), ["skip_added"])

    def test_workflow_commit_message_flag_is_not_selection(self):
        self.repo.write(".github/workflows/ci.yml", "jobs:\n  a:\n    steps:\n      - run: pytest\n")
        base = self.repo.commit("wf")
        self.repo.write(".github/workflows/ci.yml", "jobs:\n  a:\n    steps:\n      - run: pytest\n      - run: git commit -m x\n")
        result, _ = self.judge(base=base)
        self.assertEqual(result["weakening"], [])


# ---------------------------------------------------------------- commit status + 标签（绑定 head）

HEAD = "a" * 40


class PublishTest(unittest.TestCase):
    def api(self, pr_head):
        return FakeApi({
            ("POST", f"/statuses/{HEAD}"): (201, {}),
            ("GET", "/pulls/7"): (200, {"head": {"sha": pr_head}}),
            ("GET", "/labels/deploy%3Aauto"): (200, {}),
            ("POST", "/issues/7/labels"): (200, [{"name": "deploy:auto"}]),
        })

    def test_status_is_written_and_labels_follow_when_head_unchanged(self):
        api = self.api(HEAD)
        now = adm.publish({"tier": "auto", "complete": True}, repo="o/r", pr="7", head_sha=HEAD, token="t",
                          api_url="https://api", target_url="https://run", call=api)
        self.assertEqual(now, ["deploy:auto"])
        self.assertEqual(api.calls[0], ("POST", f"/statuses/{HEAD}",
                                        {"state": "success", "context": "admission", "description": "auto",
                                         "target_url": "https://run"}))

    def test_labels_untouched_when_head_moved(self):
        api = self.api("b" * 40)
        now = adm.publish({"tier": "auto", "complete": True}, repo="o/r", pr="7", head_sha=HEAD, token="t",
                          api_url="https://api", call=api)
        self.assertIsNone(now)
        self.assertEqual([c[0:2] for c in api.calls], [("POST", f"/statuses/{HEAD}"), ("GET", "/pulls/7")])

    def test_status_for(self):
        self.assertEqual(adm.status_for({"tier": "auto", "complete": True}), ("success", "auto"))
        self.assertEqual(adm.status_for({"tier": "manual", "complete": True}), ("success", "manual"))
        self.assertEqual(adm.status_for({"tier": "manual", "complete": True, "weakens_tests": True}),
                         ("failure", "manual weakens-tests"))
        self.assertEqual(adm.status_for({"tier": "manual", "complete": False}), ("failure", "manual incomplete"))
        self.assertEqual(adm.status_for(None), ("failure", "manual incomplete"))

    def test_status_failure_raises(self):
        api = FakeApi({("POST", f"/statuses/{HEAD}"): (403, {"message": "no"})})
        with self.assertRaises(adm.AdmissionError):
            adm.publish({"tier": "auto", "complete": True}, repo="o/r", pr="7", head_sha=HEAD, token="t",
                        api_url="https://api", call=api)


class Round2Test(RepoCase):
    def test_pyproject_coverage_value_change_is_manual(self):
        self.repo.write("pyproject.toml", "[project]\nname = 'x'\n\n[tool.coverage.run]\nsource = ['src']\n")
        base = self.repo.commit("pyproject")
        self.repo.write("pyproject.toml", "[project]\nname = 'x'\n\n[tool.coverage.run]\nsource = ['src/core']\n")
        result, _ = self.judge(base=base)
        self.assertIn("改了测试运行器配置：pyproject.toml", "\n".join(result["reasons"]))

    def test_pyproject_prefixed_tool_tables_are_runner_config(self):
        self.repo.write("pyproject.toml", "[project]\nname = 'x'\n\n[tool.pytest_env]\nAPP_MODE = 'test'\n")
        base = self.repo.commit("pyproject")
        self.repo.write("pyproject.toml", "[project]\nname = 'x'\n\n[tool.pytest_env]\nAPP_MODE = 'prod'\n")
        result, _ = self.judge(base=base)
        self.assertIn("改了测试运行器配置：pyproject.toml", "\n".join(result["reasons"]))
        # tomllib 侧单独也认前缀键（节标题写成别的样子、原文比较漏掉时兜底）
        self.assertNotEqual(adm.pyproject_runner_part("[tool]\ncoverage_conditional_plugin = {a = 1}\n"),
                            adm.pyproject_runner_part("[tool]\ncoverage_conditional_plugin = {a = 2}\n"))

    def test_unparsable_pyproject_is_manual(self):
        self.repo.write("pyproject.toml", "[project]\nname = 'x'\n")
        base = self.repo.commit("pyproject")
        self.repo.write("pyproject.toml", "[project\nname = 'x'\n")
        result, _ = self.judge(base=base)
        self.assertIn("改了测试运行器配置：pyproject.toml", "\n".join(result["reasons"]))

    def test_other_pytest_config_names(self):
        for name in (".pytest.ini", "pytest.toml", ".pytest.toml"):
            with self.subTest(name=name):
                self.repo.write(name, "[pytest]\nminversion = 8\n")
                result, _ = self.judge()
                self.assertIn(f"改了测试运行器配置：{name}", "\n".join(result["reasons"]))
                self.repo.rm(name)
        self.repo.write("pytest.toml", "[pytest]\naddopts = ['-k', 'not slow']\n")
        result, _ = self.judge()
        self.assertEqual(self.kinds(result), ["skip_added"])

    def test_vite_config_with_test_block(self):
        self.repo.write("vite.config.ts", "export default { plugins: [], test: { environment: 'node' } }\n")
        base = self.repo.commit("vite")
        self.repo.write("vite.config.ts", "export default { plugins: [], test: { environment: 'jsdom' } }\n")
        result, _ = self.judge(base=base)
        self.assertIn("改了测试运行器配置：vite.config.ts", "\n".join(result["reasons"]))

    def test_vite_config_without_test_block_is_not_runner_config(self):
        self.repo.write("vite.config.ts", "export default { plugins: [] }\n")
        base = self.repo.commit("vite")
        self.repo.write("vite.config.ts", "export default { plugins: [react()] }\n")
        result, _ = self.judge(base=base)
        self.assertEqual(result["tier"], "auto")

    def test_renamed_test_case_is_manual_not_weakening(self):
        self.repo.write("tests/test_math.py", PY_TEST.replace("def test_sub", "def test_subtract"))
        result, rc = self.judge()
        self.assertEqual((result["weakening"], result["tier"], rc), ([], "manual", 0))
        self.assertIn("已有测试用例改名或消失：tests/test_math.py（test_sub）", "\n".join(result["reasons"]))

    def test_renamed_js_case_is_manual(self):
        self.repo.write("web/a.test.ts", "test('adds', () => { expect(1).toBe(1) })\n")
        base = self.repo.commit("js")
        self.repo.write("web/a.test.ts", "test('sums', () => { expect(1).toBe(1) })\n")
        result, _ = self.judge(base=base)
        self.assertEqual(result["weakening"], [])
        self.assertIn("web/a.test.ts（adds）", "\n".join(result["reasons"]))

    def test_test_names(self):
        names = adm.test_names("def test_a():\n    pass\nfunc TestB(t *testing.T) {}\nit(\"c d\", f)\nspecify('e', f)\n")
        self.assertEqual(sorted(names), ["TestB", "c d", "e", "test_a"])


# ---------------------------------------------------------------- 二审：目标分支、读不到的对象、先摘 auto、base 前进

class BaseRefTest(RepoCase):
    def test_non_default_base_branch_is_manual(self):
        self.repo.write("README.md", "v2\n")
        head = self.repo.commit("head")
        result, rc = adm.analyze(self.base, head, GOOD_BODY, cwd=str(self.repo.path), base_ref="release",
                                 default_branch="main")
        self.assertEqual((result["tier"], rc, result["base_ref"]), ("manual", 0, "release"))
        self.assertIn("不是默认分支（main）", result["reasons"][0])
        result, _ = adm.analyze(self.base, head, GOOD_BODY, cwd=str(self.repo.path), base_ref=None, default_branch="main")
        self.assertEqual(result["tier"], "manual")
        result, _ = adm.analyze(self.base, head, GOOD_BODY, cwd=str(self.repo.path), base_ref="main", default_branch="main")
        self.assertEqual(result["tier"], "auto")

    def test_cli_runs_outside_actions_with_repo_dir(self):
        self.repo.write("README.md", "v2\n")
        head = self.repo.commit("head")
        body = self.tmp / "body.md"
        body.write_text(GOOD_BODY)
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith(("GITHUB_", "PR_", "BASE_", "DEFAULT_"))}
        args = [sys.executable, "-I", str(SCRIPT), "analyze", "--repo-dir", str(self.repo.path), "--base", self.base,
                "--head", head, "--pr-body-file", str(body)]
        p = subprocess.run(args + ["--base-ref", "main", "--default-branch", "main"], cwd=self.tmp, capture_output=True,
                           text=True, env=clean_env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["tier"], "auto")
        p = subprocess.run(args + ["--base-ref", "dev", "--default-branch", "main"], cwd=self.tmp, capture_output=True,
                           text=True, env=clean_env)
        self.assertEqual(json.loads(p.stdout)["tier"], "manual")


class MissingObjectTest(RepoCase):
    def test_missing_blob_is_incomplete_not_absent(self):
        self.repo.write("tests/test_math.py", PY_TEST.replace("    assert 2 + 2 == 4\n", ""))
        head = self.repo.commit("head")
        blob = self.repo.run("rev-parse", f"{self.base}:tests/test_math.py")
        (self.repo.path / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
        with self.assertRaises(adm.AdmissionError):
            adm.read_file(self.base, "tests/test_math.py", cwd=str(self.repo.path))
        self.assertIsNone(adm.read_file(self.base, "no/such/file.py", cwd=str(self.repo.path)))
        result, rc = adm.analyze(self.base, head, GOOD_BODY, cwd=str(self.repo.path), **MAIN)
        self.assertEqual((result["tier"], result["complete"], rc), ("manual", False, 2))

    def test_odd_paths_read_literally(self):
        self.repo.write("tests/a*b [x].py", "x = 1\n")
        rev = self.repo.commit("odd")
        self.assertEqual(adm.read_file(rev, "tests/a*b [x].py", cwd=str(self.repo.path)), "x = 1\n")
        self.assertIsNone(adm.read_file(rev, "tests/a*b", cwd=str(self.repo.path)))
        self.assertIsNone(adm.read_file(rev, "tests", cwd=str(self.repo.path)))


class PublishStripTest(unittest.TestCase):
    def test_manual_strips_auto_before_status(self):
        api = FakeApi({
            ("DELETE", "/issues/7/labels/deploy%3Aauto"): (200, []),
            ("POST", f"/statuses/{HEAD}"): (500, None),
        })
        with self.assertRaises(adm.AdmissionError):
            adm.publish({"tier": "manual", "complete": True}, repo="o/r", pr="7", head_sha=HEAD, token="t",
                        api_url="https://api", call=api)
        self.assertEqual([c[0:2] for c in api.calls], [("DELETE", "/issues/7/labels/deploy%3Aauto"),
                                                       ("POST", f"/statuses/{HEAD}")])

    def test_missing_result_strips_auto_and_writes_failure(self):
        api = FakeApi({
            ("DELETE", "/issues/7/labels/deploy%3Aauto"): (404, None),
            ("POST", f"/statuses/{HEAD}"): (201, {}),
            ("GET", "/pulls/7"): (200, {"head": {"sha": "b" * 40}}),
        })
        self.assertIsNone(adm.publish(None, repo="o/r", pr="7", head_sha=HEAD, token="t", api_url="https://api", call=api))
        self.assertEqual(api.calls[0][0:2], ("DELETE", "/issues/7/labels/deploy%3Aauto"))
        self.assertEqual(api.calls[1][2]["state"], "failure")

    def test_failed_strip_stops_everything(self):
        api = FakeApi({("DELETE", "/issues/7/labels/deploy%3Aauto"): (403, {"message": "no"})})
        with self.assertRaises(adm.AdmissionError):
            adm.publish({"tier": "manual", "complete": True, "weakens_tests": True}, repo="o/r", pr="7", head_sha=HEAD,
                        token="t", api_url="https://api", call=api)
        self.assertEqual(len(api.calls), 1)


class BaseAdvancedTest(RepoCase):
    def test_changes_on_advanced_base_are_not_blamed_on_pr(self):
        # PR 从 base 分出去只改 README；主干之后删了一个测试文件。按 merge-base 算，PR 的净改动只有 README。
        self.repo.run("checkout", "-q", "-b", "feature")
        self.repo.write("README.md", "pr change\n")
        head = self.repo.commit("pr")
        self.repo.run("checkout", "-q", "main")
        self.repo.rm("tests/test_math.py")
        main_tip = self.repo.commit("main moved on")
        result, rc = adm.analyze(main_tip, head, GOOD_BODY, cwd=str(self.repo.path), **MAIN)
        self.assertEqual((result["weakening"], result["tier"], rc, result["changed_files"]), ([], "auto", 0, 1))
        self.assertEqual(result["merge_base"], self.base)


# ---------------------------------------------------------------- 复审：子目录里跑、默认分支名必给

class RepoDirTest(RepoCase):
    def test_running_from_subdirectory_still_reads_files(self):
        self.repo.write("tests/test_math.py", PY_TEST.replace("    assert 2 + 2 == 4\n", ""))
        head = self.repo.commit("head")
        sub = self.repo.path / "src"
        self.assertEqual(adm.read_file(self.base, "src/app.py", cwd=str(sub)), "TIMEOUT = 30\n")
        result, rc = adm.analyze(self.base, head, GOOD_BODY, cwd=str(sub), **MAIN)
        self.assertEqual((result["tier"], rc), ("manual", 1))
        self.assertEqual(self.kinds(result), ["test_modified_assertion_removed"])
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith(("GITHUB_", "PR_", "BASE_", "DEFAULT_"))}
        p = subprocess.run([sys.executable, "-I", str(SCRIPT), "analyze", "--repo-dir", str(sub), "--base", self.base,
                            "--head", head, "--base-ref", "main", "--default-branch", "main"],
                           cwd=self.tmp, capture_output=True, text=True, env={**clean_env, "PR_BODY": GOOD_BODY})
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertTrue(json.loads(p.stdout)["weakens_tests"])


class DefaultBranchRequiredTest(RepoCase):
    def test_missing_default_branch_is_incomplete(self):
        self.repo.write("README.md", "v2\n")
        head = self.repo.commit("head")
        for default in (None, ""):
            with self.subTest(default=default):
                result, rc = adm.analyze(self.base, head, GOOD_BODY, cwd=str(self.repo.path), base_ref="main",
                                         default_branch=default)
                self.assertEqual((result["tier"], result["complete"], rc), ("manual", False, 2))
                self.assertIn("没给默认分支名", result["reasons"][0])

    def test_cli_without_default_branch_exits_2(self):
        self.repo.write("README.md", "v2\n")
        head = self.repo.commit("head")
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith(("GITHUB_", "PR_", "BASE_", "DEFAULT_"))}
        p = subprocess.run([sys.executable, "-I", str(SCRIPT), "analyze", "--repo-dir", str(self.repo.path),
                            "--base", self.base, "--head", head, "--base-ref", "main"],
                           cwd=self.tmp, capture_output=True, text=True,
                           env={**clean_env, "PR_BODY": GOOD_BODY, "DEFAULT_BRANCH": ""})
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertFalse(json.loads(p.stdout)["complete"])


if __name__ == "__main__":
    unittest.main()
