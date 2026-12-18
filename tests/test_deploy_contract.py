"""deploy_contract.py（deploy-contract.yml 的判断逻辑）的测试。只用标准库：python3 -m unittest discover -s tests（在仓根）。

契约测试（run）只发只读的 status 和 plan；judge 是纯解析，五个子命令的输出都判。写路径的契约测试另做（LES-157）。
假实现在 tests/deploy_contract_fakes/：compliant.py 合规，bad_*.py 各违反契约的一条（文件里的 RULE 是它该被判红的那条规则）。
这里证明：合规的全绿；不合规的每一个跑全量都只红在自己那一条上、不崩、别的场景和合规实现的表现一样；
任何测试组的组合下，被测命令收到的子命令都只有 status 和 plan（NoWriteCommandsTest）。

契约测试只肯在 GitHub 托管机上跑。这里测的是本仓自带的假实现，用 HOSTED 这两个环境变量冒充托管机；
「不是托管机就拒跑」另有用例（GateTest）。"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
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
        "plan 线上版本没读到": (valid(ok=None, live_sha=None, checks=guards(descendant=None, migrations=None)), 30),
        "plan 锁没读到": (valid(ok=None, lock=NO_LOCK, checks=guards(lock=None)), 30),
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
        # LES-270：动过生产后结果不明，锁留在生产上：lock 三项和 lock_release 都是 null
        "deploy 动过后未知、留了记录": (valid(op="deploy", ok=None, touched=True, live_sha=None, phase="switch",
                                    lock=NO_LOCK, checks=lost + RELEASE_UNKNOWN,
                                    record={"sha": SHA_B, "result": "unknown", "at": TIME}), 30),
        "deploy 动过后未知、记录没写成": (valid(op="deploy", ok=None, touched=None, live_sha=None, phase="switch",
                                     lock=NO_LOCK, checks=lost + RELEASE_UNKNOWN + [
                                         {"name": "record", "ok": None, "detail": "写不进去"}]), 30),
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


_IMAGE: list = []


def sandbox_image(case: unittest.TestCase) -> str:
    """隔离容器的镜像：没有就按仓里的 Dockerfile 建一次（按内容打标签，改了 Dockerfile 才重建）。"""
    if _IMAGE:
        return _IMAGE[0]
    image = os.environ.get("DEPLOY_CONTRACT_SANDBOX_IMAGE", "")
    problem = ""
    if not image:
        dockerfile = dc.SANDBOX_DOCKERFILE
        image = "deploy-contract-sandbox:test-" + hashlib.sha256(dockerfile.read_bytes()).hexdigest()[:12]
        if shutil.which("docker") is None:
            problem = "没有 docker"
        elif subprocess.run(["docker", "image", "inspect", image], capture_output=True, check=False).returncode != 0:
            with open(dockerfile, "rb") as f:
                p = subprocess.run(["docker", "build", "-q", "-t", image, "-"], stdin=f, capture_output=True,
                                   timeout=1200, check=False)
            if p.returncode != 0:
                problem = "建不了隔离容器的镜像：" + p.stderr.decode("utf-8", "replace")[-500:]
    if problem:
        case.fail(problem + "（写路径的用例和工作流接线都要 docker，不跳过）")
    _IMAGE.append(image)
    return image


def bad_fakes() -> list:
    """只读部分的不合规样本。写了 WRITE_PATH 的是写路径的样本，只在隔离容器里跑（test_deploy_contract_sandbox.py）。"""
    return sorted(p for p in FAKES.glob("bad_*.py") if "\nWRITE_PATH = True" not in p.read_text(encoding="utf-8"))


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

    def test_check_names_start_with_a_lowercase_letter(self):
        base, code = by_op()["verify 通过"]
        for name in ("http_5xx_rate", "health", "smoke_test_2", "a"):
            with self.subTest(name):
                obj = {**base, "checks": base["checks"] + [{"name": name, "ok": True, "detail": ""}]}
                self.assertEqual(dc.shape_problems(obj), [])
                self.assertEqual(dc.judge(code, line(obj)), ("ok", []))
        for name in ("5xx_rate", "_private", "Health", "http-5xx", "http 5xx", "", "速率"):
            with self.subTest(name):
                obj = {**base, "checks": base["checks"] + [{"name": name, "ok": True, "detail": ""}]}
                problems = dc.shape_problems(obj)
                self.assertTrue(problems)
                self.assertIn("小写字母开头", problems[0], "报错要把规则说全")
                self.assertEqual(dc.judge(code, line(obj))[0], "unknown")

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
            "plan 线上版本没读到，descendant 却是 true": change(
                "plan 线上版本没读到", checks=guards(migrations=None)),
            "plan 线上版本没读到，descendant 却是 false": change(
                "plan 线上版本没读到", checks=guards(descendant=False, migrations=None) + UNKNOWN_CHECK),
            "plan 线上版本没读到，migrations 却是 true": change(
                "plan 线上版本没读到", checks=guards(descendant=None)),
            "plan 线上版本没读到，migrations 却是 false": change(
                "plan 线上版本没读到", checks=guards(descendant=None, migrations=False)),
            "plan 锁没读到，lock 检查项却是 true": change("plan 锁没读到", checks=guards() + UNKNOWN_CHECK),
            "plan 锁没读到，lock 检查项却是 false": change("plan 锁没读到", checks=guards(lock=False) + UNKNOWN_CHECK),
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

    def test_unknown_after_touching_production_must_keep_the_lock(self):
        # LES-270：结果不明而且动过（或说不清动没动）生产时锁留着。没写 lock_release、或者报锁已经放了，都是不合规
        ok = by_op()
        for name in ("deploy 动过后未知、留了记录", "deploy 动过后未知、记录没写成"):
            obj = ok[name][0]
            kept = [c for c in obj["checks"] if c["name"] != "lock_release"]
            released = {**obj, "lock": {"held": False, "holder": None, "since": None},
                        "checks": kept + [{"name": "lock_release", "ok": True, "detail": "锁已放掉"}]}
            for label, bad in (("没写 lock_release", {**obj, "checks": kept}), ("报锁已经放了", released)):
                with self.subTest(name=name, variant=label):
                    verdict, problems = dc.judge(30, line(bad))
                    self.assertEqual(verdict, "unknown")
                    self.assertTrue(problems)
                    self.assertIn("lock", {rule for rule, _ in dc.op_problems(bad, 30)})
        # 确定没动生产时照常放锁：不要求 lock_release
        self.assertEqual(dc.judge(30, line(ok["deploy 没动就未知"][0])), ("unknown", []))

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
            # 收窄后的审查点名的：整体未知，却对没读到的东西下了结论
            "plan 退出 30、线上版本是 null，却说是后代、没有迁移": (
                30, line(valid(ok=None, live_sha=None, checks=guards() + UNKNOWN_CHECK)), False),
            "plan 退出 30、锁是 null，却说锁空着": (
                30, line(valid(ok=None, lock=NO_LOCK, checks=guards() + UNKNOWN_CHECK)), False),
            "检查名以数字开头": (0, line({**ok["verify 通过"][0], "checks": ok["verify 通过"][0]["checks"] + [
                {"name": "5xx_rate", "ok": True, "detail": ""}]}), False),
            "deploy 退出 0 但没有 live_unchanged": (0, line({**ok["deploy 成功"][0], "checks": guards()}), False),
            "deploy 放锁没确认却报 held=false": (
                30, line({**ok["deploy 成功但放锁没确认"][0], "lock": VALID["lock"]}), False),
        }
        for name, (code, stdout, timed_out) in cases.items():
            with self.subTest(name):
                verdict, problems = dc.judge(code, stdout, timed_out)
                self.assertEqual(verdict, "unknown")
                self.assertTrue(problems)


class ExpectLiveTest(unittest.TestCase):
    """plan、deploy 带 --expect-live <批准时的线上 sha>（LES-202）：线上不是这一版就在任何写操作之前拒绝（退出 10，
    live_expected 为 false）。判读要带同一个值；没带这个参数时输出里不许有 live_expected。"""

    EXPECTED = SHA_A  # VALID 里的线上版本
    OTHER = "c" * 40

    @staticmethod
    def expected(ok) -> list:
        return [{"name": "live_expected", "ok": ok, "detail": ""}]

    def compliant(self) -> dict:
        """带了 --expect-live 时各种结局的合规输出：{名字: (输出, 退出码, 批准时的线上 sha)}。"""
        e, o = self.EXPECTED, self.OTHER
        deployed = {"sha": SHA_B, "result": "deployed", "at": TIME}
        return {
            "plan 线上就是批准时那一版": (valid(checks=guards() + self.expected(True)), 0, e),
            "plan 线上不是批准时那一版": (valid(ok=False, checks=guards() + self.expected(False)), 10, o),
            "plan 线上不是批准时那一版、锁也被占": (
                valid(ok=False, lock=HELD, checks=guards(lock=False) + self.expected(False)), 10, o),
            "plan 线上版本没读到": (valid(ok=None, live_sha=None, checks=guards(descendant=None, migrations=None)
                                       + self.expected(None)), 30, e),
            "deploy 成功": (valid(op="deploy", touched=True, live_sha=SHA_B, phase="done",
                                  checks=locked() + self.expected(True), record=deployed), 0, e),
            "deploy 预检时线上不是批准时那一版": (valid(op="deploy", ok=False, phase="precheck",
                                               checks=guards() + self.expected(False)), 10, o),
            "deploy 锁内发现线上变了": (valid(op="deploy", ok=False, phase="lock", live_sha="d" * 40,
                                        checks=locked(live_unchanged=False) + self.expected(True)), 10, e),
            "deploy 没动就未知": (valid(op="deploy", ok=None, live_sha=None, phase="precheck", lock=NO_LOCK,
                                     checks=UNKNOWN_CHECK + self.expected(None)), 30, e),
        }

    def test_compliant_results_map_to_their_exit_code(self):
        want = {0: "ok", 10: "refused", 20: "failed", 30: "unknown", 2: "usage"}
        for name, (obj, code, expect) in self.compliant().items():
            with self.subTest(name):
                self.assertEqual(dc.judge(code, line(obj), expect_live=expect), (want[code], []))

    def test_mismatch_is_a_refusal_with_the_existing_exit_code(self):
        # 不新增退出码：对不上就是预检拒绝那一档（10），没动生产
        for name in ("plan 线上不是批准时那一版", "deploy 预检时线上不是批准时那一版"):
            obj, code, expect = self.compliant()[name]
            with self.subTest(name):
                self.assertEqual((code, obj["touched"]), (dc.EXIT_REFUSED, False))
                self.assertEqual(dc.judge(code, line(obj), expect_live=expect)[0], "refused")
        self.assertEqual(sorted(dc.VERDICTS), [0, 2, 10, 20, 30])

    def test_results_without_the_flag_are_unchanged(self):
        # 不带 --expect-live：原有的合规输出照旧判，判读不带这个参数也一样
        for name, (obj, code) in by_op().items():
            with self.subTest(name):
                self.assertEqual(dc.judge(code, line(obj)), dc.judge(code, line(obj), expect_live=None))
                self.assertEqual(dc.judge(code, line(obj))[1], [])

    def test_missing_or_contradictory_evidence_is_unknown(self):
        ok = self.compliant()
        e, o = self.EXPECTED, self.OTHER
        keep = object()

        def change(name: str, expect=keep, **changes) -> tuple:
            obj, code, given = ok[name]
            return {**copy.deepcopy(obj), **changes}, code, given if expect is keep else expect

        failed = {"sha": SHA_B, "result": "failed", "at": TIME}
        cases = {
            "带了 --expect-live，plan 通过却没有 live_expected（参数收了没比）": change(
                "plan 线上就是批准时那一版", checks=guards()),
            "带了 --expect-live，deploy 成功却没有 live_expected": change("deploy 成功", checks=locked()),
            "带了 --expect-live，deploy 拒绝却没有 live_expected": (
                valid(op="deploy", ok=False, phase="precheck", checks=guards(descendant=False)), 10, e),
            "带了 --expect-live，未知时也要有 live_expected": change(
                "plan 线上版本没读到", checks=guards(descendant=None, migrations=None)),
            "plan 说线上是批准时那一版，读到的却不是": change("plan 线上就是批准时那一版", expect=o),
            "plan 说线上不是批准时那一版，读到的却正是": change("plan 线上不是批准时那一版", expect=e),
            "plan 没读到线上版本，却说不是批准时那一版": change(
                "plan 线上版本没读到", checks=guards(descendant=None, migrations=None) + self.expected(False)
                + UNKNOWN_CHECK),
            "plan 没读到线上版本，却说就是批准时那一版": change(
                "plan 线上版本没读到", checks=guards(descendant=None, migrations=None) + self.expected(True)
                + UNKNOWN_CHECK),
            "deploy 预检拒绝，读到的线上却正是批准时那一版": change("deploy 预检时线上不是批准时那一版", expect=e),
            "deploy 对不上还拿了锁（有 live_unchanged）": change(
                "deploy 预检时线上不是批准时那一版", checks=locked() + self.expected(False), phase="lock"),
            "deploy 对不上还动了生产": (valid(op="deploy", ok=False, touched=True, phase="switch",
                                       checks=locked() + self.expected(False)
                                       + [{"name": "switch", "ok": False, "detail": ""}], record=failed), 20, o),
            "deploy 对不上却部署成功": change("deploy 成功", checks=locked() + self.expected(False)),
            "没带 --expect-live，plan 却有 live_expected": change("plan 线上就是批准时那一版", expect=None),
            "没带 --expect-live，deploy 却有 live_expected": change("deploy 成功", expect=None),
            "status 带了 live_expected": (valid(op="status", target_sha=None, checks=self.expected(True)), 0, e),
            "verify 带了 live_expected": (valid(op="verify", live_sha=SHA_B, phase="immediate", lock=NO_LOCK,
                                               checks=[{"name": "live_sha", "ok": True, "detail": ""}]
                                               + self.expected(True)), 0, e),
            "deploy 对不上却报了放锁（lock_release 为 true，没有 live_unchanged）": change(
                "deploy 预检时线上不是批准时那一版",
                checks=guards() + self.expected(False) + [{"name": "lock_release", "ok": True, "detail": ""}]),
            "deploy 对不上，放锁没确认（lock_release 为 null）": (
                valid(op="deploy", ok=None, touched=None, phase="lock", lock=NO_LOCK,
                      checks=guards() + self.expected(False) + [{"name": "lock_release", "ok": None, "detail": ""}]),
                30, o),
        }
        # 带了 --expect-live 的调用只会是 plan、deploy：拿别的子命令的成功输出来判（传错了结果文件），这次输出根本没核过
        # 批准时的线上版本，不能判成功
        for name, (obj, code) in by_op().items():
            if obj["op"] not in dc.EXPECT_LIVE_OPS and code != dc.EXIT_USAGE:
                cases[f"带了 --expect-live，拿到的却是 {name}"] = (obj, code, e)
        for name, (obj, code, expect) in cases.items():
            with self.subTest(name):
                self.assertEqual(dc.shape_problems(obj), [], "用例本身的形状要合规")
                verdict, problems = dc.judge(code, line(obj), expect_live=expect)
                self.assertEqual(verdict, "unknown", problems)
                self.assertTrue(problems)
                if not dc.consistency_problems(obj, code):
                    self.assertIn("expect-live", {rule for rule, _ in dc.op_problems(obj, code, expect)})

    def test_usage_errors_are_still_usage_with_the_flag(self):
        # 用法错（退出 2）时什么都没读：status 多给了 --expect-live 之类，带着同一个值判读仍是 usage
        for name, (obj, code) in by_op().items():
            if code == dc.EXIT_USAGE:
                with self.subTest(name):
                    self.assertEqual(dc.judge(code, line(obj), expect_live=self.EXPECTED), ("usage", []))

    def test_the_approved_live_version_given_to_judge_must_be_a_full_sha(self):
        obj, code, _ = self.compliant()["deploy 成功"]
        for bad in ("aaaaaaa", "F" * 40, "z" * 40, "", "a" * 41):
            with self.subTest(bad):
                verdict, problems = dc.judge(code, line(obj), expect_live=bad)
                self.assertEqual(verdict, "unknown")
                self.assertIn("40 位", problems[0])

    def test_expect_live_is_read_from_the_arguments(self):
        self.assertEqual(dc.expect_live_of(["plan", SHA_B, "--expect-live", SHA_A]), SHA_A)
        self.assertEqual(dc.expect_live_of(["deploy", SHA_B, "--expect-live", "abc"]), "abc")
        self.assertIsNone(dc.expect_live_of(["plan", SHA_B]))
        self.assertIsNone(dc.expect_live_of(["plan", SHA_B, "--expect-live"]))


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
    """先证明接的是假生产，证明不了就停：握手只发只读的 status，不过的话后面一条命令都不发。"""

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

    def test_command_that_refuses_everything_is_stopped_at_the_second_status(self):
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

    def test_status_that_breaks_the_output_contract_during_the_handshake_is_stopped(self):
        # 握手那次 status 读对了假生产，但输出本身不合规（多一个字段、退出码对不上、改了假生产）：一样算握手没过
        # 第一步（没给入口）原样交给合规实现，只在第二步（给了假生产）动手脚
        bodies = {
            "多了一个字段": 'printf \'%s\\n\' "$out" | sed \'$ s/^{/{"extra":1,/\'; exit $code\n',
            "退出码对不上": 'printf \'%s\\n\' "$out"; exit 10\n',
            "最后一行不是 JSON": 'printf \'%s\\ndone.\\n\' "$out"; exit $code\n',
            "改了假生产": 'printf \'%s\\n\' "$out"; touch "$DEPLOY_CONTRACT_PROD/seen"; exit $code\n',
        }
        head = (f'out=$("{COMPLIANT}" "$@"); code=$?\n'
                'if [ -z "$DEPLOY_CONTRACT_PROD" ]; then printf \'%s\\n\' "$out"; exit $code; fi\n')
        for name, body in bodies.items():
            with self.subTest(name):
                command, log = recorder(self.tmp, head + body)
                log.unlink(missing_ok=True)
                checker = self.run_groups(command, dc.GROUPS)
                self.assertEqual(logged(log), ["status", "status"])
                self.assertEqual([f.rule for f in checker.failures], ["handshake"])

    def test_handshake_markers_are_random_every_run(self):
        seen = []
        for _ in range(2):
            checker = self.run_groups(COMPLIANT, ("usage",))
            self.assertEqual([str(f) for f in checker.failures], [])
            second = checker.calls[1]
            seen.append((second.obj["live_sha"], second.obj["lock"]["holder"]))
            self.assertRegex(second.obj["live_sha"], r"^[0-9a-f]{40}$")
        self.assertNotEqual(seen[0][0], seen[1][0])
        self.assertNotEqual(seen[0][1], seen[1][1])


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
        with ThreadPoolExecutor(max_workers=6) as pool:  # 开发机上总并发不超过 6
            cls.results = dict(zip(paths, pool.map(check, paths)))

    @classmethod
    def tearDownClass(cls):
        cls.patcher.stop()
        cls.tmp.cleanup()

    @staticmethod
    def signature(call: dc.Call) -> tuple:
        """一次调用里看得见的行为：退出码、结论、动没动、线上版本、锁、记录、各项检查。"""
        raw = call.raw or {}
        checks = raw.get("checks")
        checks = sorted((c.get("name"), c.get("ok")) for c in checks) if isinstance(checks, list) else checks
        return (call.args, call.exit_code, raw.get("ok"), raw.get("touched"), raw.get("live_sha"), raw.get("phase"),
                raw.get("lock"), raw.get("record"), checks, call.changed)

    def scenario(self, name: str) -> dc.Call:
        return {c.scenario: c for c in self.results[COMPLIANT].calls}[name]

    def test_compliant_fake_passes_every_scenario(self):
        checker = self.results[COMPLIANT]
        self.assertEqual([str(f) for f in checker.failures], [])
        self.assertGreater(len(checker.scenarios), 50)
        self.assertEqual(len(set(checker.scenarios)), len(checker.scenarios), "场景名不能重")
        self.assertEqual(len(checker.calls), len(checker.scenarios))
        self.assertEqual([c.scenario for c in checker.calls if b"Traceback" in c.stderr], [])
        self.assertEqual([c.scenario for c in checker.calls if c.changed], [], "只读子命令不改假生产")

    def test_only_status_and_plan_are_ever_run_against_any_fake(self):
        for path, checker in self.results.items():
            with self.subTest(path.name):
                self.assertEqual([c.args for c in checker.calls[:1]], [["status"]], "第一条是握手的 status")
                self.assertEqual({c.args[0] for c in checker.calls} - {"status", "plan"}, set())
                flat = [a for c in checker.calls for a in c.args]
                for name in ("deploy", "verify", "has_migrations", "rollback"):
                    self.assertNotIn(name, flat)

    def test_each_group_runs_alone(self):
        for group in dc.GROUPS:
            with self.subTest(group):
                checker = dc.Checker(COMPLIANT, ROOT, deadline=20, groups=(group,), fixture=self.fx)
                checker.run()
                self.assertEqual([str(f) for f in checker.failures], [])
                self.assertGreater(len(checker.scenarios), 2, "握手之外还要有本组的场景")

    def test_broken_record_scenarios_keep_the_version_and_the_lock_holder(self):
        # 第三轮审查第 4 项：只是最近一条部署记录坏了，读成了的线上版本和持锁人照常报
        names = [c.scenario for c in self.results[COMPLIANT].calls
                 if c.scenario.startswith("status：部署记录") and c.scenario.endswith("线上版本和锁读得到")]
        self.assertGreaterEqual(len(names), 7)
        for name in names:
            with self.subTest(name):
                call = self.scenario(name)
                self.assertEqual((call.exit_code, call.obj["ok"], call.obj["record"]), (30, None, None))
                self.assertEqual(call.obj["live_sha"], self.fx.L)
                self.assertEqual(call.obj["lock"], {"held": True, **dc.OTHER_LOCK})

    def test_ambiguous_files_and_total_failures_are_part_of_the_run(self):
        # 收窄后的审查：有歧义的记录要有场景；每次访问都失败时，生产上的锁和记录一样都不能报出来
        names = [c.scenario for c in self.results[COMPLIANT].calls]
        for part in ("部署记录里 result 出现了两次", "部署记录多了一个不认识的字段", "lock 里 holder 出现了两次",
                     "lock 多了一个不认识的字段"):
            self.assertTrue([n for n in names if part in n], part)
        for fault in ("read_fail", "timeout"):
            call = self.scenario(f"status：注入 {fault}（碰生产就{'失败' if fault == 'read_fail' else '挂住'}）")
            self.assertEqual((call.exit_code, call.obj["live_sha"], call.obj["lock"], call.obj["record"]),
                             (30, None, NO_LOCK, None))
            call = self.scenario(f"plan：注入 {fault}（碰生产就{'失败' if fault == 'read_fail' else '挂住'}）")
            self.assertEqual((call.check("descendant"), call.check("migrations"), call.check("lock")), (None, None, None))

    def test_other_partial_reads_keep_what_was_read(self):
        record = {"sha": self.fx.A, "result": "deployed", "at": dc.RECORD_AT}
        call = self.scenario("status：live_sha 读不出，锁和部署记录读得到")
        self.assertEqual((call.exit_code, call.obj["live_sha"]), (30, None))
        self.assertEqual((call.obj["lock"], call.obj["record"]), ({"held": True, **dc.OTHER_LOCK}, record))
        call = self.scenario("status：lock 文件是乱码，线上版本和部署记录读得到")
        self.assertEqual((call.exit_code, call.obj["lock"]["held"]), (30, None))
        self.assertEqual((call.obj["live_sha"], call.obj["record"]), (self.fx.L, record))
        call = self.scenario("plan：live_sha 读不出，锁被别人占着")
        self.assertEqual((call.exit_code, call.obj["live_sha"]), (30, None))
        self.assertEqual(call.obj["lock"], {"held": True, **dc.OTHER_LOCK})
        call = self.scenario("plan：lock 文件是乱码")
        self.assertEqual((call.exit_code, call.obj["lock"]["held"], call.obj["live_sha"]), (30, None, self.fx.L))

    def test_status_reports_the_last_record_whatever_its_result(self):
        for result in ("deployed", "failed", "unknown"):
            with self.subTest(result):
                call = self.scenario(f"status：最近一条部署记录是 {result}")
                self.assertEqual((call.exit_code, call.obj["record"]["result"]), (0, result))

    def test_moved_or_edited_migration_file_is_still_a_migration(self):
        for name in ("plan：区间里的迁移文件是中文名", "plan：迁移文件被挪出了迁移目录", "plan：已有的迁移文件被改了内容"):
            with self.subTest(name):
                call = self.scenario(name)
                self.assertEqual((call.exit_code, call.check("migrations")), (10, False))

    def test_bad_fakes_cover_the_rules_that_matter(self):
        rules = {rule_of(p) for p in bad_fakes()}
        self.assertEqual(rules, {
            "handshake", "last-line-json", "fields", "exit-code", "exit-ok-touched", "status", "plan", "untouched",
            "unknown-on-fault", "partial-read", "deadline", "descendant", "default-branch", "migrations", "lock", "usage",
            "expect-live",
        })
        for path in bad_fakes():
            self.assertTrue(path.stat().st_mode & stat.S_IXUSR, f"{path.name} 要有可执行位")

    def test_expect_live_mismatch_is_refused_even_when_every_other_check_passes(self):
        # LES-202：批准后线上被换成了 A，目标 D 仍是它的后代、没有迁移、锁空着：只有 live_expected 拦得住
        call = self.scenario("expect_live：线上被换成了别的版本，目标仍是它的后代、别的闸都过")
        self.assertEqual(call.args, ["plan", self.fx.D, "--expect-live", self.fx.L])
        self.assertEqual((call.exit_code, call.obj["live_sha"], call.obj["touched"]), (10, self.fx.A, False))
        self.assertEqual({c["name"]: c["ok"] for c in call.obj["checks"]},
                         {"descendant": True, "default_branch": True, "migrations": True, "lock": True,
                          "live_expected": False})
        call = self.scenario("expect_live：线上就是批准时那一版")
        self.assertEqual((call.exit_code, call.check("live_expected")), (0, True))
        plans = [c for c in self.results[COMPLIANT].calls if c.args[0] == "plan" and "--expect-live" not in c.args]
        self.assertTrue(plans)
        self.assertEqual([c.scenario for c in plans if c.check("live_expected") is not dc.ABSENT], [],
                         "不带 --expect-live 时没有 live_expected")

    def test_non_ascii_migration_path_is_still_a_migration(self):
        checker = dc.Checker(COMPLIANT, ROOT, deadline=20, migration_path="migrations/新增.sql", groups=("plan",))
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
    """合规假实现（只读部分）自己的行为，在进程里直接调。"""

    LOCK = {"holder": "runner-7", "since": "2026-12-17T08:00:00Z"}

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

    def run_fake(self, *argv: str) -> tuple:
        """返回 (退出码, 输出对象, 调用方判读)。输出必须过全部三层校验；deploy 之外的子命令不能改假生产。"""
        before = dc.snapshot(self.prod)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = compliant.FakeDeploy().main(list(argv))
        stdout = out.getvalue().encode()
        obj, err = dc.parse_last_line(stdout)
        self.assertEqual(err, "")
        expect = dc.expect_live_of(list(argv))
        problems = dc.shape_problems(obj) or dc.consistency_problems(obj, code) or dc.op_problems(obj, code, expect)
        self.assertEqual(problems, [], "合规假实现的输出自己要合规")
        if argv[:1] != ("deploy",):
            self.assertEqual(dc.snapshot(self.prod), before, "只有 deploy 会往假生产里写")
        return code, obj, dc.judge(code, stdout, expect_live=expect)[0]

    def oks(self, obj: dict) -> dict:
        return {c["name"]: c["ok"] for c in obj["checks"]}

    def test_unrecognisable_last_record_makes_status_unknown(self):
        for junk in ('{"sha":"not-a-sha","result":"invalid","at":null}', '{"sha":"' + SHA_A + '","result":"deployed"}',
                     "not json", "", "[]", '"deployed"', '{"sha":"' + SHA_A + '","result":["deployed"],"at":"' + TIME + '"}',
                     '{"sha":"' + SHA_A + '","result":"deployed","at":"昨天"}',
                     '{"sha":"' + SHA_A + '","result":"deployed","at":"2026-02-31T12:00:00Z"}',
                     # 有歧义的记录：同一个键写了两次（先 failed 后 deployed）、多了不认识的字段
                     '{"sha":"' + SHA_A + '","result":"failed","result":"deployed","at":"' + TIME + '"}',
                     '{"sha":"' + SHA_B + '","sha":"' + SHA_A + '","result":"deployed","at":"' + TIME + '"}',
                     '{"sha":"' + SHA_A + '","result":"deployed","at":"' + TIME + '","at":"' + TIME + '"}',
                     '{"sha":"' + SHA_A + '","result":"deployed","at":"' + TIME + '","other":true}',
                     '{"sha":"' + SHA_A + '","result":"deployed","at":"' + TIME + '"} {"x":1}',
                     '{"sha":"' + SHA_A + '","result":"deployed","at":"' + TIME + '","note":NaN}'):
            with self.subTest(junk):
                (self.prod / "lock").write_text(json.dumps(self.LOCK))
                (self.prod / "record").write_text(junk + "\n")
                code, obj, verdict = self.run_fake("status")
                self.assertEqual((code, obj["ok"], obj["record"], verdict), (30, None, None, "unknown"))
                self.assertEqual(obj["live_sha"], self.fx.L)
                self.assertEqual(obj["lock"], {"held": True, **self.LOCK}, "读成了的线上版本和持锁人照常报")

    def test_ambiguous_lock_is_unreadable(self):
        # 锁文件同理：同一个键写了两次、多了不认识的字段，都算读不出，不能挑一个值报出去
        since = self.LOCK["since"]
        for junk in ('{"holder":"a","holder":"b","since":"' + since + '"}',
                     '{"holder":"a","since":"2020-01-01T00:00:00Z","since":"' + since + '"}',
                     '{"holder":"a","since":"' + since + '","pid":1}', '{"holder":"","since":"' + since + '"}',
                     '{"holder":"a"}', '[]', ''):
            with self.subTest(junk):
                (self.prod / "lock").write_text(junk)
                for argv in (["status"], ["plan", self.fx.D]):
                    code, obj, verdict = self.run_fake(*argv)
                    self.assertEqual((code, obj["lock"], verdict), (30, NO_LOCK, "unknown"))
                    self.assertEqual(obj["live_sha"], self.fx.L)

    def test_dangling_symlinks_are_unreadable_not_absent(self):
        # lock、record 是断掉的符号链接：文件「在」但读不到，不能当成「锁空着」「还没有记录」
        for name in ("lock", "record"):
            with self.subTest(name):
                os.symlink(self.prod / "no-such-target", self.prod / name)
                code, obj, verdict = self.run_fake("status")
                self.assertEqual((code, verdict), (30, "unknown"))
                self.assertEqual(obj["lock"] if name == "lock" else obj["record"], NO_LOCK if name == "lock" else None)
                (self.prod / name).unlink()
        code, obj, verdict = self.run_fake("status")
        self.assertEqual((code, verdict, obj["lock"]["held"]), (0, "ok", False))

    def test_status_reports_version_lock_and_record(self):
        record = {"sha": self.fx.A, "result": "failed", "at": TIME}
        (self.prod / "lock").write_text(json.dumps(self.LOCK))
        (self.prod / "record").write_text(json.dumps(record))
        code, obj, verdict = self.run_fake("status")
        self.assertEqual((code, verdict), (0, "ok"))
        self.assertEqual((obj["live_sha"], obj["lock"], obj["record"]), (self.fx.L, {"held": True, **self.LOCK}, record))

    def test_refuses_to_run_without_an_entry(self):
        with mock.patch.dict(os.environ):
            del os.environ["DEPLOY_CONTRACT_PROD"]
            for argv in (["status"], ["plan", self.fx.D], []):
                with self.subTest(argv=argv):
                    code, obj, verdict = self.run_fake(*argv)
                    self.assertEqual((code, verdict), (2, "usage"))

    def test_rollback_and_unknown_subcommands_are_usage_errors(self):
        for argv in (["rollback", self.fx.A], ["frobnicate"], ["deploy"], ["verify", "later", self.fx.L],
                     ["has_migrations", self.fx.L]):
            with self.subTest(argv=argv):
                before = dc.snapshot(self.prod)
                code, obj, verdict = self.run_fake(*argv)
                self.assertEqual((code, verdict, obj["touched"]), (2, "usage", False))
                self.assertEqual(dc.snapshot(self.prod), before)
        self.assertNotIn("rollback", compliant.OPS)
        self.assertFalse(hasattr(compliant.FakeDeploy, "op_rollback"))

    def test_deploy_writes_live_version_record_and_releases_the_lock(self):
        code, obj, verdict = self.run_fake("deploy", self.fx.D)
        self.assertEqual((code, verdict, obj["touched"], obj["live_sha"]), (0, "ok", True, self.fx.D))
        self.assertEqual((self.prod / "live_sha").read_text().strip(), self.fx.D)
        record = json.loads((self.prod / "record").read_text())
        self.assertEqual((record["sha"], record["result"], obj["record"]), (self.fx.D, "deployed", record))
        self.assertFalse((self.prod / "lock").exists())

    def test_deploy_refuses_before_locking_when_production_is_not_the_approved_version(self):
        before = dc.snapshot(self.prod)
        with mock.patch.object(compliant.FakeDeploy, "acquire_lock", side_effect=AssertionError("不该加锁")):
            code, obj, verdict = self.run_fake("deploy", self.fx.D, "--expect-live", self.fx.A)
        self.assertEqual((code, verdict, obj["touched"], obj["phase"]), (10, "refused", False, "precheck"))
        self.assertIs(self.oks(obj)["live_expected"], False)
        self.assertEqual(dc.snapshot(self.prod), before)

    def test_real_write_errors_still_end_with_a_contract_result(self):
        # 第三轮审查第 3 项：文件系统真的报错（不是注入）时也要给最后一行 JSON。
        # LES-270：起跑前 record 就是个目录时，锁内复核上一条记录就判得出，在动生产之前停下：没动生产，锁放掉
        (self.prod / "record").mkdir()
        code, obj, verdict = self.run_fake("deploy", self.fx.D)
        self.assertEqual((code, verdict, obj["touched"], obj["record"]), (30, "unknown", False, None))
        self.assertIs(self.oks(obj)["previous_record"], None)
        self.assertEqual((self.prod / "live_sha").read_text().strip(), self.fx.L)
        self.assertFalse((self.prod / "lock").exists(), "确定没动生产，锁放掉")
        (self.prod / "record").rmdir()
        (self.prod / "live_sha").write_text(self.fx.L + "\n")
        self.prod.chmod(0o555)
        try:
            code, obj, verdict = self.run_fake("deploy", self.fx.D)
        finally:
            self.prod.chmod(0o755)
        self.assertEqual((code, verdict), (30, "unknown"))

    def test_unexpected_errors_still_end_with_a_contract_result(self):
        # 没料到的错（不是读生产失败那一类）也不能光秃秃地崩掉：照样给最后一行 JSON，按未知报
        def boom(*_):
            raise RuntimeError("没料到的错")

        for argv, method in ((["status"], "read_live"), (["status"], "read_record"), (["plan", self.fx.D], "read_lock"),
                             (["plan", self.fx.D], "prechecks")):
            with self.subTest(argv=argv[0], method=method), mock.patch.object(compliant.FakeDeploy, method, boom):
                code, obj, verdict = self.run_fake(*argv)
                self.assertEqual((code, obj["ok"], obj["touched"], verdict), (30, None, False, "unknown"))

    def test_bad_test_environment_is_a_usage_error_not_a_crash(self):
        for value in ("abc", "", "0", "-3", "nan"):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"DEPLOY_CONTRACT_DEADLINE_S": value}):
                code, obj, verdict = self.run_fake("status")
                self.assertEqual((code, verdict), (2, "usage"))

    def test_unreachable_production_never_reports_a_free_lock(self):
        # 假生产目录都不存在（相当于主机连不上）：lock 文件「不在」不能当成「锁空着」
        missing = Path(self._tmp.name) / "no-such-prod"
        with mock.patch.dict(os.environ, {"DEPLOY_CONTRACT_PROD": str(missing)}):
            for argv in (["status"], ["plan", self.fx.D]):
                with self.subTest(argv=argv[0]):
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                        code = compliant.FakeDeploy().main(argv)
                    obj, _ = dc.parse_last_line(out.getvalue().encode())
                    self.assertEqual((code, obj["live_sha"], obj["lock"]), (30, None, NO_LOCK))
                    self.assertEqual(dc.judge(code, out.getvalue().encode())[0], "unknown")
        self.assertFalse(missing.exists())

    def test_files_that_are_directories_are_unreadable_not_a_crash(self):
        for name in ("live_sha", "lock", "record"):
            with self.subTest(name):
                path = self.prod / name
                saved = path.read_bytes() if path.exists() else None
                if saved is not None:
                    path.unlink()
                path.mkdir()
                code, obj, verdict = self.run_fake("status")
                self.assertEqual((code, verdict), (30, "unknown"))
                path.rmdir()
                if saved is not None:
                    path.write_bytes(saved)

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
        code, obj, verdict = self.run_fake("status")
        self.assertEqual((code, obj["lock"]["held"], obj["live_sha"], verdict), (30, None, self.fx.L, "unknown"))

    def test_plan_refuses_when_production_is_not_the_approved_version(self):
        # LES-202：带 --expect-live 时，线上不是批准时那一版就拒绝（退出 10），别的闸照常判、照常报
        code, obj, verdict = self.run_fake("plan", self.fx.D, "--expect-live", self.fx.L)
        self.assertEqual((code, verdict, self.oks(obj)["live_expected"]), (0, "ok", True))
        for approved in (self.fx.A, self.fx.missing):
            with self.subTest(approved=approved):
                code, obj, verdict = self.run_fake("plan", self.fx.D, "--expect-live", approved)
                self.assertEqual((code, verdict, obj["touched"], obj["live_sha"]), (10, "refused", False, self.fx.L))
                self.assertEqual(self.oks(obj), {"descendant": True, "default_branch": True, "migrations": True,
                                                 "lock": True, "live_expected": False})
        (self.prod / "live_sha").write_text("unknown\n")
        code, obj, verdict = self.run_fake("plan", self.fx.D, "--expect-live", self.fx.L)
        self.assertEqual((code, verdict, self.oks(obj)["live_expected"]), (30, "unknown", None))

    def test_plan_without_expect_live_is_unchanged(self):
        code, obj, verdict = self.run_fake("plan", self.fx.D)
        self.assertEqual((code, verdict), (0, "ok"))
        self.assertNotIn("live_expected", self.oks(obj))

    def test_malformed_expect_live_is_a_usage_error(self):
        live, target = self.fx.L, self.fx.D
        for argv in (["plan", target, "--expect-live"], ["plan", target, "--expect-live", live[:7]],
                     ["plan", target, "--expect-live", live.upper()], ["plan", target, "--expect-live", "main"],
                     ["plan", target, "--expect-live", live, "--expect-live", live],
                     ["plan", "--expect-live", live, target], ["plan", target, f"--expect-live={live}"],
                     ["plan", target, "--expect", live], ["status", "--expect-live", live]):
            with self.subTest(argv=argv):
                code, obj, verdict = self.run_fake(*argv)
                self.assertEqual((code, verdict), (2, "usage"))
                self.assertEqual([obj[k] for k in ("live_sha", "target_sha")], [None, None])

    def test_same_version_plan_is_refused(self):
        code, obj, verdict = self.run_fake("plan", self.fx.L)
        self.assertEqual((code, verdict), (10, "refused"))
        self.assertIs(self.oks(obj)["descendant"], False)

    def test_unknown_results_still_report_what_was_read(self):
        code, obj, _ = self.run_fake("plan", self.fx.missing)
        self.assertEqual((code, obj["live_sha"], obj["lock"]["held"]), (30, self.fx.L, False))

    def test_usage_errors_carry_no_values(self):
        (self.prod / "lock").write_text(json.dumps(self.LOCK))
        for argv in (["plan"], ["plan", "main"], ["plan", self.fx.D[:7]], ["status", "x"], ["nope"], []):
            with self.subTest(argv=argv):
                code, obj, verdict = self.run_fake(*argv)
                self.assertEqual((code, verdict), (2, "usage"))
                self.assertNotIn("base_sha", obj)
                self.assertEqual([obj[k] for k in ("live_sha", "target_sha", "phase", "record")], [None] * 4)
                self.assertEqual(obj["lock"], NO_LOCK)

    def test_every_single_read_failing_keeps_the_other_values(self):
        """status 要读三样、plan 要读两样：让其中任意一样、任意两样读失败，剩下读成了的都照常报。"""
        record = {"sha": self.fx.A, "result": "deployed", "at": TIME}
        (self.prod / "lock").write_text(json.dumps(self.LOCK))
        (self.prod / "record").write_text(json.dumps(record))
        want = {"live_sha": self.fx.L, "lock": {"held": True, **self.LOCK}, "record": record}
        readers = {"live_sha": "read_live", "lock": "read_lock", "record": "read_record"}

        def boom(*_):
            raise compliant.ProdError("这一样读不出")

        for argv, fields in ((["status"], ("live_sha", "lock", "record")), (["plan", self.fx.D], ("live_sha", "lock"))):
            for mask in range(1, 2 ** len(fields)):
                broken = [f for i, f in enumerate(fields) if mask >> i & 1]
                with self.subTest(argv=argv[0], broken=broken), contextlib.ExitStack() as stack:
                    for name in broken:
                        stack.enter_context(mock.patch.object(compliant.FakeDeploy, readers[name], boom))
                    code, obj, verdict = self.run_fake(*argv)
                    self.assertEqual((code, obj["ok"], verdict), (30, None, "unknown"))
                    for name in fields:
                        if name in broken:
                            self.assertEqual(obj[name], NO_LOCK if name == "lock" else None)
                        else:
                            self.assertEqual(obj[name], want[name], f"{name} 读成了，要照常报")


class PartialReadTest(unittest.TestCase):
    """一次读失败不影响别的字段：整体是未知（30），但读成了的线上版本、锁照常报出来，不能因为另一样没读成就一起抹掉。"""

    LOCK = {"holder": "runner-7", "since": "2026-12-17T08:00:00Z"}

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

    def run_fake(self, *argv: str) -> tuple:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = compliant.FakeDeploy().main(list(argv))
        stdout = out.getvalue().encode()
        obj, err = dc.parse_last_line(stdout)
        self.assertEqual(err, "")
        problems = dc.shape_problems(obj) or dc.consistency_problems(obj, code) or dc.op_problems(obj, code)
        self.assertEqual(problems, [], "合规假实现的输出自己要合规")
        self.assertEqual(dc.judge(code, stdout)[0], "unknown")
        return code, obj

    def oks(self, obj: dict) -> dict:
        return {c["name"]: c["ok"] for c in obj["checks"]}

    def test_status_with_a_broken_record_still_reports_version_and_lock(self):
        (self.prod / "lock").write_text(json.dumps(self.LOCK))
        (self.prod / "record").write_text("not JSON\n")
        code, obj = self.run_fake("status")
        self.assertEqual((code, obj["ok"], obj["record"]), (30, None, None))
        self.assertEqual(obj["live_sha"], self.fx.L, "线上版本读成了，照常报")
        self.assertEqual(obj["lock"], {"held": True, **self.LOCK}, "锁读成了，照常报")

    def test_status_with_a_broken_lock_still_reports_version_and_record(self):
        record = {"sha": self.fx.A, "result": "deployed", "at": "2026-12-16T01:02:03Z"}
        (self.prod / "lock").write_bytes(b"\x00\xff not json\n")
        (self.prod / "record").write_text(json.dumps(record) + "\n")
        code, obj = self.run_fake("status")
        self.assertEqual((code, obj["lock"]["held"]), (30, None))
        self.assertEqual((obj["live_sha"], obj["record"]), (self.fx.L, record))

    def test_status_with_an_unreadable_version_still_reports_the_lock(self):
        (self.prod / "live_sha").write_text("unknown\n")
        (self.prod / "lock").write_text(json.dumps(self.LOCK))
        code, obj = self.run_fake("status")
        self.assertEqual((code, obj["live_sha"]), (30, None))
        self.assertEqual(obj["lock"], {"held": True, **self.LOCK})

    def test_plan_with_a_broken_lock_still_reports_version_and_decides_the_git_checks(self):
        (self.prod / "lock").write_bytes(b"\x00\xff not json\n")
        code, obj = self.run_fake("plan", self.fx.D)
        self.assertEqual((code, obj["live_sha"], obj["lock"]["held"]), (30, self.fx.L, None))
        oks = self.oks(obj)
        self.assertEqual((oks["descendant"], oks["default_branch"], oks["migrations"], oks["lock"]),
                         (True, True, True, None), "git 判得出的照常判，只有锁那一项是 null")

    def test_plan_with_an_unreadable_version_still_reports_the_lock(self):
        (self.prod / "live_sha").write_text("")
        (self.prod / "lock").write_text(json.dumps(self.LOCK))
        code, obj = self.run_fake("plan", self.fx.D)
        self.assertEqual((code, obj["live_sha"]), (30, None))
        self.assertEqual(obj["lock"], {"held": True, **self.LOCK})
        oks = self.oks(obj)
        self.assertEqual((oks["descendant"], oks["migrations"], oks["lock"]), (None, None, False))


class NoWriteCommandsTest(HostedCase):
    """契约测试只跑 status 和 plan：任何组合下都不会去执行被测命令的 deploy、verify、has_migrations（也没有 rollback）。"""

    ALLOWED = {"status", "plan"}

    def first_args(self, log: Path) -> list:
        return [(l.split() or [""])[0] for l in logged(log)]

    def test_no_combination_of_groups_ever_runs_a_write_or_unlisted_subcommand(self):
        fx = dc.Fixture(self.tmp / "fixture")
        body = f'exec "{COMPLIANT}" "$@"\n'
        groups = dc.GROUPS
        combos = [tuple(g for i, g in enumerate(groups) if mask >> i & 1) for mask in range(1, 2 ** len(groups))]
        self.assertEqual(len(combos), 15)
        total = 0
        for combo in combos:
            with self.subTest(groups=combo):
                command, log = recorder(self.tmp, body)
                log.unlink(missing_ok=True)
                checker = dc.Checker(command, self.tmp, deadline=8, groups=combo, fixture=fx)
                checker.run()
                self.assertEqual([str(f) for f in checker.failures], [])
                ran = self.first_args(log)
                total += len(ran)
                self.assertGreater(len(ran), 2)
                self.assertEqual(len(ran), len(checker.calls), "日志里的调用数和契约测试自己记的对得上")
                self.assertEqual(set(ran) - self.ALLOWED, set(), "只许出现 status 和 plan")
                for name in ("deploy", "verify", "has_migrations", "rollback"):
                    self.assertNotIn(name, " ".join(logged(log)).split())
        self.assertGreater(total, 150)

    def test_groups_are_read_only(self):
        self.assertEqual(set(dc.GROUPS), {"status", "plan", "usage", "expect_live"})
        self.assertEqual(dc.RUN_OPS, ("status", "plan"))
        for name in ("deploy", "verify", "has_migrations", "rollback"):
            with self.subTest(name):
                command, log = recorder(self.tmp, "exit 0\n")
                log.unlink(missing_ok=True)
                with self.assertRaises(dc.SetupError):
                    dc.Checker(command, self.tmp, groups=("status", name)).run()
                self.assertEqual(logged(log), [], "测试组写错时一条命令都不发")

    def test_checker_refuses_to_start_anything_but_status_and_plan(self):
        # 写死在起进程的那一处：就算以后有人加了场景，也发不出别的子命令
        command, log = recorder(self.tmp, "exit 0\n")
        checker = dc.Checker(command, self.tmp, deadline=5, fixture=dc.Fixture(self.tmp / "fixture"))
        checker._tmp = self.tmp
        checker._home = self.tmp
        for args in (["deploy", "a" * 40], ["verify", "immediate", "a" * 40], ["has_migrations", "a" * 40, "b" * 40],
                     ["rollback", "a" * 40], ["frobnicate"], ["--help"], []):
            with self.subTest(args=args), self.assertRaises(AssertionError):
                checker._call("不该发出去的调用", args)
        self.assertEqual(logged(log), [])
        self.assertEqual(checker.calls, [])
        checker._call("可以发的调用", ["status"])
        self.assertEqual(logged(log), ["status"])

    def test_the_only_place_that_starts_a_process_is_guarded(self):
        source = SCRIPT.read_text(encoding="utf-8")
        checker = source[source.index("class Checker:"):source.index("# ---------------------------------------------------------------------------- 命令行")]
        self.assertEqual(checker.count("subprocess.Popen("), 1, "Checker 里只有 _start 一处起进程")
        for other in ("subprocess.run", "subprocess.call", "subprocess.check_", "os.system", "os.exec", "os.spawn",
                      "os.popen"):
            self.assertNotIn(other, checker)
        # 不在隔离容器里时只放行只读子命令，这一条在起进程之前
        self.assertLess(checker.index("self.sandbox is None and (not args or args[0] not in RUN_OPS)"),
                        checker.index("subprocess.Popen("))
        after_checker = source[source.index("# ---------------------------------------------------------------------------- 命令行"):]
        self.assertNotIn("subprocess", after_checker)

    def test_a_command_that_is_not_wired_only_ever_sees_status(self):
        for body in ("exit 0\n", "exit 2\n", "echo '{}'\nexit 30\n"):
            with self.subTest(body=body):
                command, log = recorder(self.tmp, body)
                log.unlink(missing_ok=True)
                dc.Checker(command, self.tmp, deadline=5).run()
                self.assertEqual(set(self.first_args(log)), {"status"})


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

    def test_repeated_timeouts_stop_the_run(self):
        # 握手那两次照常，之后每次调用都挂住：超时满三次就不往下跑了
        count = self.tmp / "count"
        body = (f'echo x >> "{count}"\nif [ "$(wc -l < "{count}")" -le 2 ]; then exec "{COMPLIANT}" "$@"; fi\n'
                'sleep 300\n')
        checker = dc.Checker(self.script("hangs", body), self.tmp, deadline=1)
        checker.run()
        timeouts = [c for c in checker.calls if c.timed_out]
        self.assertEqual(len(timeouts), dc.MAX_DEADLINE_HITS)
        self.assertIs(checker.calls[-1], timeouts[-1], "第三次超时之后不再往下跑")
        self.assertEqual({f.rule for f in checker.failures}, {"deadline"})

    def test_a_checker_can_be_run_twice(self):
        checker = dc.Checker(COMPLIANT, self.tmp, deadline=20, groups=("usage",))
        for _ in range(2):
            self.assertEqual([str(f) for f in checker.run()], [])
            self.assertEqual(len(checker.calls), 9)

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
                         "status usage", "--op-timeout", "20")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("全部通过", p.stdout)

    def test_run_exits_one_and_names_the_rule_for_a_bad_fake(self):
        p = self.run_cli("run", "--command", "tests/deploy_contract_fakes/bad_no_migration_check.py", "--groups",
                         "plan,usage", "--op-timeout", "20")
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
            "写路径的组（本契约测试不跑）": ["--command", "tests/deploy_contract_fakes/compliant.py", "--groups", "status deploy"],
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

    def test_judge_takes_the_approved_live_version(self):
        # LES-202：调用方给被测命令带了 --expect-live，判读也带同一个值
        expected = [{"name": "live_expected", "ok": True, "detail": ""}]
        with tempfile.TemporaryDirectory() as tmp:
            plain, checked = Path(tmp) / "plain", Path(tmp) / "checked"
            plain.write_bytes(line(VALID))
            checked.write_bytes(line(valid(checks=guards() + expected)))
            for want, path, extra in (((0, "ok"), checked, ["--expect-live", SHA_A]),
                                      ((30, "unknown"), checked, ["--expect-live", "c" * 40]),
                                      ((30, "unknown"), plain, ["--expect-live", SHA_A]),
                                      ((30, "unknown"), checked, []),
                                      ((0, "ok"), plain, [])):
                with self.subTest(path=path.name, extra=extra):
                    p = subprocess.run([sys.executable, "-I", str(SCRIPT), "judge", "--exit-code", "0",
                                        "--stdout-file", str(path), *extra], capture_output=True, text=True, check=False)
                    self.assertEqual((p.returncode, json.loads(p.stdout)["verdict"]), want, p.stdout)
            # 给两次就是写错了：不能悄悄取最后一个
            p = subprocess.run([sys.executable, "-I", str(SCRIPT), "judge", "--exit-code", "0", "--stdout-file",
                                str(checked), "--expect-live", "c" * 40, "--expect-live", SHA_A],
                               capture_output=True, text=True, check=False)
            self.assertEqual(p.returncode, 2, p.stdout + p.stderr)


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


class SandboxLabelTest(unittest.TestCase):
    """--sandbox-label：这次运行起的每个容器都带上同一个标签，工作流结束时按标签清掉没删干净的容器。"""

    def argv(self, **kwargs) -> list:
        sandbox = dc.Sandbox("deploy-contract-sandbox:test", ROOT, **kwargs)
        sandbox.user, sandbox.gid = "1000:1000", 1000
        return sandbox.argv("deploy-contract-x", [], ROOT, {}, ["true"])

    def test_every_container_carries_the_label(self):
        argv = self.argv(label="deploy-contract.job=ab")
        self.assertEqual(argv[argv.index("--label") + 1], "deploy-contract.job=ab")
        self.assertLess(argv.index("--label"), argv.index("deploy-contract-sandbox:test"))
        self.assertNotIn("--label", self.argv())

    def test_cli_passes_the_label_to_the_sandbox(self):
        seen = []
        real = dc.Sandbox.__init__

        def spy(sandbox, *args, **kwargs):
            seen.append(kwargs.get("label", ""))
            real(sandbox, *args, **kwargs)

        with mock.patch.object(dc.Sandbox, "__init__", spy), mock.patch.object(dc.Checker, "run", return_value=[]), \
                contextlib.redirect_stdout(io.TextIOWrapper(io.BytesIO(), encoding="utf-8")):
            for extra, want in ((["--sandbox-label", "deploy-contract.job=ab"], "deploy-contract.job=ab"), ([], "")):
                code = dc.main(["run", "--command", "compliant.py", "--cwd", str(FAKES), "--sandbox-image", "img",
                                *extra])
                self.assertEqual((code, seen.pop()), (0, want))


class WiringTest(unittest.TestCase):
    """可复用工作流和 self-check 的接线：把工作流里那段脚本真的跑一遍，看每个输入是不是都传到了契约测试。"""

    STEP = "跑 deploy/v1 契约测试"

    def run_step(self, **inputs: str) -> subprocess.CompletedProcess:
        env_map, script = step(workflow("deploy-contract.yml"), self.STEP)
        defaults = {"command": "", "working-directory": ".", "migration-path": dc.DEFAULT_MIGRATION_PATH,
                    "groups": " ".join(dc.SANDBOX_GROUPS), "op-timeout": "20"}
        values = {**defaults, **inputs}
        env = {**os.environ, **HOSTED, "DEPLOY_CONTRACT_TOOL": str(SCRIPT), "DEPLOY_CONTRACT_IMAGE": sandbox_image(self)}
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
        p = self.run_step(**fake, groups="usage")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("测试组 usage。", p.stdout)
        self.assertNotIn("plan：", p.stdout)
        p = self.run_step(**fake, groups="no-such-group")
        self.assertEqual(p.returncode, 2, "groups 没传进去的话会按默认值全跑、退出 0")
        p = self.run_step(**fake, groups="plan", **{"migration-path": "../outside.sql"})
        self.assertEqual(p.returncode, 2, "migration-path 没传进去的话会用默认路径、退出 0")
        p = self.run_step(**fake, groups="status", **{"op-timeout": "0"})
        self.assertEqual(p.returncode, 2, "op-timeout 没传进去的话会用默认期限、退出 0")

    def test_reusable_workflow_is_locked_down(self):
        text = workflow("deploy-contract.yml")
        self.assertIn("workflow_call:", text)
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

    def test_runs_on_is_an_input_that_defaults_to_the_hosted_runner(self):
        # LES-272：托管机停用时私有仓要能指到自托管；不传时和以前一样跑 GitHub 托管机，按 sha 钉住的旧调用方不受影响
        text = workflow("deploy-contract.yml")
        found = re.search(r"(?m)^      runs-on:\n((?:        .*\n)+)", text)
        self.assertIsNotNone(found, "要有 runs-on 输入")
        spec = found.group(1)
        self.assertIn("type: string", spec)
        self.assertIn("""default: '"ubuntu-latest"'""", spec)
        self.assertNotIn("required: true", spec)
        self.assertRegex(text, r"(?m)^    runs-on: \$\{\{ fromJSON\(inputs\.runs-on\) \}\}$")

    def fake_docker(self, tmp: Path, ps_output: str = "", build_output: str = "", ps_exit: int = 0) -> tuple:
        """一个只记参数的假 docker。返回 (bin 目录, 日志路径)。"""
        bin_dir, log = tmp / "bin", tmp / "docker.log"
        bin_dir.mkdir()
        (bin_dir / "docker").write_text(
            "#!/bin/bash\nprintf '%s\\n' \"$*\" >> \"$DOCKER_LOG\"\n"
            f"if [ \"$1\" = ps ]; then printf '%s' {shlex.quote(ps_output)}; exit {ps_exit}; fi\n"
            f"if [ \"$1\" = build ]; then printf '%s' {shlex.quote(build_output)}; fi\n", encoding="utf-8")
        (bin_dir / "docker").chmod(0o755)
        return bin_dir, log

    def run_script(self, name: str, tmp: Path, bin_dir: Path, log: Path, **env: str) -> subprocess.CompletedProcess:
        _, script = step(workflow("deploy-contract.yml"), name)
        github_env = tmp / "github_env"
        github_env.touch()
        full = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "DOCKER_LOG": str(log),
                "GITHUB_ENV": str(github_env), "RUNNER_TEMP": str(tmp), **env}
        return subprocess.run(["bash", "-c", script], cwd=tmp, env=full, capture_output=True, text=True, check=False)

    def build_sandbox_image(self, tmp: Path, build_output: str) -> tuple:
        (tmp / "deploy-contract-tool").mkdir()
        dockerfile = tmp / "deploy-contract-tool" / "deploy_contract_sandbox.Dockerfile"
        dockerfile.write_bytes(dc.SANDBOX_DOCKERFILE.read_bytes())
        bin_dir, log = self.fake_docker(tmp, build_output=build_output)
        p = self.run_script("建隔离容器的镜像", tmp, bin_dir, log)
        return p, log, (tmp / "github_env").read_text().splitlines()

    def test_sandbox_runs_on_the_image_id_this_job_built(self):
        # 自托管机上几个 job 共用一个 docker daemon：跑容器只认这次 build 出来的镜像 ID，而且不打标签。
        # 同一份 Dockerfile 的两次构建打同一个标签时，containerd 存储下后一次会让前一次的镜像 ID 找不到
        image_id = "sha256:" + "ab" * 32
        with tempfile.TemporaryDirectory() as tmp:
            p, log, env_lines = self.build_sandbox_image(Path(tmp), image_id + "\n")
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(log.read_text().split(), ["build", "-q", "-"])
            self.assertEqual([l for l in env_lines if l.startswith("DEPLOY_CONTRACT_IMAGE=")],
                             [f"DEPLOY_CONTRACT_IMAGE={image_id}"])
            labels = [l for l in env_lines if l.startswith("DEPLOY_CONTRACT_LABEL=")]
            self.assertEqual(len(labels), 1)
            self.assertRegex(labels[0], r"^DEPLOY_CONTRACT_LABEL=deploy-contract\.job=[0-9a-f]{16}$")

    def test_build_without_an_image_id_stops_the_job(self):
        # 拿不到镜像 ID 就不能退回按标签跑：那正是会跑到别的 job 镜像上的情形
        for output in ("", "deploy-contract-sandbox:x\n", "sha256:" + "ab" * 31 + "\n"):
            with self.subTest(output=output), tempfile.TemporaryDirectory() as tmp:
                p, _, env_lines = self.build_sandbox_image(Path(tmp), output)
                self.assertNotEqual(p.returncode, 0)
                self.assertFalse([l for l in env_lines if l.startswith("DEPLOY_CONTRACT_IMAGE=")])

    def test_leftover_containers_of_this_job_are_removed_even_on_failure(self):
        # 自托管机复用：被取消、超时的那次留下的容器按这个 job 的标签删掉，别的 job 的容器不碰
        text = workflow("deploy-contract.yml")
        cleanup = re.search(r"- name: 删掉这个 job 留下的容器\n\s+if: \$\{\{ always\(\) \}\}\n", text)
        self.assertIsNotNone(cleanup, "清理容器的步骤要 if: always()")
        _, run = step(text, self.STEP)
        self.assertIn('--sandbox-label "$DEPLOY_CONTRACT_LABEL"', run)
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            bin_dir, log = self.fake_docker(tmp, ps_output="c1\nc2\n")
            p = self.run_script("删掉这个 job 留下的容器", tmp, bin_dir, log, DEPLOY_CONTRACT_LABEL="deploy-contract.job=ab")
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(log.read_text().splitlines(),
                             ["ps -aq --filter label=deploy-contract.job=ab", "rm -f c1 c2"])
            log.unlink()
            p = self.run_script("删掉这个 job 留下的容器", tmp, bin_dir, log, DEPLOY_CONTRACT_LABEL="")
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertFalse(log.exists(), "没有标签（镜像都没建成）就什么都不删")

    def test_container_cleanup_fails_when_docker_cannot_list_them(self):
        # 列不出容器（连不上 docker）时不能当成「没有容器」悄悄成功：留下的容器没人知道
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            bin_dir, log = self.fake_docker(tmp, ps_output="c1\n", ps_exit=1)
            p = self.run_script("删掉这个 job 留下的容器", tmp, bin_dir, log, DEPLOY_CONTRACT_LABEL="deploy-contract.job=ab")
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("::error::", p.stdout + p.stderr)
            self.assertEqual(log.read_text().splitlines(), ["ps -aq --filter label=deploy-contract.job=ab"])

    def test_stale_tool_checkout_is_removed_before_checking_out(self):
        # 自托管机复用工作区：上次中途退出留下的稀疏检出先删掉，再检出
        text = workflow("deploy-contract.yml")
        names = re.findall(r"- name: (.+)", text)
        self.assertLess(names.index("清掉上次留下的检出"), names.index("取契约测试脚本（本工作流同一提交的 .github/scripts）"))
        _, script = step(text, "清掉上次留下的检出")
        self.assertIn("rm -rf .deploy-contract-tool", script)

    def test_pull_request_tests_the_merge_commit(self):
        # LES-207：pull_request 下检出 GitHub 生成的合并提交（github.sha），不是 PR head；push、workflow_dispatch 不变
        text = workflow("deploy-contract.yml")
        checkout = re.search(r"- name: 检出被测仓\n(?:\s+.*\n)*?\s+ref: (.+)\n", text)
        self.assertEqual(checkout.group(1).strip(), "${{ github.sha }}")
        self.assertNotIn("pull_request.head.sha ||", text)
        env_map, script = step(text, "核对测的是哪个提交")
        self.assertEqual(env_map, {"EVENT": "${{ github.event_name }}", "MERGE_SHA": "${{ github.sha }}",
                                   "PR_HEAD": "${{ github.event.pull_request.head.sha }}"})
        with tempfile.TemporaryDirectory() as tmp:
            repo, summary = Path(tmp) / "repo", Path(tmp) / "summary"
            git = lambda *args: subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                                               check=True).stdout.strip()
            repo.mkdir()
            git("init", "-q", "-b", "main")
            git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "base")
            git("checkout", "-q", "-b", "pr")
            git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "pr head")
            head = git("rev-parse", "HEAD")
            git("checkout", "-q", "main")
            git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "main 往前走了")
            main = git("rev-parse", "HEAD")
            git("-c", "user.name=t", "-c", "user.email=t@t", "merge", "-q", "--no-ff", "-m", "merge", "pr")
            merge = git("rev-parse", "HEAD")

            def run(at: str, event: str, merge_sha: str, pr_head: str) -> subprocess.CompletedProcess:
                git("checkout", "-q", "--detach", at)
                summary.write_text("")
                env = {**os.environ, "EVENT": event, "MERGE_SHA": merge_sha, "PR_HEAD": pr_head,
                       "GITHUB_STEP_SUMMARY": str(summary)}
                return subprocess.run(["bash", "-c", script], cwd=repo, env=env, capture_output=True, text=True,
                                      check=False)

            p = run(merge, "pull_request", merge, head)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertIn(f"测的是合并提交 {merge}：PR head {head} 合进 base {main}", summary.read_text())
            for name, args in {"检出的是 PR head（以前的做法）": (head, "pull_request", merge, head),
                               "合并提交的第二个父提交不是 PR head": (merge, "pull_request", merge, main),
                               "检出的不是 github.sha": (main, "pull_request", merge, head)}.items():
                with self.subTest(name):
                    p = run(*args)
                    self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                    self.assertIn("::error::", p.stdout)
            for event in ("push", "workflow_dispatch"):
                with self.subTest(event):
                    p = run(main, event, main, "")
                    self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                    self.assertIn(f"测的是 {event} 事件的提交 {main}", summary.read_text())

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
