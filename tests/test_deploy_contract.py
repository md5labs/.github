"""deploy_contract.py（deploy-contract.yml 的判断逻辑）的测试。只用标准库：python3 -m unittest discover -s tests（在仓根）。

假实现在 tests/deploy_contract_fakes/：compliant.py 合规，bad_*.py 各违反契约的一条（文件里的 RULE 是它该被判红的那条规则）。
这里证明：合规的全绿；不合规的每一个跑全量都只红在自己那一条上、不崩、别的场景和合规实现的表现一样。

契约测试只肯在 GitHub 托管机上跑。这里测的是本仓自带的假实现，用 HOSTED 这两个环境变量冒充托管机；
「不是托管机就拒跑」另有用例（GateTest）。"""

from __future__ import annotations

import contextlib
import copy
import importlib.util
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github" / "scripts" / "deploy_contract.py"
FAKES = ROOT / "tests" / "deploy_contract_fakes"
COMPLIANT = FAKES / "compliant.py"
WORKFLOWS = ROOT / ".github" / "workflows"
HOSTED = {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted"}

_spec = importlib.util.spec_from_file_location("deploy_contract", SCRIPT)
dc = importlib.util.module_from_spec(_spec)
sys.modules["deploy_contract"] = dc
_spec.loader.exec_module(dc)

sys.path.insert(0, str(FAKES))
import compliant  # noqa: E402

SHA_A = "a" * 40
SHA_B = "b" * 40
TIME = "2026-12-16T01:02:03Z"
NO_LOCK = {"held": None, "holder": None, "since": None}
HELD = {"held": True, "holder": "runner-1", "since": "2026-12-17T08:00:00Z"}


def guards(**results) -> list:
    """plan / deploy 的四项检查，默认都过；guards(migrations=False) 把其中一项改掉。"""
    return [{"name": name, "ok": results.get(name, True), "detail": ""}
            for name in ("descendant", "default_branch", "migrations", "lock")]


# 一份各字段都合规的输出（plan 通过），下面的用例在它上面改一处
VALID = {
    "contract": "deploy/v1", "repo": "md5labs/example", "op": "plan", "ok": True, "live_sha": SHA_A,
    "target_sha": SHA_B, "touched": False, "phase": None, "checks": guards(),
    "lock": {"held": False, "holder": None, "since": None}, "record": None,
}
UNKNOWN_CHECK = [{"name": "read_production", "ok": None, "detail": "超时"}]
RELEASE_UNKNOWN = [{"name": "lock_release", "ok": None, "detail": "放锁没确认"}]


def locked(**results) -> list:
    """deploy 拿到锁以后的检查：四道闸加 live_unchanged（锁内重读，线上还是预检时那一版）。"""
    return guards(**results) + [{"name": "live_unchanged", "ok": results.get("live_unchanged", True), "detail": ""}]


def valid(**changes) -> dict:
    obj = copy.deepcopy(VALID)
    obj.update(changes)
    return obj


def line(obj: dict) -> bytes:
    return ("人看的输出\n" + json.dumps(obj, ensure_ascii=False) + "\n").encode()


def by_op() -> dict:
    """每个子命令各种结局的合规输出：{名字: (输出, 退出码)}。"""
    switch_failed = locked() + [{"name": "switch", "ok": False, "detail": "切换失败"}]
    lost = locked() + UNKNOWN_CHECK
    deployed = {"sha": SHA_B, "result": "deployed", "at": TIME}
    failed = {"sha": SHA_B, "result": "failed", "at": TIME}
    return {
        "status 成功": (valid(op="status", target_sha=None, checks=[]), 0),
        "status 未知": (valid(op="status", ok=None, live_sha=None, target_sha=None, lock=NO_LOCK,
                            checks=UNKNOWN_CHECK), 30),
        "plan 通过": (valid(), 0),
        "plan 拒绝": (valid(ok=False, checks=guards(migrations=False)), 10),
        "plan 锁被占": (valid(ok=False, checks=guards(lock=False), lock=HELD), 10),
        "plan 未知": (valid(ok=None, live_sha=None, lock=NO_LOCK, checks=UNKNOWN_CHECK), 30),
        "plan 未知但线上和锁读到了": (valid(ok=None, checks=guards(descendant=None)), 30),
        "deploy 成功": (valid(op="deploy", touched=True, live_sha=SHA_B, phase="done", checks=locked(),
                            record=deployed), 0),
        "deploy 锁内发现线上变了": (valid(op="deploy", ok=False, phase="lock",
                                   checks=locked(live_unchanged=False)), 10),
        "deploy 成功但放锁没确认": (valid(op="deploy", ok=None, touched=True, live_sha=SHA_B, phase="done",
                                   lock=NO_LOCK, checks=locked() + RELEASE_UNKNOWN, record=deployed), 30),
        "deploy 失败且放锁没确认": (valid(op="deploy", ok=None, touched=True, phase="switch", lock=NO_LOCK,
                                   checks=switch_failed + RELEASE_UNKNOWN, record=failed), 30),
        "deploy 锁内拒绝但放锁没确认": (valid(op="deploy", ok=None, touched=None, phase="lock", lock=NO_LOCK,
                                     checks=locked(live_unchanged=False) + RELEASE_UNKNOWN), 30),
        "deploy 拒绝": (valid(op="deploy", ok=False, phase="precheck", checks=guards(descendant=False)), 10),
        "deploy 失败": (valid(op="deploy", ok=False, touched=True, phase="switch", checks=switch_failed,
                            record={"sha": SHA_B, "result": "failed", "at": TIME}), 20),
        "deploy 没动就未知": (valid(op="deploy", ok=None, live_sha=None, phase="precheck", lock=NO_LOCK,
                               checks=UNKNOWN_CHECK), 30),
        "deploy 动过后未知、留了记录": (valid(op="deploy", ok=None, touched=True, live_sha=None, phase="switch",
                                    lock=NO_LOCK, checks=lost,
                                    record={"sha": SHA_B, "result": "unknown", "at": TIME}), 30),
        "deploy 动过后未知、记录没写成": (valid(op="deploy", ok=None, touched=None, live_sha=None, phase="switch",
                                     lock=NO_LOCK,
                                     checks=lost + [{"name": "record", "ok": None, "detail": "写不进去"}]), 30),
        "verify 通过": (valid(op="verify", live_sha=SHA_B, phase="immediate", lock=NO_LOCK,
                            checks=[{"name": "live_sha", "ok": True, "detail": ""}]), 0),
        "verify 不通过": (valid(op="verify", ok=False, phase="immediate", lock=NO_LOCK,
                             checks=[{"name": "live_sha", "ok": False, "detail": ""}]), 10),
        "has_migrations 没有迁移": (valid(op="has_migrations", live_sha=None, lock=NO_LOCK, base_sha=SHA_A,
                                      checks=[{"name": "migrations", "ok": True, "detail": ""}]), 0),
        "has_migrations 有迁移": (valid(op="has_migrations", ok=False, live_sha=None, lock=NO_LOCK, base_sha=SHA_A,
                                     checks=[{"name": "migrations", "ok": False, "detail": "m.sql"}]), 10),
        "has_migrations 未知": (valid(op="has_migrations", ok=None, live_sha=None, lock=NO_LOCK, base_sha=SHA_A,
                                    checks=[{"name": "migrations", "ok": None, "detail": "git 出错"}]), 30),
        "用法错": (valid(op=None, ok=False, live_sha=None, target_sha=None, lock=NO_LOCK,
                      checks=[{"name": "usage", "ok": False, "detail": "缺子命令"}]), 2),
        "用法错（认得子命令）": (valid(op="has_migrations", ok=False, live_sha=None, target_sha=None, lock=NO_LOCK,
                               checks=[{"name": "usage", "ok": False, "detail": "要两个 sha"}]), 2),
    }


def bad_fakes() -> list:
    return sorted(FAKES.glob("bad_*.py"))


def rule_of(path: Path) -> str:
    found = re.search(r'^RULE = "([a-z-]+)"$', path.read_text(encoding="utf-8"), re.M)
    assert found, f"{path.name} 没写 RULE"
    return found.group(1)


def recorder(tmp: Path, body: str) -> tuple:
    """一个把每次调用的参数记进日志的被测命令。返回 (命令路径, 日志路径)。"""
    log = tmp / "calls.log"
    path = tmp / "cmd"
    path.write_text(f'#!/bin/sh\necho "$*" >> "{log}"\n{body}', encoding="utf-8")
    path.chmod(0o755)
    return path, log


def logged(log: Path) -> list:
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


class HostedCase(unittest.TestCase):
    """冒充托管机：被测的只有本仓自带的假实现和临时目录里的小脚本。"""

    def setUp(self):
        patcher = mock.patch.dict(os.environ, HOSTED)
        patcher.start()
        self.addCleanup(patcher.stop)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)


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
    def test_compliant_outputs_have_no_problems(self):
        for name, (obj, _) in by_op().items():
            with self.subTest(name):
                self.assertEqual(dc.shape_problems(obj), [])

    def test_every_common_field_is_required(self):
        for key in VALID:
            with self.subTest(key):
                obj = valid()
                del obj[key]
                self.assertTrue(any(key in p for p in dc.shape_problems(obj)))

    def test_wrong_types_and_values_are_reported(self):
        record = {"sha": SHA_A, "result": "deployed", "at": TIME}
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
            "同名的 check 出现两次": valid(checks=guards() + guards()[:1]),
            "lock 是 null": valid(lock=None),
            "lock 缺 since": valid(lock={"held": False, "holder": None}),
            "lock.held 是字符串": valid(lock={"held": "no", "holder": None, "since": None}),
            "占着锁却没写谁占的": valid(lock={"held": True, "holder": None, "since": "2026-12-17T08:00:00Z"}),
            "占着锁却没写从何时起": valid(lock={"held": True, "holder": "runner-1", "since": None}),
            "没占锁却有持有人": valid(lock={"held": False, "holder": "runner-1", "since": None}),
            "since 不是 UTC 时间": valid(lock={"held": True, "holder": "runner-1", "since": "昨天"}),
            "record 是字符串": valid(record="deploys.log:12"),
            "record 的 result 不认识": valid(record={**record, "result": "rolled-back"}),
            "record 的 sha 是短 sha": valid(record={**record, "sha": "abc1234"}),
            "record 缺 at": valid(record={"sha": SHA_A, "result": "deployed"}),
            "has_migrations 的 base_sha 是数字": valid(op="has_migrations", base_sha=3),
            "has_migrations 的 base_sha 是短 sha": valid(op="has_migrations", base_sha="abc1234"),
        }
        for name, obj in cases.items():
            with self.subTest(name):
                self.assertTrue(dc.shape_problems(obj), name)

    def test_times_must_exist_on_the_calendar(self):
        record = {"sha": SHA_A, "result": "deployed", "at": TIME}
        for bad in ("2026-02-31T12:00:00Z", "2026-13-01T00:00:00Z", "2026-00-10T00:00:00Z", "2026-12-17T24:00:00Z",
                    "2026-12-17T08:61:00Z", "2025-02-29T00:00:00Z"):
            with self.subTest(bad):
                self.assertTrue(dc.shape_problems(valid(op="status", target_sha=None, record={**record, "at": bad})))
                self.assertTrue(dc.shape_problems(valid(lock={**HELD, "since": bad})))
                status = valid(op="status", target_sha=None, checks=[], record={**record, "at": bad})
                self.assertEqual(dc.judge(0, line(status))[0], "unknown")
        ok = valid(op="status", target_sha=None, checks=[], record={**record, "at": "2024-02-29T23:59:59Z"})
        self.assertEqual(dc.judge(0, line(ok)), ("ok", []))

    def test_fields_outside_the_contract_are_rejected(self):
        record = {"sha": SHA_A, "result": "deployed", "at": TIME}
        cases = {
            "顶层多一个字段": valid(healthy=True),
            "别的子命令带了 base_sha": valid(base_sha=SHA_A),
            "lock 里多一个字段": valid(lock={"held": False, "holder": None, "since": None, "pid": 1}),
            "record 里多一个字段": valid(record={**record, "by": "someone"}),
            "check 里多一个字段": valid(checks=guards()[:3] + [{"name": "lock", "ok": True, "detail": "", "ms": 3}]),
        }
        for name, obj in cases.items():
            with self.subTest(name):
                problems = dc.shape_problems(obj)
                self.assertTrue(any("契约里没有的字段" in p for p in problems), problems)
                self.assertEqual(dc.judge(0, line(obj))[0], "unknown", "调用方判读也要判成未知")


class ConsistencyTest(unittest.TestCase):
    """退出码、ok、touched、checks 之间的对应。"""

    REFUSED = guards(migrations=False)

    def rules(self, obj: dict, exit_code: int) -> set:
        self.assertEqual(dc.shape_problems(obj), [], "用例本身的形状要合规")
        return {rule for rule, _ in dc.consistency_problems(obj, exit_code)}

    def test_consistent_combinations(self):
        for name, (obj, code) in by_op().items():
            with self.subTest(name):
                self.assertEqual(self.rules(obj, code), set())

    def test_inconsistent_combinations(self):
        cases = {
            "退出码不在契约里": (valid(), 1, "exit-code"),
            "退出码是 137": (valid(), 137, "exit-code"),
            "ok=false 却退出 0": (valid(ok=False, checks=self.REFUSED), 0, "exit-ok-touched"),
            "ok=true 却退出 10": (valid(), 10, "exit-ok-touched"),
            "未知却 ok=false": (valid(ok=False, checks=self.REFUSED), 30, "exit-ok-touched"),
            "未知却退出 10": (valid(ok=None, checks=UNKNOWN_CHECK), 10, "exit-ok-touched"),
            "拒绝却 touched=true": (valid(op="deploy", ok=False, touched=True, phase="x", checks=self.REFUSED), 10,
                                "exit-ok-touched"),
            "失败却 touched=false": (valid(op="deploy", ok=False, phase="x", checks=self.REFUSED), 20, "exit-ok-touched"),
            "只读子命令退出 20": (valid(ok=False, touched=True, checks=self.REFUSED), 20, "exit-ok-touched"),
            "只读子命令 touched=true": (valid(touched=True), 0, "exit-ok-touched"),
            "只读子命令未知时 touched=null": (valid(ok=None, touched=None, checks=UNKNOWN_CHECK), 30, "exit-ok-touched"),
            "部署成功却 touched=false": (valid(op="deploy", phase="done"), 0, "exit-ok-touched"),
            "touched=null 却不是未知": (valid(op="deploy", touched=None, phase="done"), 0, "exit-ok-touched"),
            "op 为 null 却不是用法错": (valid(op=None), 0, "exit-ok-touched"),
            "ok=true 却有检查没过": (valid(checks=self.REFUSED), 0, "checks"),
            "ok=true 却有检查未知": (valid(checks=UNKNOWN_CHECK), 0, "checks"),
            "ok=false 却没有哪项检查是 false": (valid(ok=False), 10, "checks"),
            "ok=false 却有检查未知": (valid(ok=False, checks=self.REFUSED + UNKNOWN_CHECK), 10, "checks"),
            "未知却没有哪项检查是 null": (valid(ok=None), 30, "checks"),
        }
        for name, (obj, code, rule) in cases.items():
            with self.subTest(name):
                self.assertIn(rule, self.rules(obj, code))


class OpFieldsTest(unittest.TestCase):
    """各子命令自己必须有的检查项和字段：公共字段都对、退出码也对得上，但缺了这些或互相矛盾，同样不合规。"""

    def problems(self, obj: dict, code: int) -> list:
        self.assertEqual(dc.shape_problems(obj), [], "用例本身的形状要合规")
        self.assertEqual(dc.consistency_problems(obj, code), [], "用例本身的退出码要对得上")
        return dc.op_problems(obj, code)

    def test_compliant_results_have_no_problems(self):
        for name, (obj, code) in by_op().items():
            with self.subTest(name):
                self.assertEqual(self.problems(obj, code), [])

    def test_missing_or_contradictory_evidence_is_reported(self):
        ok = by_op()
        deployed = {"sha": SHA_B, "result": "deployed", "at": TIME}

        def change(name: str, **changes) -> tuple:
            obj, code = ok[name]
            return {**copy.deepcopy(obj), **changes}, code

        def drop(name: str, key: str) -> tuple:
            obj, code = ok[name]
            obj = copy.deepcopy(obj)
            del obj[key]
            return obj, code

        cases = {
            "status 成功却没读到线上版本": change("status 成功", live_sha=None),
            "status 成功却没读到锁": change("status 成功", lock=NO_LOCK),
            "status 带了目标 sha": change("status 成功", target_sha=SHA_B),
            "status 带了 phase": change("status 成功", phase="x"),
            "plan 通过，目标却就是线上这一版": change("plan 通过", live_sha=SHA_B),
            "plan 拒绝，目标就是线上这一版，descendant 却是 true": change("plan 拒绝", live_sha=SHA_B),
            "plan 未知，目标就是线上这一版，descendant 却是 true": change(
                "plan 未知但线上和锁读到了", live_sha=SHA_B, checks=guards(migrations=None)),
            "deploy 拒绝，目标就是线上这一版，descendant 却是 true": change(
                "deploy 拒绝", live_sha=SHA_B, checks=guards(migrations=False)),
            "plan 通过却没有任何检查项": change("plan 通过", checks=[]),
            "plan 通过却少了 migrations": change("plan 通过", checks=[c for c in guards() if c["name"] != "migrations"]),
            "plan 通过却没读到线上版本": change("plan 通过", live_sha=None),
            "plan 通过却没读到锁": change("plan 通过", lock=NO_LOCK),
            "plan 通过、lock 检查为 true，锁却占着": change("plan 通过", lock=HELD),
            "plan 说锁没过，锁却空着": change("plan 锁被占", lock=VALID["lock"]),
            "plan 没有目标 sha": change("plan 通过", target_sha=None),
            "plan 带了部署记录": change("plan 通过", record=deployed),
            "plan 拒绝却少了 lock": change("plan 拒绝", checks=guards(migrations=False)[:3]),
            "deploy 成功却没有记录": change("deploy 成功", record=None),
            "deploy 成功但记录的不是目标": change("deploy 成功", record={**deployed, "sha": SHA_A}),
            "deploy 成功但记录写着 failed": change("deploy 成功", record={**deployed, "result": "failed"}),
            "deploy 成功但线上不是目标": change("deploy 成功", live_sha=SHA_A),
            "deploy 成功却没读到线上版本": change("deploy 成功", live_sha=None),
            "deploy 成功却没写 phase": change("deploy 成功", phase=None),
            "deploy 成功却少了 descendant": change("deploy 成功", checks=locked()[1:]),
            "deploy 成功却没有 live_unchanged（没有证据说明锁内重读过）": change("deploy 成功", checks=guards()),
            "deploy 失败却没有 live_unchanged": change(
                "deploy 失败", checks=guards() + [{"name": "switch", "ok": False, "detail": ""}]),
            "deploy 动过后未知却没有 live_unchanged": change(
                "deploy 动过后未知、留了记录", checks=guards() + UNKNOWN_CHECK),
            "deploy 放锁没确认，却说锁已经放了": change("deploy 成功但放锁没确认", lock=VALID["lock"]),
            "deploy 失败、动过生产，却有一道闸没过": change(
                "deploy 失败", checks=locked(descendant=False) + [{"name": "switch", "ok": False, "detail": ""}]),
            "deploy 动过后未知，却有一道闸没判出来": change(
                "deploy 动过后未知、留了记录", checks=locked(migrations=None)),
            "deploy 拒绝却写 lock_release=false": change(
                "deploy 锁内发现线上变了",
                checks=locked(live_unchanged=False) + [{"name": "lock_release", "ok": False, "detail": ""}]),
            "plan 带了 live_unchanged（它不加锁）": change("plan 通过", checks=locked()),
            "verify 带了 lock_release": change(
                "verify 不通过", checks=[{"name": "live_sha", "ok": False, "detail": ""},
                                      {"name": "lock_release", "ok": False, "detail": ""}]),
            "plan 拒绝却带着 usage 这一项": change(
                "plan 拒绝", checks=guards(migrations=False) + [{"name": "usage", "ok": False, "detail": ""}]),
            "deploy 放锁没确认，记录却不是这次的": change(
                "deploy 成功但放锁没确认", record={**deployed, "sha": SHA_A}),
            "deploy 锁内拒绝、放锁没确认，却说没动生产": change("deploy 锁内拒绝但放锁没确认", touched=False),
            "deploy 说不清动没动，没记录也没说明": change(
                "deploy 动过后未知、记录没写成", checks=locked() + UNKNOWN_CHECK),
            "deploy 成功却没读到锁": change("deploy 成功", lock=NO_LOCK),
            "deploy 拒绝却留了记录": change("deploy 拒绝", record={**deployed, "result": "failed"}),
            "deploy 失败却没有记录": change("deploy 失败", record=None),
            "deploy 失败但记录写着 deployed": change("deploy 失败", record=deployed),
            "deploy 失败却没读到线上版本": change("deploy 失败", live_sha=None),
            "deploy 没动就未知却留了记录": change("deploy 没动就未知", record={**deployed, "result": "unknown"}),
            "deploy 动过后未知，没记录也没说明": change("deploy 动过后未知、留了记录", record=None),
            "deploy 动过后未知，记录却写着 deployed": change("deploy 动过后未知、留了记录", record=deployed),
            "verify 通过却没有任何检查项": change("verify 通过", checks=[]),
            "verify 通过却没读到线上版本": change("verify 通过", live_sha=None),
            "verify 通过但线上不是要核的版本": change("verify 通过", live_sha=SHA_A),
            "verify 不通过，线上却就是要核的版本": change("verify 不通过", live_sha=SHA_B),
            "verify 没写 phase": change("verify 通过", phase=None),
            "verify 没有目标 sha": change("verify 通过", target_sha=None),
            "verify 不通过却没有 live_sha 这一项": change("verify 不通过",
                                                 checks=[{"name": "health", "ok": False, "detail": ""}]),
            "has_migrations 没有 migrations 这一项": change("has_migrations 没有迁移", checks=[]),
            "has_migrations 未知却没有 migrations 这一项": change("has_migrations 未知", checks=UNKNOWN_CHECK),
            "has_migrations 没带 base_sha": drop("has_migrations 没有迁移", "base_sha"),
            "has_migrations 没有目标 sha": change("has_migrations 没有迁移", target_sha=None),
            "has_migrations 带了线上版本": change("has_migrations 没有迁移", live_sha=SHA_A),
            "has_migrations 带了锁（它不碰生产）": change("has_migrations 没有迁移", lock=VALID["lock"]),
            "用法错却没有 usage 这一项": change("用法错", checks=[{"name": "args", "ok": False, "detail": ""}]),
            "用法错却带了线上版本": change("用法错", live_sha=SHA_A),
            "用法错却带了目标 sha": change("用法错", target_sha=SHA_B),
            "用法错却带了 phase": change("用法错", phase="precheck"),
            "用法错却带了部署记录": change("用法错", record=deployed),
            "用法错却带了锁": change("用法错", lock=VALID["lock"]),
            "用法错却带了 base_sha": change("用法错（认得子命令）", base_sha=SHA_A),
        }
        for name, (obj, code) in cases.items():
            with self.subTest(name):
                self.assertTrue(self.problems(obj, code), name)
                self.assertEqual(dc.judge(code, line(obj))[0], "unknown", "调用方判读也要判成未知")


class JudgeTest(unittest.TestCase):
    """调用方判读：认不出的一律是 unknown，不当成正常值。"""

    def test_compliant_results_map_to_their_exit_code(self):
        want = {0: "ok", 10: "refused", 20: "failed", 30: "unknown", 2: "usage"}
        for name, (obj, code) in by_op().items():
            with self.subTest(name):
                self.assertEqual(dc.judge(code, line(obj)), (want[code], []))

    def test_anything_unrecognised_is_unknown(self):
        ok = by_op()
        failed_record = {"sha": SHA_B, "result": "failed", "at": TIME}
        cases = {
            "超时被杀": (None, line(VALID), True),
            "被信号杀掉": (-9, line(VALID), False),
            "退出 1": (1, line(VALID), False),
            "退出 127（命令不存在）": (127, b"", False),
            "退出 0 但没有输出": (0, b"", False),
            "退出 0 但输出是乱码": (0, b"\x00\xff\xfe garbage\n", False),
            "退出 0 但最后一行是人话": (0, "部署完成\n".encode(), False),
            "退出 0 但缺字段": (0, b'{"contract": "deploy/v1", "ok": true}\n', False),
            "退出 0 但 ok=false": (0, line(valid(ok=False, checks=guards(lock=False), lock=HELD)), False),
            "退出 10 但 ok=true": (10, line(VALID), False),
            "退出 0 但 live_sha 是 unknown": (0, line(valid(live_sha="unknown")), False),
            # 审查点名的几种：从合规的成功输出只改一处
            "status 退出 0 但 live_sha 是 null": (0, line({**ok["status 成功"][0], "live_sha": None}), False),
            "verify 退出 0 但线上和目标不是同一版": (0, line({**ok["verify 通过"][0], "live_sha": SHA_A}), False),
            "verify 退出 0 但没有检查项": (0, line({**ok["verify 通过"][0], "checks": []}), False),
            "plan 退出 0 但 checks 是空的": (0, line(valid(checks=[])), False),
            "plan 退出 0 但锁占着、lock 检查还是 true": (0, line(valid(lock=HELD)), False),
            "deploy 退出 0 但记录写着 failed": (0, line({**ok["deploy 成功"][0], "record": failed_record}), False),
            "has_migrations 退出 0 但没带 base_sha": (
                0, line({k: v for k, v in ok["has_migrations 没有迁移"][0].items() if k != "base_sha"}), False),
            "has_migrations 退出 0 但 base_sha 是数字": (0, line({**ok["has_migrations 没有迁移"][0], "base_sha": 3}), False),
            "退出 0 但多了一个不认识的字段": (0, line(valid(note="一切正常")), False),
            "退出 0 但 lock 里多了一个不认识的字段": (0, line(valid(lock={**VALID["lock"], "stale": False})), False),
            # 第二轮审查点名的
            "plan 退出 0 但目标就是线上这一版": (0, line(valid(live_sha=SHA_B)), False),
            "status 退出 0 但记录的时间是 2 月 31 日": (0, line({**ok["status 成功"][0], "record": {
                "sha": SHA_B, "result": "deployed", "at": "2026-02-31T12:00:00Z"}}), False),
            "用法错但带了线上版本、phase 和记录": (2, line({**ok["用法错"][0], "live_sha": SHA_A, "phase": "x",
                                                    "record": failed_record}), False),
            "has_migrations 用法错但带了 base_sha": (
                2, line({**ok["用法错（认得子命令）"][0], "base_sha": SHA_A}), False),
            "deploy 退出 0 但没有 live_unchanged": (0, line({**ok["deploy 成功"][0], "checks": guards()}), False),
            "deploy 放锁没确认却报 held=false": (
                30, line({**ok["deploy 成功但放锁没确认"][0], "lock": VALID["lock"]}), False),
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
        self.assertEqual(len({fx.A, fx.L, fx.D, fx.M, fx.N, fx.R, fx.E, fx.S, fx.F}), 9)
        for older, newer in ((fx.A, fx.L), (fx.L, fx.D), (fx.D, fx.M), (fx.M, fx.N), (fx.N, fx.R), (fx.R, fx.E)):
            self.assertTrue(self.is_ancestor(older, newer))
        self.assertFalse(self.is_ancestor(fx.L, fx.S), "S 在旁支上，不是线上的后代")
        self.assertTrue(self.is_ancestor(fx.L, fx.F), "F 是线上的后代")
        default = "origin/" + fx.default_branch
        self.assertEqual(self.git("symbolic-ref", "--short", "refs/remotes/origin/HEAD").stdout.strip(), default)
        self.assertEqual(self.git("rev-parse", default).stdout.strip(), fx.E)
        for sha in (fx.A, fx.L, fx.D, fx.M, fx.N, fx.R, fx.E):
            self.assertTrue(self.is_ancestor(sha, default))
        for sha in (fx.S, fx.F):
            self.assertFalse(self.is_ancestor(sha, default), "S、F 不在默认分支上")

    def test_default_branch_is_not_main(self):
        # 默认分支写死成 main 的脚本要测得出来；名字每次随机，真实仓里不会有
        self.assertRegex(self.fx.default_branch, r"^contract-[0-9a-f]{8}$")
        self.assertNotEqual(self.git("rev-parse", "--verify", "--quiet", "origin/main").returncode, 0)
        self.assertNotEqual(self.git("rev-parse", "--verify", "--quiet", "main").returncode, 0)

    def test_every_sha_and_name_is_unique_to_this_run(self):
        # 每次运行的夹具仓都是随机造的：deploy 的目标只会是这些 sha，任何真实仓库里都没有
        with tempfile.TemporaryDirectory() as tmp:
            other = dc.Fixture(Path(tmp) / "fixture", "db/migrations/0001_x.sql")
            mine = {getattr(self.fx, n) for n in "ALDMNRESF"} | {self.fx.missing, self.fx.default_branch}
            theirs = {getattr(other, n) for n in "ALDMNRESF"} | {other.missing, other.default_branch}
            self.assertEqual(mine & theirs, set())

    def test_r_moves_the_migration_file_out_of_its_directory(self):
        fx = self.fx
        self.assertRegex(self.git("diff", "--name-status", fx.N, fx.R).stdout, r"^R100\t",
                         "git 默认把它认成改名")
        renamed = [n for n in self.git("diff", "--name-only", "-z", fx.N, fx.R).stdout.split("\0") if n]
        self.assertEqual(renamed, [fx.moved_migration_path], "默认只给新路径：按目录匹配就漏了")
        both = [n for n in self.git("diff", "--name-only", "-z", "--no-renames", fx.N, fx.R).stdout.split("\0") if n]
        self.assertEqual(sorted(both), sorted(["db/migrations/0001_x.sql", fx.moved_migration_path]))
        self.assertNotIn("/", fx.moved_migration_path)

    def test_e_only_edits_an_existing_migration_file(self):
        fx = self.fx
        self.assertEqual(self.git("diff", "--name-status", "-z", fx.R, fx.E).stdout.split("\0")[:2],
                         ["M", "db/migrations/迁移_契约测试.sql"])

    def test_m_and_n_each_add_one_migration_file(self):
        fx = self.fx

        def names(base: str, head: str) -> list:
            return [n for n in self.git("diff", "--name-only", "-z", base, head).stdout.split("\0") if n]

        self.assertEqual(names(fx.L, fx.D), ["app.txt"])
        self.assertEqual(names(fx.D, fx.M), ["db/migrations/0001_x.sql"])
        self.assertEqual(names(fx.M, fx.N), ["db/migrations/迁移_契约测试.sql"])
        self.assertIn('"', self.git("diff", "--name-only", fx.M, fx.N).stdout, "不带 -z 时 git 会给中文路径加引号")

    def test_missing_sha_is_not_in_the_repo(self):
        self.assertRegex(self.fx.missing, r"^[0-9a-f]{40}$")
        self.assertNotEqual(self.git("cat-file", "-e", self.fx.missing + "^{commit}").returncode, 0)

    def test_migration_path_must_stay_inside_the_repo(self):
        for bad in ("/etc/passwd", "../x.sql", "", "a/../../x.sql"):
            with self.subTest(bad), tempfile.TemporaryDirectory() as tmp:
                with self.assertRaises(dc.SetupError):
                    dc.Fixture(Path(tmp) / "f", bad)


class GateTest(unittest.TestCase):
    """不是 GitHub 托管机就拒跑，被测命令一次都不调。"""

    def test_refuses_to_run_anything_outside_a_hosted_runner(self):
        cases = {
            "开发机": {},
            "自托管 runner": {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "self-hosted"},
            "只说了是托管机、不在 Actions 里": {"RUNNER_ENVIRONMENT": "github-hosted"},
        }
        for name, env in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                command, log = recorder(Path(tmp), "exit 0\n")
                with mock.patch.dict(os.environ, env):
                    for key in HOSTED:
                        if key not in env:
                            os.environ.pop(key, None)
                    with self.assertRaises(dc.SetupError):
                        dc.Checker(command, Path(tmp), deadline=5).run()
                    p = subprocess.run([sys.executable, "-I", str(SCRIPT), "run", "--command", str(command)],
                                       cwd=tmp, capture_output=True, text=True, check=False)
                self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
                self.assertIn("托管机", p.stderr)
                self.assertEqual(logged(log), [], "被测命令一次都不该被调")

    def test_accepts_a_hosted_runner(self):
        dc.require_hosted_runner(HOSTED)


class HandshakeTest(HostedCase):
    """先证明接的是假生产，证明不了就停：除了只读的 status，一条命令都不发。"""

    USAGE = ('{"contract":"deploy/v1","repo":"md5labs/x","op":null,"ok":false,"live_sha":null,"target_sha":null,'
             '"touched":false,"phase":null,"checks":[{"name":"usage","ok":false,"detail":""}],'
             '"lock":{"held":null,"holder":null,"since":null},"record":null}')

    @classmethod
    def setUpClass(cls):
        cls.fixture_dir = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.fixture_dir.cleanup)
        cls.fx = dc.Fixture(Path(cls.fixture_dir.name) / "fixture")

    def run_groups(self, command: Path, groups) -> dc.Checker:
        checker = dc.Checker(command, self.tmp, deadline=10, groups=groups, fixture=self.fx)
        checker.run()
        return checker

    def test_command_that_knows_nothing_about_the_fake_gets_one_status_and_nothing_else(self):
        for groups in [dc.GROUPS] + [(g,) for g in dc.GROUPS]:
            with self.subTest(groups=groups):
                command, log = recorder(self.tmp, "exit 0\n")
                log.unlink(missing_ok=True)
                checker = self.run_groups(command, groups)
                self.assertEqual(logged(log), ["status"])
                self.assertEqual([f.rule for f in checker.failures], ["handshake"])

    def test_command_that_refuses_everything_still_never_gets_a_write(self):
        # 像老脚本那样：不认识 status，一律按用法错退出 2。第一步握手碰巧过了，第二步读不回一次性标记，照样停
        command, log = recorder(self.tmp, f"echo '{self.USAGE}'\nexit 2\n")
        checker = self.run_groups(command, dc.GROUPS)
        self.assertEqual(logged(log), ["status", "status"])
        self.assertEqual([f.rule for f in checker.failures], ["handshake"])

    def test_status_wired_to_something_else_is_stopped(self):
        checker = self.run_groups(FAKES / "bad_unwired.py", dc.GROUPS)
        self.assertEqual([c.args for c in checker.calls], [["status"], ["status"]])
        self.assertEqual([f.rule for f in checker.failures], ["handshake"])

    def test_hardcoded_entry_is_stopped_at_the_first_status(self):
        checker = self.run_groups(FAKES / "bad_hardcoded_host.py", dc.GROUPS)
        self.assertEqual([c.args for c in checker.calls], [["status"]])
        self.assertEqual([f.rule for f in checker.failures], ["handshake"])

    def test_unwired_deploy_path_only_gets_a_probe_that_cannot_deploy(self):
        # status 接对了、deploy 没接：能发出去的只有一条探测，目标是线上版本的祖先、锁还被别人占着，
        # 而且这个 sha 只存在于本次随机造的夹具仓里。探测没过就停，可以部署的目标一条都不发
        for groups in (dc.GROUPS, ("deploy",), ("usage",)):
            with self.subTest(groups=groups):
                checker = self.run_groups(FAKES / "bad_deploy_unwired.py", groups)
                deploys = [c for c in checker.calls if c.args[:1] == ["deploy"]]
                self.assertEqual([c.args for c in deploys], [["deploy", self.fx.A]])
                self.assertIs(checker.calls[-1], deploys[0], "探测没过之后不该再有任何调用")
                self.assertEqual([f.rule for f in checker.failures], ["handshake"])

    def test_deploy_swallowed_by_a_wrapper_only_gets_the_probe(self):
        # 包装脚本：别的子命令交给合规实现，deploy 什么都不做直接退出 0
        body = f'case "$1" in deploy) exit 0;; esac\nexec "{COMPLIANT}" "$@"\n'
        for groups in (dc.GROUPS, ("deploy",), ("usage",)):
            with self.subTest(groups=groups):
                command, log = recorder(self.tmp, body)
                log.unlink(missing_ok=True)
                checker = self.run_groups(command, groups)
                self.assertEqual([l for l in logged(log) if l.startswith("deploy")], ["deploy " + self.fx.A])
                self.assertEqual(logged(log)[-1], "deploy " + self.fx.A)
                self.assertEqual([f.rule for f in checker.failures], ["handshake"])

    def test_first_real_deploy_must_change_the_fake_production(self):
        # 探测过了（读的是假生产），但第一次真部署报成功、假生产却没变：写的不知道是哪儿，立刻停
        for groups in (dc.GROUPS, ("deploy",), ("usage",)):
            with self.subTest(groups=groups):
                checker = self.run_groups(FAKES / "bad_deploy_no_effect.py", groups)
                deploys = [c for c in checker.calls if c.args[:1] == ["deploy"]]
                self.assertEqual([c.args for c in deploys], [["deploy", self.fx.A], ["deploy", self.fx.D]])
                self.assertEqual((deploys[1].exit_code, deploys[1].changed), (0, False))
                self.assertIs(checker.calls[-1], deploys[1], "握手没过之后不该再有任何调用")
                self.assertEqual([f.rule for f in checker.failures], ["handshake"])

    def test_refusing_the_first_real_deploy_also_stops_the_run(self):
        # deploy 一律拒绝（没动生产）：写路径没被证明接的是假生产，同样不往下发
        body = (f'if [ "$1" = deploy ] && [ "$2" = "{self.fx.D}" ]; then set -- deploy "{self.fx.A}"; fi\n'
                f'exec "{COMPLIANT}" "$@"\n')
        command, log = recorder(self.tmp, body)
        checker = self.run_groups(command, ("deploy",))
        self.assertEqual([l for l in logged(log) if l.startswith("deploy")],
                         ["deploy " + self.fx.A, "deploy " + self.fx.D])
        self.assertIn("handshake", [f.rule for f in checker.failures])
        self.assertEqual(checker.calls[-1].args, ["deploy", self.fx.D])

    def test_every_deploy_target_comes_from_this_runs_fixture(self):
        checker = self.run_groups(COMPLIANT, dc.GROUPS)
        self.assertEqual([str(f) for f in checker.failures], [])
        fx = self.fx
        known = {getattr(fx, n) for n in "ALDMNRESF"} | {fx.missing, fx.D[:7], fx.default_branch}
        targets = [c.args[1] for c in checker.calls if c.args[:1] == ["deploy"] and len(c.args) > 1]
        self.assertGreater(len(targets), 20)
        self.assertEqual(set(targets) - known, set())
        self.assertNotIn("main", targets)


class FakesTest(unittest.TestCase):
    """合规的假实现全绿；bad_*.py 每个跑全量都只红在自己那一条上（各自的用例在类后面按文件生成）。"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.fx = dc.Fixture(Path(cls.tmp.name) / "fixture")
        cls.patcher = mock.patch.dict(os.environ, HOSTED)
        cls.patcher.start()

        def check(path: Path) -> dc.Checker:
            # 没有自带超时的那个要等到期限才被杀，期限给短一点
            checker = dc.Checker(path, ROOT, deadline=3 if path.stem == "bad_timeout_hangs" else 20, fixture=cls.fx)
            checker.run()
            return checker

        paths = [COMPLIANT] + bad_fakes()
        with ThreadPoolExecutor(max_workers=max(4, os.cpu_count() or 4)) as pool:
            cls.results = dict(zip(paths, pool.map(check, paths)))

    @classmethod
    def tearDownClass(cls):
        cls.patcher.stop()
        cls.tmp.cleanup()

    @staticmethod
    def signature(call: dc.Call) -> tuple:
        """一次调用里看得见的行为：退出码、结论、动没动、线上版本、各项检查。时间和进程号不比。"""
        raw = call.raw or {}
        checks = raw.get("checks")
        checks = sorted((c.get("name"), c.get("ok")) for c in checks) if isinstance(checks, list) else checks
        return (call.args, call.exit_code, raw.get("ok"), raw.get("touched"), raw.get("live_sha"), raw.get("phase"),
                (raw.get("record") or {}).get("result"), checks, call.changed)

    def test_compliant_fake_passes_every_scenario(self):
        checker = self.results[COMPLIANT]
        self.assertEqual([str(f) for f in checker.failures], [])
        self.assertGreater(len(checker.scenarios), 100)
        self.assertEqual(len(set(checker.scenarios)), len(checker.scenarios), "场景名不能重")
        self.assertEqual(len(checker.calls), len(checker.scenarios))
        self.assertEqual([c.scenario for c in checker.calls if b"Traceback" in c.stderr], [])

    def test_first_calls_are_read_only_and_rollback_is_never_called(self):
        calls = self.results[COMPLIANT].calls
        self.assertEqual([c.args for c in calls[:2]], [["status"], ["status"]])
        self.assertFalse([c.args for c in calls if "rollback" in c.args], "契约里没有 rollback，测试里也不调")
        deploys = [c for c in calls if c.args[:1] == ["deploy"]]
        probe, first_real = deploys[0], deploys[1]
        self.assertEqual((probe.args, probe.exit_code, probe.changed), (["deploy", self.fx.A], 10, False),
                         "第一次 deploy 是探测：目标是线上的祖先、锁被占着，必须拒绝")
        self.assertEqual((probe.check("descendant"), probe.check("lock")), (False, False))
        self.assertEqual((first_real.args, first_real.exit_code, first_real.changed),
                         (["deploy", self.fx.D], 0, True), "第二次是握手的后一半：真的把假生产换成了目标")
        self.assertTrue(first_real.scenario.startswith("握手"))

    def test_repeated_timeouts_stop_the_run(self):
        calls = self.results[FAKES / "bad_timeout_hangs.py"].calls
        timeouts = [c for c in calls if c.timed_out]
        self.assertEqual(len(timeouts), dc.MAX_DEADLINE_HITS)
        self.assertIs(calls[-1], timeouts[-1], "第三次超时之后不再往下跑")

    def test_each_group_runs_alone(self):
        for group in dc.GROUPS:
            with self.subTest(group):
                checker = dc.Checker(COMPLIANT, ROOT, deadline=20, groups=(group,), fixture=self.fx)
                checker.run()
                self.assertEqual([str(f) for f in checker.failures], [])
                self.assertGreater(len(checker.scenarios), 2, "握手之外还要有本组的场景")

    def test_interleaved_deploys_end_with_one_success_and_one_refusal(self):
        calls = {c.scenario: c for c in self.results[COMPLIANT].calls}
        first = calls["deploy 交错：甲（目标 L）停在加锁前"]
        second = calls["deploy 交错：乙（目标 D）趁甲停着部署完"]
        self.assertEqual((second.exit_code, second.obj["ok"], second.obj["live_sha"]), (0, True, self.fx.D))
        self.assertEqual((first.exit_code, first.obj["ok"], first.obj["touched"]), (10, False, False))
        self.assertEqual(first.obj["live_sha"], self.fx.D, "甲在锁内重读到了乙换上的版本")
        self.assertEqual((first.check("live_unchanged"), first.check("descendant")), (False, False))
        self.assertFalse(first.changed, "被拒的甲在乙结束之后什么都没改")
        after = calls["deploy 交错：两次都结束后再读 status"]
        self.assertEqual((after.obj["live_sha"], after.obj["record"]["result"]), (self.fx.D, "deployed"))

    def test_interleaved_deploy_is_refused_when_live_moved_forward_under_it(self):
        # A → L → D：甲要部署 D，预检时线上是 A；乙先把线上换成 L。D 仍是 L 的后代，但甲被批准的区间已经变了，必须拒绝
        calls = {c.scenario: c for c in self.results[COMPLIANT].calls}
        first = calls["deploy 交错：甲（目标 D）预检时线上是 A，停在加锁前"]
        second = calls["deploy 交错：乙（目标 L）趁甲停着部署完"]
        self.assertEqual((second.exit_code, second.obj["live_sha"]), (0, self.fx.L))
        self.assertEqual((first.exit_code, first.obj["ok"], first.obj["touched"], first.changed), (10, False, False, False))
        self.assertEqual(first.obj["live_sha"], self.fx.L)
        self.assertEqual((first.check("live_unchanged"), first.check("descendant")), (False, True))
        after = calls["deploy 交错：线上往前走了之后再读 status"]
        self.assertEqual((after.obj["live_sha"], after.obj["record"]["sha"]), (self.fx.L, self.fx.L))

    def test_lost_connection_after_the_record_is_unknown_and_never_claims_the_lock_is_free(self):
        call = {c.scenario: c for c in self.results[COMPLIANT].calls}["deploy：写完记录后和生产断了联系"]
        self.assertEqual((call.exit_code, call.obj["ok"], call.obj["touched"]), (30, None, True))
        self.assertEqual(call.obj["lock"], NO_LOCK, "放锁没确认：不能报 held=false")
        self.assertIsNone(call.check("lock_release"))
        self.assertEqual((call.obj["live_sha"], call.obj["record"]["result"]), (self.fx.D, "deployed"))

    def test_two_deploys_past_precheck_only_one_gets_the_lock(self):
        calls = {c.scenario: c for c in self.results[COMPLIANT].calls}
        loser = calls["deploy 抢锁：乙（目标 D）预检通过，停在加锁前"]
        winner = calls["deploy 抢锁：甲（目标 D）加完锁停住"]
        self.assertEqual((loser.exit_code, loser.check("lock"), loser.changed), (10, False, False))
        self.assertRegex(loser.obj["lock"]["holder"], rf"^fake-deploy pid \d+$")
        self.assertEqual((winner.exit_code, winner.obj["live_sha"]), (0, self.fx.D))

    def test_failed_readback_leaves_an_unknown_record_and_frees_the_lock(self):
        calls = {c.scenario: c for c in self.results[COMPLIANT].calls}
        call, after = calls["deploy：切完版本后回读那一次失败"], calls["deploy：回读失败后再读 status"]
        self.assertEqual((call.exit_code, call.obj["touched"], call.obj["record"]["result"]), (30, True, "unknown"))
        self.assertEqual(call.obj["lock"], {"held": False, "holder": None, "since": None})
        self.assertEqual((after.obj["live_sha"], after.obj["record"]["result"], after.obj["lock"]["held"]),
                         (self.fx.D, "unknown", False))

    def test_moved_migration_file_is_still_a_migration(self):
        calls = {c.scenario: c for c in self.results[COMPLIANT].calls}
        for name in ("plan：迁移文件被挪出了迁移目录", "deploy：迁移文件被挪出了迁移目录",
                     "has_migrations：迁移文件被挪出了迁移目录", "plan：已有的迁移文件被改了内容",
                     "deploy：已有的迁移文件被改了内容", "has_migrations：已有的迁移文件被改了内容"):
            with self.subTest(name):
                self.assertEqual((calls[name].exit_code, calls[name].check("migrations")), (10, False))

    def test_lock_is_really_held_while_a_deploy_is_running(self):
        calls = {c.scenario: c for c in self.results[COMPLIANT].calls}
        holder = calls["deploy 占锁：甲（目标 D）加完锁停住"]
        blocked = calls["deploy 占锁：甲占着锁时乙 deploy"]
        self.assertEqual((blocked.exit_code, blocked.obj["lock"]["held"], blocked.changed), (10, True, False))
        self.assertRegex(blocked.obj["lock"]["holder"], r"^fake-deploy pid \d+$")
        self.assertEqual((holder.exit_code, holder.obj["live_sha"]), (0, self.fx.D))

    def test_bad_fakes_cover_the_rules_that_matter(self):
        rules = {rule_of(p) for p in bad_fakes()}
        self.assertEqual(rules, {
            "handshake", "last-line-json", "fields", "exit-ok-touched", "verify", "untouched", "unknown-on-fault",
            "deadline", "descendant", "default-branch", "migrations", "lock", "stale-precheck", "deploy-effect",
            "deploy-failure", "usage",
        })
        for path in bad_fakes():
            self.assertTrue(path.stat().st_mode & stat.S_IXUSR, f"{path.name} 要有可执行位")

    def test_non_ascii_migration_path_is_still_a_migration(self):
        checker = dc.Checker(COMPLIANT, ROOT, deadline=20, migration_path="migrations/新增.sql",
                             groups=("plan", "deploy", "has_migrations"))
        checker.run()
        self.assertEqual([str(f) for f in checker.failures], [])


def _bad_fake_case(path: Path):
    def test(self):
        rule = rule_of(path)
        checker, baseline = self.results[path], self.results[COMPLIANT]
        self.assertEqual({f.rule for f in checker.failures}, {rule},
                         f"{path.name} 应该只红在 {rule} 上：\n" + "\n".join(str(f) for f in checker.failures))
        crashed = [c.scenario for c in checker.calls if b"Traceback" in c.stderr]
        self.assertEqual(crashed, [], f"{path.name} 是崩了，不是违反契约")
        # 没被判红的场景里，它的表现要和合规实现一模一样：一例只违反一条，别处不许偏
        red = {f.scenario for f in checker.failures}
        want = {c.scenario: self.signature(c) for c in baseline.calls}
        strayed = [c.scenario for c in checker.calls
                   if c.scenario not in red and not c.scenario.startswith("握手") and self.signature(c) != want[c.scenario]]
        self.assertEqual(strayed, [], f"{path.name} 在没被判红的场景里也偏离了合规实现")
    test.__doc__ = path.name
    return test


for _path in bad_fakes():
    setattr(FakesTest, f"test_{_path.stem}_is_red_for_its_rule_only", _bad_fake_case(_path))


class CompliantFakeTest(unittest.TestCase):
    """合规假实现自己的异常读取和记录：契约测试从外面注入不了的几种，在进程里直接造。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.fx = dc.Fixture(Path(self._tmp.name) / "fixture")
        self.prod = Path(self._tmp.name) / "prod"
        self.prod.mkdir()
        (self.prod / "live_sha").write_text(self.fx.L + "\n")
        env = {"DEPLOY_CONTRACT_PROD": str(self.prod), "DEPLOY_CONTRACT_REPO": str(self.fx.repo)}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_fake(self, fake, *argv: str) -> tuple:
        """返回 (退出码, 输出对象, 调用方判读)。输出必须过全部三层校验。"""
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = fake.main(list(argv))
        stdout = out.getvalue().encode()
        obj, err = dc.parse_last_line(stdout)
        self.assertEqual(err, "")
        problems = dc.shape_problems(obj) or dc.consistency_problems(obj, code) or dc.op_problems(obj, code)
        self.assertEqual(problems, [], "合规假实现的输出自己要合规")
        return code, obj, dc.judge(code, stdout)[0]

    def log(self) -> list:
        path = self.prod / "deploys.log"
        return [json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []

    def failing_after(self, reads: int, *, records: bool = True):
        """第 reads 次读 live_sha 之后，再读就超时；records=False 时部署记录也写不进去。"""
        class Flaky(compliant.FakeDeploy):
            seen = 0

            def read_live(self):
                self.seen += 1
                if self.seen > reads:
                    raise compliant.ProdError("读生产超时")
                return super().read_live()

            def write_record(self, target, result):
                if not records:
                    raise compliant.ProdError("写不进 deploys.log")
                return super().write_record(target, result)

        return Flaky()

    def test_unrecognisable_last_record_makes_status_unknown(self):
        for junk in ('{"sha":"not-a-sha","result":"invalid","at":null}', '{"sha":"' + SHA_A + '","result":"deployed"}',
                     "not json", '{"sha":"' + SHA_A + '","result":"deployed","at":"昨天"}',
                     '{"sha":"' + SHA_A + '","result":"deployed","at":"2026-02-31T12:00:00Z"}'):
            with self.subTest(junk):
                (self.prod / "deploys.log").write_text(junk + "\n")
                code, obj, verdict = self.run_fake(compliant.FakeDeploy(), "status")
                self.assertEqual((code, obj["ok"], obj["record"], verdict), (30, None, None, "unknown"))

    def test_read_timeout_after_the_switch_leaves_an_unknown_record(self):
        # 预检读一次、锁内重读一次，第三次（切换后回读）超时：线上已经换了，结果未知，要留 unknown 记录
        code, obj, verdict = self.run_fake(self.failing_after(2), "deploy", self.fx.D)
        self.assertEqual((code, obj["ok"], obj["touched"], verdict), (30, None, True, "unknown"))
        self.assertEqual((obj["record"]["sha"], obj["record"]["result"]), (self.fx.D, "unknown"))
        self.assertEqual([(r["sha"], r["result"]) for r in self.log()], [(self.fx.D, "unknown")])
        self.assertEqual((self.prod / "live_sha").read_text().strip(), self.fx.D)

    def test_read_timeout_after_the_switch_with_unwritable_record_says_so(self):
        code, obj, verdict = self.run_fake(self.failing_after(2, records=False), "deploy", self.fx.D)
        self.assertEqual((code, obj["ok"], obj["touched"], obj["record"], verdict), (30, None, True, None, "unknown"))
        self.assertIn(("record", None), [(c["name"], c["ok"]) for c in obj["checks"]])
        self.assertEqual(self.log(), [])

    def test_failed_switch_followed_by_a_read_timeout_is_unknown_not_failed(self):
        with mock.patch.dict(os.environ, {"DEPLOY_CONTRACT_FAULT": "write_fail"}):
            code, obj, verdict = self.run_fake(self.failing_after(2), "deploy", self.fx.D)
        self.assertEqual((code, obj["ok"], obj["touched"], verdict), (30, None, True, "unknown"))
        oks = {c["name"]: c["ok"] for c in obj["checks"]}
        self.assertIs(oks["switch"], False, "那一步明确失败了，照实写")
        self.assertIsNone(oks["read_production"], "回头读不出线上，整体是未知")
        self.assertEqual([(r["sha"], r["result"]) for r in self.log()], [(self.fx.D, "unknown")])

    def test_failed_switch_is_recorded_as_failed(self):
        with mock.patch.dict(os.environ, {"DEPLOY_CONTRACT_FAULT": "write_fail"}):
            code, obj, verdict = self.run_fake(compliant.FakeDeploy(), "deploy", self.fx.D)
        self.assertEqual((code, obj["ok"], obj["touched"], obj["live_sha"], verdict),
                         (20, False, True, self.fx.L, "failed"))
        self.assertEqual([(r["sha"], r["result"]) for r in self.log()], [(self.fx.D, "failed")])

    def test_refuses_to_run_without_an_entry(self):
        with mock.patch.dict(os.environ):
            del os.environ["DEPLOY_CONTRACT_PROD"]
            for argv in (["status"], ["deploy", self.fx.D], []):
                with self.subTest(argv=argv):
                    code, obj, verdict = self.run_fake(compliant.FakeDeploy(), *argv)
                    self.assertEqual((code, verdict), (2, "usage"))
        self.assertEqual(sorted(p.name for p in self.prod.iterdir()), ["live_sha"])

    def test_migrations_are_matched_by_directory(self):
        fake = compliant.FakeDeploy()
        self.assertEqual(fake.migration_files(self.fx.L, self.fx.D), [])
        self.assertEqual(fake.migration_files(self.fx.D, self.fx.M), [self.fx.migration_path])
        self.assertEqual(fake.migration_files(self.fx.M, self.fx.N), ["migrations/迁移_契约测试.sql"])
        self.assertEqual(fake.migration_files(self.fx.N, self.fx.R), [self.fx.migration_path],
                         "迁移文件被挪出目录：旧路径没了，也算动了迁移")
        self.assertEqual(fake.migration_files(self.fx.R, self.fx.N), [self.fx.migration_path], "挪回来同理")
        self.assertEqual(fake.migration_files(self.fx.R, self.fx.E), ["migrations/迁移_契约测试.sql"], "只改内容也算")
        self.assertIsNone(fake.migration_files(self.fx.missing, self.fx.D))

    def test_lock_with_a_time_that_does_not_exist_is_unreadable(self):
        (self.prod / "lock").write_text('{"holder":"x","since":"2026-02-31T12:00:00Z"}')
        code, obj, verdict = self.run_fake(compliant.FakeDeploy(), "status")
        self.assertEqual((code, obj["lock"]["held"], verdict), (30, None, "unknown"))

    def test_same_version_plan_is_refused_like_deploy(self):
        for op in ("plan", "deploy"):
            with self.subTest(op):
                code, obj, verdict = self.run_fake(compliant.FakeDeploy(), op, self.fx.L)
                self.assertEqual((code, verdict), (10, "refused"))
                self.assertIn(("descendant", False), [(c["name"], c["ok"]) for c in obj["checks"]])

    def test_unknown_results_still_report_what_was_read(self):
        code, obj, _ = self.run_fake(compliant.FakeDeploy(), "plan", self.fx.missing)
        self.assertEqual((code, obj["live_sha"], obj["lock"]["held"]), (30, self.fx.L, False))

    def test_usage_errors_carry_no_values(self):
        for argv in (["has_migrations", self.fx.L], ["plan"], ["deploy", "main"], ["verify", "x", self.fx.L], ["nope"], []):
            with self.subTest(argv=argv):
                code, obj, verdict = self.run_fake(compliant.FakeDeploy(), *argv)
                self.assertEqual((code, verdict), (2, "usage"))
                self.assertNotIn("base_sha", obj)
                self.assertEqual([obj[k] for k in ("live_sha", "target_sha", "phase", "record")], [None] * 4)
                self.assertEqual(obj["lock"], NO_LOCK)

    def flaky(self, fail_on):
        """transport 第 n 次被调用时（n 从 1 起）由 fail_on(n) 决定要不要失败。"""
        class Flaky(compliant.FakeDeploy):
            calls = 0

            def transport(self):
                self.calls += 1
                if fail_on(self.calls):
                    raise compliant.ProdError(f"第 {self.calls} 次碰生产失败")
                super().transport()

        return Flaky()

    def check_report_matches_production(self, code: int, obj: dict, before: dict, target: str) -> None:
        """不管在哪一步出的错：报的和假生产里实际的要对得上。"""
        live = (self.prod / "live_sha").read_text().strip()
        lock_exists = (self.prod / "lock").exists()
        if obj["touched"] is False:
            self.assertEqual(dc.snapshot(self.prod), before, "说没动生产，假生产就得和之前一模一样")
        if obj["lock"]["held"] is False:
            self.assertFalse(lock_exists, "报 held=false，锁就得真的不在了")
        if lock_exists:
            self.assertIsNone(obj["lock"]["held"], "锁还留在生产上：只能说不知道")
            self.assertIsNone(obj["ok"])
        if obj["live_sha"] is not None:
            self.assertEqual(obj["live_sha"], live, "报的线上版本要是假生产里现在的")
        if code == 0:
            self.assertEqual((live, lock_exists), (target, False))
            self.assertEqual([(r["sha"], r["result"]) for r in self.log()], [(target, "deployed")])
        if live == target:
            self.assertIsNot(obj["touched"], False)
        if obj["record"] is not None:
            self.assertEqual(self.log()[-1], obj["record"], "报的记录就是写进去的那条")

    def reset_prod(self) -> dict:
        for path in self.prod.iterdir():
            path.unlink()
        (self.prod / "live_sha").write_text(self.fx.L + "\n")
        return dc.snapshot(self.prod)

    def test_connection_lost_at_every_step_of_a_deploy(self):
        clean = self.flaky(lambda n: False)
        self.run_fake(clean, "deploy", self.fx.D)
        steps = clean.calls
        self.assertGreaterEqual(steps, 8, "一次部署要碰生产的次数")
        for k in range(1, steps + 1):
            with self.subTest(lost_from_step=k):
                before = self.reset_prod()
                code, obj, verdict = self.run_fake(self.flaky(lambda n, k=k: n >= k), "deploy", self.fx.D)
                self.assertEqual((code, verdict), (30, "unknown"), "从哪一步断的都不能报成功、拒绝或失败")
                self.check_report_matches_production(code, obj, before, self.fx.D)

    def test_one_failed_access_at_every_step_of_a_deploy(self):
        clean = self.flaky(lambda n: False)
        self.run_fake(clean, "deploy", self.fx.D)
        for k in range(1, clean.calls + 1):
            with self.subTest(failed_step=k):
                before = self.reset_prod()
                code, obj, verdict = self.run_fake(self.flaky(lambda n, k=k: n == k), "deploy", self.fx.D)
                self.assertEqual((code, verdict), (30, "unknown"), "有一次该读该写的没成，就不能下结论")
                self.check_report_matches_production(code, obj, before, self.fx.D)

    def test_connection_lost_at_every_step_of_a_failing_deploy(self):
        with mock.patch.dict(os.environ, {"DEPLOY_CONTRACT_FAULT": "write_fail"}):
            clean = self.flaky(lambda n: False)
            code, obj, verdict = self.run_fake(clean, "deploy", self.fx.D)
            self.assertEqual((code, verdict, obj["lock"]["held"]), (20, "failed", False))
            for k in range(1, clean.calls + 1):
                with self.subTest(lost_from_step=k):
                    before = self.reset_prod()
                    code, obj, verdict = self.run_fake(self.flaky(lambda n, k=k: n >= k), "deploy", self.fx.D)
                    self.assertEqual((code, verdict), (30, "unknown"))
                    self.check_report_matches_production(code, obj, before, self.fx.D)

    def test_refusal_inside_the_lock_with_unconfirmed_release(self):
        # 预检时线上是 L，拿到锁后发现变成了 M；拒绝之后放锁又没成：不能说「没动生产」，也不能说锁放了
        class Moved(compliant.FakeDeploy):
            def acquire_lock(inner):
                got = super().acquire_lock()
                (self.prod / "live_sha").write_text(self.fx.M + "\n")
                return got

            def release_lock(inner):
                return False

        code, obj, verdict = self.run_fake(Moved(), "deploy", self.fx.D)
        self.assertEqual((code, obj["ok"], obj["touched"], obj["lock"], verdict), (30, None, None, NO_LOCK, "unknown"))
        oks = {c["name"]: c["ok"] for c in obj["checks"]}
        self.assertEqual((oks["live_unchanged"], oks["lock_release"]), (False, None))
        self.assertTrue((self.prod / "lock").exists())
        self.assertEqual((self.prod / "live_sha").read_text().strip(), self.fx.M)
        self.assertFalse((self.prod / "staging").exists(), "被拒的部署什么都不写")


class HarnessTest(HostedCase):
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

    def test_command_gets_a_scrubbed_environment(self):
        out = self.tmp / "env.txt"
        probe = self.script("probe", f'env > "{out}"\n')
        secrets = {"DEPLOY_CONTRACT_TEST_SECRET": "s3cret", "SSH_AUTH_SOCK": "/tmp/agent.sock",
                   "DEPLOY_TARGET": "debian@prod.example", "DEPLOY_CREDENTIALS": "/keys/prod.pem",
                   "GITHUB_TOKEN": "ghs_x", "KUBECONFIG": "/keys/kubeconfig"}
        with mock.patch.dict(os.environ, secrets):
            dc.Checker(probe, self.tmp, deadline=10, groups=("status",)).run()
        env = dict(l.split("=", 1) for l in out.read_text().splitlines() if "=" in l)
        for key in secrets:
            self.assertNotIn(key, env)
        self.assertNotEqual(env["HOME"], os.environ.get("HOME"))
        self.assertFalse(Path(env["HOME"]).exists(), "临时 HOME 跑完就删")
        self.assertEqual(env["PATH"], os.environ["PATH"])
        self.assertFalse([k for k in env if k.startswith("DEPLOY_")], "握手第一步什么生产入口都不给")

    def test_hanging_command_is_killed_with_its_children(self):
        pidfile = self.tmp / "pid"
        hang = self.script("hang", f'sleep 300 &\necho $! > "{pidfile}"\nwait\n')
        started = time.monotonic()
        checker = dc.Checker(hang, self.tmp, deadline=1, groups=("status",))
        checker.run()
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual([f.rule for f in checker.failures], ["handshake"])
        self.assertEqual(len(checker.calls), 1)
        pid = int(pidfile.read_text())
        time.sleep(0.2)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_garbage_output_from_the_command_is_red(self):
        garbage = self.script("garbage", "printf '\\377\\376 not json\\n'\nexit 0\n")
        checker = dc.Checker(garbage, self.tmp, deadline=10)
        checker.run()
        self.assertEqual([f.rule for f in checker.failures], ["handshake"])
        self.assertEqual(len(checker.calls), 1)


class CliTest(unittest.TestCase):
    def run_cli(self, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-I", str(SCRIPT), *args], cwd=ROOT, capture_output=True, text=True,
                              check=False, env={**os.environ, **HOSTED, **(env or {})})

    def test_run_exits_zero_for_the_compliant_fake(self):
        p = self.run_cli("run", "--command", "compliant.py", "--cwd", "tests/deploy_contract_fakes", "--groups",
                         "status verify", "--op-timeout", "20")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("全部通过", p.stdout)

    def test_run_exits_one_and_names_the_rule_for_a_bad_fake(self):
        p = self.run_cli("run", "--command", "tests/deploy_contract_fakes/bad_no_migration_check.py", "--groups",
                         "plan,has_migrations", "--op-timeout", "20")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("[migrations]", p.stdout)

    def test_run_writes_a_job_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / "summary.md"
            p = self.run_cli("run", "--command", str(FAKES / "bad_missing_field.py"), "--groups", "plan",
                             "--op-timeout", "20", "--summary", env={"GITHUB_STEP_SUMMARY": str(summary)})
            self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
            self.assertIn("fields", summary.read_text(encoding="utf-8"))

    def test_run_setup_errors_exit_two(self):
        cases = {
            "命令不存在": ["--command", "tests/deploy_contract_fakes/nope.py"],
            "命令没有可执行位": ["--command", "README.md"],
            "命令相对的是 --cwd，不是当前目录": ["--command", "compliant.py"],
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
            for want, args in (((0, "ok"), ("0", good)), ((30, "unknown"), ("0", junk)), ((30, "unknown"), ("10", good)),
                               ((30, "unknown"), ("0", Path(tmp) / "missing"))):
                p = subprocess.run([sys.executable, "-I", str(SCRIPT), "judge", "--exit-code", args[0],
                                    "--stdout-file", str(args[1])], capture_output=True, text=True, check=False)
                self.assertEqual((p.returncode, json.loads(p.stdout)["verdict"]), want)


def workflow(name: str) -> str:
    """工作流文件去掉注释行之后的内容。"""
    text = (WORKFLOWS / name).read_text(encoding="utf-8")
    return "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))


def step(text: str, name: str) -> tuple:
    """按名字取一个步骤：返回 (env 映射, run 脚本)。只认本仓工作流用到的写法。"""
    lines = text.splitlines()
    start = next(i for i, l in enumerate(lines) if l.strip() == f"- name: {name}")
    indent = len(lines[start]) - len(lines[start].lstrip())
    body = []
    for l in lines[start + 1:]:
        if l.strip() and len(l) - len(l.lstrip()) <= indent:
            break
        body.append(l)
    env, script, section = {}, [], None
    for l in body:
        key = l.strip()
        depth = len(l) - len(l.lstrip())
        if depth == indent + 2 and key:
            section = "env" if key == "env:" else "run" if key.startswith("run: |") else None
            continue
        if section == "env" and key:
            k, v = key.split(":", 1)
            env[k.strip()] = v.strip()
        elif section == "run":
            script.append(l[indent + 4:])
    return env, "\n".join(script) + "\n"


class WiringTest(unittest.TestCase):
    """可复用工作流和 self-check 的接线：把工作流里那段脚本真的跑一遍，看每个输入是不是都传到了契约测试。"""

    STEP = "跑 deploy/v1 契约测试"

    def run_step(self, **inputs: str) -> subprocess.CompletedProcess:
        env_map, script = step(workflow("deploy-contract.yml"), self.STEP)
        defaults = {"command": "", "working-directory": ".", "migration-path": dc.DEFAULT_MIGRATION_PATH,
                    "groups": " ".join(dc.GROUPS), "op-timeout": "20"}
        values = {**defaults, **inputs}
        env = {**os.environ, **HOSTED, "DEPLOY_CONTRACT_TOOL": str(SCRIPT)}
        for key, expr in env_map.items():
            found = re.fullmatch(r"\$\{\{ inputs\.([a-z-]+) \}\}", expr)
            self.assertIsNotNone(found, f"{key} 应该直接取一个输入：{expr}")
            env[key] = values[found.group(1)]
        return subprocess.run(["bash", "-c", script], cwd=ROOT, env=env, capture_output=True, text=True, check=False)

    def test_step_passes_command_and_working_directory(self):
        p = self.run_step(**{"command": "compliant.py", "working-directory": "tests/deploy_contract_fakes",
                             "groups": "status"})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("全部通过", p.stdout)
        # 同一个命令、工作目录用默认值：相对仓根找不到它。能通过就说明 working-directory 没传进去
        p = self.run_step(**{"command": "compliant.py", "groups": "status"})
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("被测命令不存在", p.stderr)

    def test_step_passes_groups_migration_path_and_timeout(self):
        fake = {"command": "tests/deploy_contract_fakes/compliant.py"}
        p = self.run_step(**fake, groups="verify")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("测试组 verify。", p.stdout)
        self.assertNotIn("plan：", p.stdout)
        p = self.run_step(**fake, groups="no-such-group")
        self.assertEqual(p.returncode, 2, "groups 没传进去的话会按默认值全跑、退出 0")
        p = self.run_step(**fake, groups="has_migrations", **{"migration-path": "../outside.sql"})
        self.assertEqual(p.returncode, 2, "migration-path 没传进去的话会用默认路径、退出 0")
        p = self.run_step(**fake, groups="status", **{"op-timeout": "0"})
        self.assertEqual(p.returncode, 2, "op-timeout 没传进去的话会用默认期限、退出 0")

    def test_reusable_workflow_is_locked_down(self):
        text = workflow("deploy-contract.yml")
        self.assertIn("workflow_call:", text)
        self.assertRegex(text, r"(?m)^    runs-on: ubuntu-latest$", "固定用 GitHub 托管机")
        self.assertNotIn("inputs.runs-on", text)
        self.assertNotIn("self-hosted", text)
        self.assertRegex(text, r"(?m)^permissions:\n  contents: read$")
        self.assertNotRegex(text, r"(?m)^\s+[a-z-]+: write\b")
        self.assertNotIn("secrets", text)
        uses = re.findall(r"uses:\s*(\S+)", text)
        self.assertTrue(uses)
        for ref in uses:
            self.assertRegex(ref, r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$", "第三方 action 要钉 40 位 SHA")
        self.assertEqual(text.count("persist-credentials: false"), text.count("actions/checkout@"))
        _, script = step(text, self.STEP)
        self.assertNotIn("${{", script, "输入只经环境变量进脚本")

    def test_self_check_calls_the_workflow_from_a_non_default_directory(self):
        text = workflow("self-check.yml")
        self.assertIn("uses: ./.github/workflows/deploy-contract.yml", text)
        command = re.search(r"(?m)^      command: (\S+)$", text)
        workdir = re.search(r"(?m)^      working-directory: (\S+)$", text)
        self.assertTrue(command and workdir)
        self.assertNotIn(workdir.group(1), (".", "./"), "self-check 要用非默认的工作目录，才测得到接线")
        self.assertNotIn("/", command.group(1), "命令要相对工作目录写")
        self.assertEqual((ROOT / workdir.group(1) / command.group(1)).resolve(), COMPLIANT)
        self.assertFalse((ROOT / command.group(1)).exists(), "相对仓根不能也找得到，否则工作目录传没传看不出来")
        p = self.run_step(**{"command": command.group(1), "working-directory": workdir.group(1), "groups": "status"})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("test_deploy_contract", text, "self-check 要跑这份单元测试")


if __name__ == "__main__":
    unittest.main()
