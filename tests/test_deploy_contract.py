"""deploy_contract.py（deploy-contract.yml 的判断逻辑）的测试。只用标准库：python3 -m unittest discover -s tests（在仓根）。

假实现在 tests/deploy_contract_fakes/：compliant.py 合规，bad_*.py 各违反契约的一条（文件里的 RULE 是它该被判红的规则，
GROUP 是能暴露它的测试组）。这里证明：合规的全绿，不合规的每一个都红、而且红在它违反的那条规则上。"""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github" / "scripts" / "deploy_contract.py"
FAKES = ROOT / "tests" / "deploy_contract_fakes"
COMPLIANT = FAKES / "compliant.py"
WORKFLOWS = ROOT / ".github" / "workflows"

_spec = importlib.util.spec_from_file_location("deploy_contract", SCRIPT)
dc = importlib.util.module_from_spec(_spec)
sys.modules["deploy_contract"] = dc
_spec.loader.exec_module(dc)

SHA_A = "a" * 40
SHA_B = "b" * 40

# 一份各字段都合规的输出（plan 通过），下面的用例在它上面改一处
VALID = {
    "contract": "deploy/v1", "repo": "md5labs/example", "op": "plan", "ok": True, "live_sha": SHA_A,
    "target_sha": SHA_B, "touched": False, "phase": None,
    "checks": [{"name": "descendant", "ok": True, "detail": ""}],
    "lock": {"held": False, "holder": None, "since": None}, "record": None,
}


def valid(**changes) -> dict:
    obj = copy.deepcopy(VALID)
    obj.update(changes)
    return obj


def line(obj: dict) -> bytes:
    return ("人看的输出\n" + json.dumps(obj, ensure_ascii=False) + "\n").encode()


def bad_fakes() -> list:
    return sorted(FAKES.glob("bad_*.py"))


def meta(path: Path) -> tuple:
    text = path.read_text(encoding="utf-8")
    rule = re.search(r'^RULE = "([a-z-]+)"$', text, re.M)
    group = re.search(r'^GROUP = "([a-z_]+)"$', text, re.M)
    assert rule and group, f"{path.name} 没写 RULE / GROUP"
    return rule.group(1), group.group(1)


class LastLineTest(unittest.TestCase):
    def test_last_line_is_parsed_and_earlier_lines_ignored(self):
        obj, err = dc.parse_last_line(line(VALID))
        self.assertEqual(err, "")
        self.assertEqual(obj, VALID)

    def test_trailing_newlines_do_not_count_as_a_line(self):
        obj, _ = dc.parse_last_line(json.dumps(VALID).encode() + b"\n\n")
        self.assertEqual(obj, VALID)

    def test_unreadable_output_is_rejected(self):
        cases = {
            "空输出": b"",
            "只有人话": "部署完成\n".encode(),
            "JSON 后面还有一行": line(VALID) + b"done.\n",
            "缩进的多行 JSON": json.dumps(VALID, indent=2).encode(),
            "数组": b"[1, 2]\n",
            "字符串": b'"ok"\n',
            "不是 UTF-8": b'{"ok": true}\xff\n',
            "NaN": b'{"ok": NaN}\n',
            "同名键出现两次": b'{"ok": true, "ok": false}\n',
            "半截 JSON": b'{"contract": "deploy/v1", "ok": tr',
        }
        for name, stdout in cases.items():
            with self.subTest(name):
                obj, err = dc.parse_last_line(stdout)
                self.assertIsNone(obj)
                self.assertTrue(err)


class ShapeTest(unittest.TestCase):
    def test_valid_output_has_no_problems(self):
        self.assertEqual(dc.shape_problems(VALID), [])
        held = valid(lock={"held": True, "holder": "runner-1", "since": "2026-12-17T08:00:00Z"},
                     record={"sha": SHA_A, "result": "deployed", "at": "2026-12-16T01:02:03Z"})
        self.assertEqual(dc.shape_problems(held), [])
        unknown = valid(ok=None, live_sha=None, checks=[{"name": "read_production", "ok": None, "detail": "超时"}],
                        lock={"held": None, "holder": None, "since": None})
        self.assertEqual(dc.shape_problems(unknown), [])

    def test_every_common_field_is_required(self):
        for key in VALID:
            with self.subTest(key):
                obj = valid()
                del obj[key]
                self.assertTrue(any(key in p for p in dc.shape_problems(obj)))

    def test_wrong_types_and_values_are_reported(self):
        cases = {
            "contract 版本不对": valid(contract="deploy/v2"),
            "repo 不是 owner/name": valid(repo="lobstaff-app"),
            "op 不在五个子命令里": valid(op="rollback"),
            "ok 是字符串": valid(ok="true"),
            "ok 是数字": valid(ok=1),
            "live_sha 是短 sha": valid(live_sha="abc1234"),
            "live_sha 是 unknown": valid(live_sha="unknown"),
            "live_sha 是空串": valid(live_sha=""),
            "live_sha 大写": valid(live_sha="A" * 40),
            "target_sha 是分支名": valid(target_sha="main"),
            "touched 是字符串": valid(touched="no"),
            "phase 是空串": valid(phase=""),
            "phase 是数字": valid(phase=3),
            "checks 是对象": valid(checks={"descendant": True}),
            "checks 的项不是对象": valid(checks=["descendant"]),
            "check 缺 detail": valid(checks=[{"name": "descendant", "ok": True}]),
            "check 的 ok 是字符串": valid(checks=[{"name": "descendant", "ok": "yes", "detail": ""}]),
            "check 的 name 带空格": valid(checks=[{"name": "is descendant", "ok": True, "detail": ""}]),
            "check 的 detail 不是字符串": valid(checks=[{"name": "descendant", "ok": True, "detail": None}]),
            "lock 是 null": valid(lock=None),
            "lock 缺 since": valid(lock={"held": False, "holder": None}),
            "lock.held 是字符串": valid(lock={"held": "no", "holder": None, "since": None}),
            "占着锁却没写谁占的": valid(lock={"held": True, "holder": None, "since": "2026-12-17T08:00:00Z"}),
            "占着锁却没写从何时起": valid(lock={"held": True, "holder": "runner-1", "since": None}),
            "没占锁却有持有人": valid(lock={"held": False, "holder": "runner-1", "since": None}),
            "since 不是 UTC 时间": valid(lock={"held": True, "holder": "runner-1", "since": "昨天"}),
            "record 是字符串": valid(record="deploys.log:12"),
            "record 的 result 不认识": valid(record={"sha": SHA_A, "result": "rolled-back", "at": "2026-12-16T01:02:03Z"}),
            "record 的 sha 是短 sha": valid(record={"sha": "abc1234", "result": "deployed", "at": "2026-12-16T01:02:03Z"}),
            "record 缺 at": valid(record={"sha": SHA_A, "result": "deployed"}),
        }
        for name, obj in cases.items():
            with self.subTest(name):
                self.assertTrue(dc.shape_problems(obj), name)


class ConsistencyTest(unittest.TestCase):
    """退出码、ok、touched、checks 之间的对应。"""

    REFUSED = [{"name": "migrations", "ok": False, "detail": "migrations/0001.sql"}]
    UNKNOWN = [{"name": "read_production", "ok": None, "detail": "超时"}]

    def rules(self, obj: dict, exit_code: int) -> set:
        self.assertEqual(dc.shape_problems(obj), [], "用例本身的形状要合规")
        return {rule for rule, _ in dc.consistency_problems(obj, exit_code)}

    def test_consistent_combinations(self):
        record = {"sha": SHA_B, "result": "deployed", "at": "2026-12-16T01:02:03Z"}
        cases = [
            (valid(), 0),
            (valid(op="deploy", touched=True, live_sha=SHA_B, phase="done", record=record), 0),
            (valid(ok=False, checks=self.REFUSED), 10),
            (valid(op="deploy", ok=False, phase="precheck", checks=self.REFUSED), 10),
            (valid(op="deploy", ok=False, touched=True, phase="switch", checks=self.REFUSED), 20),
            (valid(ok=None, live_sha=None, checks=self.UNKNOWN), 30),
            (valid(op="deploy", ok=None, touched=None, phase="switch", checks=self.UNKNOWN), 30),
            (valid(op="deploy", ok=None, touched=True, phase="switch", checks=self.UNKNOWN), 30),
            (valid(op=None, ok=False, live_sha=None, target_sha=None,
                   checks=[{"name": "usage", "ok": False, "detail": "缺子命令"}]), 2),
        ]
        for obj, code in cases:
            with self.subTest(op=obj["op"], code=code):
                self.assertEqual(self.rules(obj, code), set())

    def test_inconsistent_combinations(self):
        cases = {
            "退出码不在契约里": (valid(), 1, "exit-code"),
            "退出码是 137": (valid(), 137, "exit-code"),
            "ok=false 却退出 0": (valid(ok=False, checks=self.REFUSED), 0, "exit-ok-touched"),
            "ok=true 却退出 10": (valid(), 10, "exit-ok-touched"),
            "未知却 ok=false": (valid(ok=False, checks=self.REFUSED), 30, "exit-ok-touched"),
            "未知却退出 10": (valid(ok=None, checks=self.UNKNOWN), 10, "exit-ok-touched"),
            "拒绝却 touched=true": (valid(op="deploy", ok=False, touched=True, phase="x", checks=self.REFUSED), 10,
                                "exit-ok-touched"),
            "失败却 touched=false": (valid(op="deploy", ok=False, phase="x", checks=self.REFUSED), 20, "exit-ok-touched"),
            "只读子命令退出 20": (valid(ok=False, touched=True, checks=self.REFUSED), 20, "exit-ok-touched"),
            "只读子命令 touched=true": (valid(touched=True), 0, "exit-ok-touched"),
            "只读子命令未知时 touched=null": (valid(ok=None, touched=None, checks=self.UNKNOWN), 30, "exit-ok-touched"),
            "部署成功却 touched=false": (valid(op="deploy", phase="done"), 0, "exit-ok-touched"),
            "touched=null 却不是未知": (valid(op="deploy", touched=None, phase="done"), 0, "exit-ok-touched"),
            "op 为 null 却不是用法错": (valid(op=None), 0, "exit-ok-touched"),
            "ok=true 却有检查没过": (valid(checks=self.REFUSED), 0, "checks"),
            "ok=true 却有检查未知": (valid(checks=self.UNKNOWN), 0, "checks"),
            "ok=false 却没有哪项检查是 false": (valid(ok=False), 10, "checks"),
            "ok=false 却有检查未知": (valid(ok=False, checks=self.REFUSED + self.UNKNOWN), 10, "checks"),
            "未知却没有哪项检查是 null": (valid(ok=None), 30, "checks"),
        }
        for name, (obj, code, rule) in cases.items():
            with self.subTest(name):
                self.assertIn(rule, self.rules(obj, code))


class JudgeTest(unittest.TestCase):
    """调用方判读：认不出的一律是 unknown，不当成正常值。"""

    def test_consistent_results_map_to_their_exit_code(self):
        refused = valid(ok=False, checks=ConsistencyTest.REFUSED)
        unknown = valid(ok=None, live_sha=None, checks=ConsistencyTest.UNKNOWN)
        failed = valid(op="deploy", ok=False, touched=True, phase="switch", checks=ConsistencyTest.REFUSED)
        usage = valid(op=None, ok=False, live_sha=None, target_sha=None,
                      checks=[{"name": "usage", "ok": False, "detail": ""}])
        for want, obj, code in [("ok", VALID, 0), ("refused", refused, 10), ("failed", failed, 20),
                                ("unknown", unknown, 30), ("usage", usage, 2)]:
            with self.subTest(want):
                self.assertEqual(dc.judge(code, line(obj))[0], want)

    def test_anything_unrecognised_is_unknown(self):
        cases = {
            "超时被杀": (None, line(VALID), True),
            "被信号杀掉": (-9, line(VALID), False),
            "退出 1": (1, line(VALID), False),
            "退出 127（命令不存在）": (127, b"", False),
            "退出 0 但没有输出": (0, b"", False),
            "退出 0 但输出是乱码": (0, b"\x00\xff\xfe garbage\n", False),
            "退出 0 但最后一行是人话": (0, "部署完成\n".encode(), False),
            "退出 0 但缺字段": (0, b'{"contract": "deploy/v1", "ok": true}\n', False),
            "退出 0 但 ok=false": (0, line(valid(ok=False, checks=ConsistencyTest.REFUSED)), False),
            "退出 10 但 ok=true": (10, line(VALID), False),
            "退出 0 但 live_sha 是 unknown": (0, line(valid(live_sha="unknown")), False),
        }
        for name, (code, stdout, timed_out) in cases.items():
            with self.subTest(name):
                verdict, problems = dc.judge(code, stdout, timed_out)
                self.assertEqual(verdict, "unknown")
                self.assertTrue(problems)


class FixtureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.fx = dc.Fixture(Path(cls.tmp.name) / "fixture", "db/migrations/0001_x.sql")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def git(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(self.fx.repo), *args], capture_output=True, text=True, check=False)

    def is_ancestor(self, older: str, newer: str) -> bool:
        return self.git("merge-base", "--is-ancestor", older, newer).returncode == 0

    def test_commit_graph(self):
        fx = self.fx
        self.assertEqual(len({fx.A, fx.L, fx.D, fx.M, fx.S, fx.F}), 6)
        self.assertTrue(self.is_ancestor(fx.A, fx.L))
        self.assertTrue(self.is_ancestor(fx.L, fx.D))
        self.assertTrue(self.is_ancestor(fx.D, fx.M))
        self.assertFalse(self.is_ancestor(fx.L, fx.S), "S 在旁支上，不是线上的后代")
        self.assertTrue(self.is_ancestor(fx.L, fx.F), "F 是线上的后代")
        self.assertEqual(self.git("symbolic-ref", "--short", "refs/remotes/origin/HEAD").stdout.strip(), "origin/main")
        self.assertEqual(self.git("rev-parse", "origin/main").stdout.strip(), fx.M)
        for sha in (fx.A, fx.L, fx.D, fx.M):
            self.assertTrue(self.is_ancestor(sha, "origin/main"))
        for sha in (fx.S, fx.F):
            self.assertFalse(self.is_ancestor(sha, "origin/main"), "S、F 不在默认分支上")

    def test_only_m_adds_the_migration_file(self):
        fx = self.fx
        self.assertEqual(self.git("diff", "--name-only", fx.L, fx.D).stdout.split(), ["app.txt"])
        self.assertEqual(self.git("diff", "--name-only", fx.D, fx.M).stdout.split(), ["db/migrations/0001_x.sql"])

    def test_missing_sha_is_not_in_the_repo(self):
        self.assertRegex(self.fx.missing, r"^[0-9a-f]{40}$")
        self.assertNotEqual(self.git("cat-file", "-e", self.fx.missing + "^{commit}").returncode, 0)

    def test_migration_path_must_stay_inside_the_repo(self):
        for bad in ("/etc/passwd", "../x.sql", "", "a/../../x.sql"):
            with self.subTest(bad), tempfile.TemporaryDirectory() as tmp:
                with self.assertRaises(dc.SetupError):
                    dc.Fixture(Path(tmp) / "f", bad)


class FakesTest(unittest.TestCase):
    """合规的假实现全绿；bad_*.py 每个都红在它违反的那条规则上（各自的用例在文件末尾按文件生成）。"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.fx = dc.Fixture(Path(cls.tmp.name) / "fixture")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def check(self, fake: Path, groups=dc.GROUPS, deadline: float = 10) -> dc.Checker:
        checker = dc.Checker(fake, ROOT, deadline=deadline, groups=groups, fixture=self.fx)
        checker.run()
        return checker

    def test_compliant_fake_passes_every_group(self):
        checker = self.check(COMPLIANT)
        self.assertEqual([str(f) for f in checker.failures], [])
        self.assertGreater(len(checker.scenarios), 60)
        self.assertEqual(len(checker.calls), len(checker.scenarios))

    def test_each_group_runs_alone(self):
        seen = set()
        for group in dc.GROUPS:
            with self.subTest(group):
                checker = self.check(COMPLIANT, groups=(group,))
                self.assertEqual([str(f) for f in checker.failures], [])
                self.assertTrue(checker.scenarios)
                self.assertTrue(seen.isdisjoint(checker.scenarios), "场景名不能重")
                seen.update(checker.scenarios)

    def test_bad_fakes_cover_the_rules_that_matter(self):
        rules = {meta(p)[0] for p in bad_fakes()}
        self.assertGreaterEqual(rules, {
            "last-line-json", "fields", "exit-ok-touched", "untouched", "unknown-on-fault", "deadline",
            "descendant", "default-branch", "migrations", "lock", "deploy-effect", "deploy-failure", "no-rollback",
            "usage",
        })
        for path in bad_fakes():
            self.assertIn(meta(path)[1], dc.GROUPS)
            self.assertTrue(path.stat().st_mode & stat.S_IXUSR, f"{path.name} 要有可执行位")

    def test_refused_deploy_leaves_fake_production_byte_identical(self):
        # 拒绝的场景里，假生产前后逐字节相同才不报 untouched；这里反过来核「改了就一定报」
        checker = self.check(FAKES / "bad_refuse_but_touch.py", groups=("deploy",))
        touched = [f for f in checker.failures if f.rule == "untouched"]
        self.assertGreaterEqual(len(touched), 6, "六种拒绝（祖先、旁支、同版、非默认分支、迁移、锁）都该报")


def _bad_fake_case(path: Path):
    def test(self):
        rule, group = meta(path)
        # 没有自带超时的那个要等到期限才被杀，期限给短一点
        checker = self.check(path, groups=(group,), deadline=2 if rule == "deadline" else 10)
        rules = {f.rule for f in checker.failures}
        self.assertTrue(checker.failures, f"{path.name} 应该被判红")
        crashed = [c.scenario for c in checker.calls if b"Traceback" in c.stderr]
        self.assertEqual(crashed, [], f"{path.name} 是崩了，不是违反契约")
        self.assertIn(rule, rules, f"{path.name} 应该红在 {rule} 上，实际：{sorted(rules)}")
    test.__doc__ = path.name
    return test


for _path in bad_fakes():
    setattr(FakesTest, f"test_{_path.stem}_is_red", _bad_fake_case(_path))


class HarnessTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def script(self, name: str, body: str) -> Path:
        path = self.tmp / name
        path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        path.chmod(0o755)
        return path

    def test_snapshot_sees_content_new_files_and_removals(self):
        prod = self.tmp / "prod"
        (prod / "sub").mkdir(parents=True)
        (prod / "live_sha").write_text(SHA_A + "\n")
        before = dc.snapshot(prod)
        self.assertEqual(dc.snapshot(prod), before)
        os.utime(prod / "live_sha", (1, 1))
        self.assertEqual(dc.snapshot(prod), before, "只改时间戳不算改动")
        (prod / "live_sha").write_text(SHA_B + "\n")
        self.assertNotEqual(dc.snapshot(prod), before)
        (prod / "live_sha").write_text(SHA_A + "\n")
        (prod / "sub" / "new").write_text("")
        self.assertNotEqual(dc.snapshot(prod), before)
        (prod / "sub" / "new").unlink()
        (prod / "sub").rmdir()
        self.assertNotEqual(dc.snapshot(prod), before)

    def test_command_runs_without_the_callers_credentials(self):
        out = self.tmp / "env.txt"
        probe = self.script("probe", f'env > "{out}"\n')
        os.environ["DEPLOY_CONTRACT_TEST_SECRET"] = "s3cret"
        os.environ["SSH_AUTH_SOCK"] = "/tmp/agent.sock"
        self.addCleanup(os.environ.pop, "DEPLOY_CONTRACT_TEST_SECRET", None)
        self.addCleanup(os.environ.pop, "SSH_AUTH_SOCK", None)
        checker = dc.Checker(probe, self.tmp, deadline=10, groups=("status",))
        checker.run()
        env = dict(l.split("=", 1) for l in out.read_text().splitlines() if "=" in l)
        self.assertNotIn("DEPLOY_CONTRACT_TEST_SECRET", env)
        self.assertNotIn("SSH_AUTH_SOCK", env)
        self.assertNotEqual(env["HOME"], os.environ.get("HOME"))
        self.assertFalse(Path(env["HOME"]).exists(), "临时 HOME 跑完就删")
        self.assertEqual(env["PATH"], os.environ["PATH"])
        for key in ("DEPLOY_CONTRACT_PROD", "DEPLOY_CONTRACT_REPO", "DEPLOY_CONTRACT_DEADLINE_S"):
            self.assertIn(key, env)

    def test_hanging_command_is_killed_with_its_children(self):
        pidfile = self.tmp / "pid"
        hang = self.script("hang", f'sleep 300 &\necho $! > "{pidfile}"\nwait\n')
        started = time.monotonic()
        checker = dc.Checker(hang, self.tmp, deadline=1, groups=("status",))
        checker.run()
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual({f.rule for f in checker.failures}, {"deadline"})
        self.assertLessEqual(len(checker.scenarios), dc.MAX_DEADLINE_HITS, "连着超时就不再往下跑")
        pid = int(pidfile.read_text())
        time.sleep(0.2)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_garbage_output_from_the_command_is_red(self):
        garbage = self.script("garbage", "printf '\\377\\376 not json\\n'\nexit 0\n")
        checker = dc.Checker(garbage, self.tmp, deadline=10, groups=("status", "has_migrations"))
        checker.run()
        self.assertIn("last-line-json", {f.rule for f in checker.failures})


class CliTest(unittest.TestCase):
    def run_cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-I", str(SCRIPT), *args], cwd=ROOT, capture_output=True, text=True,
                              check=False)

    def test_run_exits_zero_for_the_compliant_fake(self):
        p = self.run_cli("run", "--command", "tests/deploy_contract_fakes/compliant.py", "--groups", "status verify",
                         "--op-timeout", "20")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("全部通过", p.stdout)

    def test_run_exits_one_and_names_the_rule_for_a_bad_fake(self):
        p = self.run_cli("run", "--command", "tests/deploy_contract_fakes/bad_no_migration_check.py", "--groups",
                         "plan,deploy", "--op-timeout", "20")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("[migrations]", p.stdout)

    def test_run_writes_a_job_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / "summary.md"
            p = subprocess.run(
                [sys.executable, "-I", str(SCRIPT), "run", "--command", str(FAKES / "bad_missing_field.py"),
                 "--groups", "status", "--op-timeout", "20", "--summary"],
                cwd=ROOT, capture_output=True, text=True, check=False,
                env={**os.environ, "GITHUB_STEP_SUMMARY": str(summary)})
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            self.assertIn("fields", summary.read_text(encoding="utf-8"))

    def test_run_setup_errors_exit_two(self):
        cases = {
            "命令不存在": ["--command", "tests/deploy_contract_fakes/nope.py"],
            "命令没有可执行位": ["--command", "README.md"],
            "不认识的测试组": ["--command", "tests/deploy_contract_fakes/compliant.py", "--groups", "status rollback"],
            "一个组都没选": ["--command", "tests/deploy_contract_fakes/compliant.py", "--groups", " "],
            "迁移路径跑出仓外": ["--command", "tests/deploy_contract_fakes/compliant.py", "--migration-path", "../x"],
            "期限不是正数": ["--command", "tests/deploy_contract_fakes/compliant.py", "--op-timeout", "0"],
        }
        for name, args in cases.items():
            with self.subTest(name):
                p = self.run_cli("run", *args)
                self.assertEqual(p.returncode, 2, p.stdout + p.stderr)

    def test_judge_reads_a_captured_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            good, junk = Path(tmp) / "good", Path(tmp) / "junk"
            good.write_bytes(line(VALID))
            junk.write_bytes(b"<html>502 Bad Gateway</html>\n")
            p = self.run_cli("judge", "--exit-code", "0", "--stdout-file", str(good))
            self.assertEqual((p.returncode, json.loads(p.stdout)["verdict"]), (0, "ok"))
            p = self.run_cli("judge", "--exit-code", "0", "--stdout-file", str(junk))
            self.assertEqual((p.returncode, json.loads(p.stdout)["verdict"]), (30, "unknown"))
            p = self.run_cli("judge", "--exit-code", "10", "--stdout-file", str(good))
            self.assertEqual((p.returncode, json.loads(p.stdout)["verdict"]), (30, "unknown"))
            p = self.run_cli("judge", "--exit-code", "0", "--stdout-file", str(Path(tmp) / "missing"))
            self.assertEqual((p.returncode, json.loads(p.stdout)["verdict"]), (30, "unknown"))


class WiringTest(unittest.TestCase):
    """可复用工作流和 self-check 的接线。"""

    def test_reusable_workflow_takes_command_and_working_directory(self):
        text = (WORKFLOWS / "deploy-contract.yml").read_text(encoding="utf-8")
        text = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
        self.assertIn("workflow_call:", text)
        for name in ("command:", "working-directory:", "runs-on:"):
            self.assertIn(name, text)
        self.assertIn("default: '\"ubuntu-latest\"'", text)
        self.assertRegex(text, r"(?m)^permissions:\n  contents: read$")
        self.assertNotRegex(text, r"(?m)^\s+[a-z-]+: write\b")
        uses = re.findall(r"uses:\s*(\S+)", text)
        self.assertTrue(uses)
        for ref in uses:
            self.assertRegex(ref, r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$", "第三方 action 要钉 40 位 SHA")
        self.assertEqual(text.count("persist-credentials: false"), text.count("actions/checkout@"))
        self.assertNotRegex(text, r"python3[^\n]*\$\{\{", "输入只经环境变量进脚本")

    def test_self_check_calls_the_workflow_with_the_compliant_fake(self):
        text = (WORKFLOWS / "self-check.yml").read_text(encoding="utf-8")
        self.assertIn("uses: ./.github/workflows/deploy-contract.yml", text)
        command = re.search(r"command:\s*(\S+)", text)
        self.assertIsNotNone(command)
        path = ROOT / command.group(1)
        self.assertEqual(path, COMPLIANT)
        self.assertTrue(path.stat().st_mode & stat.S_IXUSR)
        self.assertIn("test_deploy_contract", text, "self-check 要跑这份单元测试")


if __name__ == "__main__":
    unittest.main()
