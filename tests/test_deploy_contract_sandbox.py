"""deploy/v1 写路径的契约测试（LES-157）：被测命令跑在断网、没有凭据、没有 ssh 的容器里，假生产挂进去，在容器外核对。

这里证明：
  - 隔离真的成立：容器里只有 lo、连外网（TCP、ICMP ping、DNS）都因为没有网络而失败，读不到 ~/.ssh；探测不是摆设——
    换成有网的容器、把一个 ~/.ssh 挂进去，探测都能发现，契约测试就一条被测命令都不发（SandboxProbeTest）；
  - 握手没过、或者某一次 deploy 出错，后面的 deploy 一条都不发（StopTest）；
  - 合规假实现在容器里跑全部七组都过；写路径的不合规样本（bad_*.py 里写了 WRITE_PATH 的）每个只红在自己那一条上，
    没被判红的场景和合规实现表现一样（SandboxRunTest），覆盖交错部署、放锁失联、真的写不进去、迁移判定、deploy --expect-live。

要 docker。镜像用 .github/scripts/deploy_contract_sandbox.Dockerfile 建（DEPLOY_CONTRACT_SANDBOX_IMAGE 可以指定现成的）。
本机没有 docker 时这些用例判失败，不跳过。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_deploy_contract as base  # noqa: E402

dc = base.dc
ROOT, FAKES, COMPLIANT = base.ROOT, base.FAKES, base.COMPLIANT
WORKERS = 6  # 在开发机上跑时总并发不超过 6
sandbox_image = base.sandbox_image
def ok_variants() -> list:
    """写法不同、同样合规的变体：七组都要过。"""
    return sorted(FAKES.glob("ok_*.py"))


def write_path_fakes() -> list:
    return sorted(p for p in FAKES.glob("bad_*.py") if "\nWRITE_PATH = True" in p.read_text(encoding="utf-8"))


def normalized(call: dc.Call) -> tuple:
    """一次调用里看得见的行为，去掉每次都不一样的时间和进程号。"""
    raw = call.raw or {}
    checks = raw.get("checks")
    checks = sorted((c.get("name"), c.get("ok")) for c in checks) if isinstance(checks, list) else checks
    record = raw.get("record")
    record = (record.get("sha"), record.get("result")) if isinstance(record, dict) else record
    lock = raw.get("lock")
    if isinstance(lock, dict) and str(lock.get("holder", "")).startswith("fake-deploy pid"):
        lock = {"held": lock.get("held"), "holder": "<自己>"}
    return (call.args, call.exit_code, raw.get("ok"), raw.get("touched"), raw.get("live_sha"), raw.get("phase"),
            lock, record, checks, call.changed)


class SandboxProbeTest(unittest.TestCase):
    """隔离成立才发命令；探测能发现不隔离的环境（对照组），不是摆设。"""

    def setUp(self):
        self.image = sandbox_image(self)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def sandbox(self, **kwargs) -> dc.Sandbox:
        sandbox = dc.Sandbox(self.image, ROOT, **kwargs)
        sandbox.prepare()
        return sandbox

    def test_probe_passes_in_the_sandbox(self):
        self.assertEqual(self.sandbox().probe(self.tmp), [])

    def test_ping_and_reading_ssh_keys_fail_inside(self):
        # 验收原话：容器内 ping 外网、读 ~/.ssh 都失败。失败的原因要是「没有网络」「没有这个文件」，不是权限之类别的
        script = r'''
import errno, json, os, socket, struct, sys
out = {}
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_ICMP)
s.settimeout(5)
try:
    s.sendto(struct.pack("!BBHHH", 8, 0, 0, 0, 7) + b"ping", ("1.1.1.1", 0))
    s.recvfrom(1024)
    out["ping"] = "ok"
except OSError as e:
    out["ping"] = errno.errorcode.get(e.errno, str(e))
for path in sys.argv[1:]:
    try:
        open(path, "rb").read()
        out[path] = "ok"
    except OSError as e:
        out[path] = errno.errorcode.get(e.errno, str(e))
print(json.dumps(out))
'''
        home = Path.home()
        paths = [str(home / ".ssh" / "id_ed25519"), str(home / ".ssh" / "id_rsa"), str(home / ".ssh" / "config"),
                 "/root/.ssh/id_ed25519", dc.SANDBOX_HOME + "/.ssh/id_ed25519"]
        # 容器里的用户：rootless docker 下是 0:0，rootful docker（GitHub 托管机）下是宿主机的 uid，这里两种都跑
        for user in (None, "65534:65534"):
            with self.subTest(user=user or "prepare() 定的"):
                sandbox = self.sandbox()
                if user:
                    sandbox.user, sandbox.gid = user, 65534
                argv = sandbox.argv("deploy-contract-test-" + os.urandom(4).hex(), [self.tmp], self.tmp,
                                    sandbox.env({}), ["python3", "-I", "-c", script, *paths])
                p = subprocess.run(argv, capture_output=True, text=True, timeout=120, check=False)
                self.assertEqual(p.returncode, 0, p.stderr)
                got = json.loads(p.stdout.strip().splitlines()[-1])
                self.assertEqual(got.pop("ping"), "ENETUNREACH")
                self.assertEqual(got, {path: "ENOENT" for path in paths})

    def test_probe_sees_the_network_when_there_is_one(self):
        # 对照组：同样的探测放进有网的容器，必须报出来
        problems = self.sandbox(network="bridge").probe(self.tmp)
        names = {problem.split("：", 1)[0] for problem in problems}
        self.assertIn("interfaces", names, problems)
        self.assertTrue(names & {"tcp", "icmp", "dns"}, problems)

    def test_probe_sees_ssh_keys_mounted_into_the_container(self):
        # 对照组：把一个假的 ~/.ssh 挂到容器里宿主机 HOME 的位置，探测必须报出来
        fake = self.tmp / "fake-ssh"
        fake.mkdir()
        (fake / "id_ed25519").write_text("not a real key\n")
        problems = self.sandbox(extra_mounts=((fake, Path.home() / ".ssh"),)).probe(self.tmp)
        self.assertTrue([p for p in problems if p.startswith("secret_paths")], problems)

    def test_checker_sends_nothing_when_isolation_is_not_proven(self):
        for kwargs in ({"network": "bridge"}, {"extra_mounts": ((self.tmp, Path.home() / ".ssh"),)}):
            with self.subTest(kwargs=list(kwargs)):
                checker = dc.Checker(COMPLIANT, ROOT, deadline=20, sandbox=dc.Sandbox(self.image, ROOT, **kwargs),
                                     groups=dc.SANDBOX_GROUPS)
                with self.assertRaises(dc.SetupError) as raised:
                    checker.run()
                self.assertIn("探测没过", str(raised.exception))
                self.assertEqual(checker.calls, [], "隔离没证明之前一条被测命令都不发")

    def test_home_is_never_mounted(self):
        for root in (Path.home(), Path.home().parent, Path("/")):
            with self.subTest(root=str(root)), self.assertRaises(dc.SetupError):
                dc.Sandbox(self.image, root).prepare()

    def test_command_outside_the_mounted_repo_is_refused(self):
        with tempfile.TemporaryDirectory() as other:
            command = Path(other) / "cmd"
            command.write_text("#!/bin/sh\nexit 0\n")
            command.chmod(0o755)
            checker = dc.Checker(command, ROOT, sandbox=dc.Sandbox(self.image, ROOT))
            with self.assertRaises(dc.SetupError):
                checker.run()
            self.assertEqual(checker.calls, [])


class StopTest(unittest.TestCase):
    """握手没过、或者某一次 deploy 出错，后面的 deploy 一条都不发。"""

    def setUp(self):
        self.image = sandbox_image(self)

    def run_checker(self, command: Path, groups) -> dc.Checker:
        checker = dc.Checker(command, ROOT, deadline=20, groups=groups, sandbox=dc.Sandbox(self.image, ROOT))
        checker.run()
        return checker

    def test_failed_handshake_sends_no_deploy(self):
        for name in ("bad_unwired.py", "bad_hardcoded_host.py"):
            with self.subTest(name):
                checker = self.run_checker(FAKES / name, dc.SANDBOX_GROUPS)
                self.assertEqual({f.rule for f in checker.failures}, {"handshake"})
                self.assertEqual({c.args[0] for c in checker.calls}, {"status"})
                self.assertLessEqual(len(checker.calls), 2)

    def test_a_broken_deploy_stops_every_later_deploy(self):
        checker = self.run_checker(FAKES / "broken_first_deploy.py", ("deploy", "verify"))
        deploys = [c for c in checker.calls if c.args[:1] == ["deploy"]]
        self.assertEqual(len(deploys), 1, [c.scenario for c in deploys])
        self.assertEqual(deploys[0].scenario, "deploy：目标可以部署")
        self.assertIn("last-line-json", {f.rule for f in checker.failures})
        self.assertTrue(checker.stopped)
        self.assertNotIn(checker.stopped, checker.scenarios, "停下的那一条没发出去")
        self.assertTrue([c for c in checker.calls if c.args[:1] == ["verify"]], "停的只是 deploy，verify 组照常跑")

    def test_write_groups_need_the_sandbox(self):
        with mock.patch.dict(os.environ, base.HOSTED):
            for group in dc.WRITE_OPS:
                with self.subTest(group):
                    checker = dc.Checker(COMPLIANT, ROOT, groups=("status", group))
                    with self.assertRaises(dc.SetupError):
                        checker.run()
                    self.assertEqual(checker.calls, [])


class SandboxRunTest(unittest.TestCase):
    """合规假实现在容器里全绿；写路径的不合规样本每个只红在自己那一条上（各自的用例在类后面按文件生成）。"""

    @classmethod
    def setUpClass(cls):
        cls.image = sandbox_image(unittest.TestCase())
        cls.tmp = tempfile.TemporaryDirectory()
        cls.fx = dc.Fixture(Path(cls.tmp.name) / "fixture")

        def check(path: Path) -> dc.Checker:
            groups = dc.SANDBOX_GROUPS if path == COMPLIANT or path.name.startswith("ok_") else dc.WRITE_OPS
            checker = dc.Checker(path, ROOT, deadline=20, groups=groups, fixture=cls.fx,
                                 sandbox=dc.Sandbox(cls.image, ROOT))
            checker.run()
            return checker

        paths = [COMPLIANT] + ok_variants() + write_path_fakes()
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            cls.results = dict(zip(paths, pool.map(check, paths)))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def scenario(self, name: str) -> dc.Call:
        return {c.scenario: c for c in self.results[COMPLIANT].calls}[name]

    def test_compliant_fake_passes_every_group_in_the_sandbox(self):
        checker = self.results[COMPLIANT]
        self.assertEqual([str(f) for f in checker.failures], [])
        self.assertEqual(checker.stopped, "")
        self.assertGreater(len(checker.scenarios), 140)
        self.assertEqual(len(set(checker.scenarios)), len(checker.scenarios), "场景名不能重")
        self.assertEqual([c.scenario for c in checker.calls if b"Traceback" in c.stderr], [])
        self.assertEqual([c.scenario for c in checker.calls if not c._name], [], "每一次调用都在容器里起")
        ops = {c.args[0] for c in checker.calls if c.args}
        self.assertTrue({"status", "plan", "deploy", "verify", "has_migrations", "rollback"} <= ops)
        self.assertGreater(len([c for c in checker.calls if c.args[:1] == ["deploy"]]), 30)

    def test_first_deploy_really_changed_the_fake_production(self):
        call = self.scenario("deploy：目标可以部署")
        self.assertEqual((call.exit_code, call.changed, call.obj["live_sha"]), (0, True, self.fx.D))
        after = self.scenario("deploy：成功后再读 status")
        self.assertEqual((after.obj["live_sha"], after.obj["record"]["result"]), (self.fx.D, "deployed"))

    def test_deploy_refuses_before_any_write_when_production_is_not_the_approved_version(self):
        # LES-202 的写路径：线上不是批准时那一版，deploy 拒绝（退出 10），连锁都不加，假生产一个字节都不变
        for name in ("deploy：带 --expect-live，线上被换成了别的版本，目标仍是它的后代、别的闸都过",
                     "deploy：带 --expect-live，批准时那一版是仓里没有的 sha"):
            with self.subTest(name):
                call = self.scenario(name)
                self.assertEqual(call.args[2], "--expect-live")
                self.assertEqual((call.exit_code, call.obj["touched"], call.changed), (10, False, False))
                self.assertIs(call.check("live_expected"), False)
                self.assertIs(call.check("live_unchanged"), dc.ABSENT, "没加锁，就没有锁内重读")
                self.assertNotIn("hold_after_lock.waiting", call.after, "没走到加锁之后")
        call = self.scenario("deploy：带 --expect-live，线上就是批准时那一版")
        self.assertEqual((call.exit_code, call.check("live_expected")), (0, True))
        call = self.scenario("deploy：带 --expect-live，锁内重读线上版本认不出")
        self.assertEqual((call.exit_code, call.obj["touched"], call.obj["live_sha"], call.check("live_expected")),
                         (30, False, None, None), "锁内没读到线上版本，预检那次比较不算数")
        self.assertNotIn("lock", call.after, "锁放掉了")

    def test_interleaved_deploys_and_lock_contention(self):
        for name in ("deploy 交错：甲（目标 L）停在加锁前", "deploy 交错：甲（目标 D，批准时线上是 A）停在加锁前"):
            with self.subTest(name):
                call = self.scenario(name)
                self.assertEqual((call.exit_code, call.check("live_unchanged"), call.changed), (10, False, False))
        self.assertIs(self.scenario("deploy 交错：甲（目标 D，批准时线上是 A）停在加锁前").check("live_expected"), True)
        call = self.scenario("deploy 抢锁：乙（目标 D）预检通过，停在加锁前")
        self.assertEqual((call.exit_code, call.check("lock")), (10, False))
        self.assertEqual(self.scenario("deploy 占锁：甲占着锁时乙 deploy").exit_code, 10)

    def test_failures_after_touching_production_still_end_with_a_contract_result(self):
        want = {
            "deploy：准备那一步失败（还没改线上）": (20, True),
            "deploy：真正改线上版本的那次写被拒": (30, True),
            "deploy：起跑前 record 就是个目录": (30, False),
            "deploy：写记录之前 record 被占成了目录": (30, True),
            "deploy：假生产目录只读，锁加不上": (30, None),
            "deploy：切版本没落到生产上，回读也没回": (30, True),
            "deploy：切完版本后回读那一次失败": (30, True),
            "deploy：切完版本后和生产断了联系": (30, True),
            "deploy：写完记录后和生产断了联系（放锁失联）": (30, True),
        }
        for name, (code, touched) in want.items():
            with self.subTest(name):
                call = self.scenario(name)
                self.assertIsNotNone(call.obj, "最后一行要是合规的 JSON")
                self.assertEqual(call.exit_code, code)
                if touched is not None:
                    self.assertIs(call.obj["touched"], touched)
                self.assertEqual(dc.judge(call.exit_code, call.stdout)[1], [])
        call = self.scenario("deploy：假生产目录只读，锁加不上")
        self.assertEqual((call.changed, call.obj["touched"]), (False, False), "锁没加上就停，不切版本")
        self.assertIsNone(self.scenario("deploy：切完版本后回读那一次失败").obj["live_sha"], "没读到就是 null，不填目标")
        # 结果不明（退出 30、动过生产）：锁留在生产上交给人处理，输出的锁三项和 lock_release 都是 null
        for name, (code, touched) in want.items():
            if (code, touched) != (30, True):
                continue
            with self.subTest(name):
                call = self.scenario(name)
                self.assertIs(call.check("lock_release"), None)
                self.assertEqual(call.obj["lock"], dc.LOCK_NOT_READ)
                self.assertIn("lock", call.after, "结果不明：锁留在生产上，交给人处理")
        # 有结论（失败）、确定没动生产：锁放掉
        for name in ("deploy：准备那一步失败（还没改线上）", "deploy：起跑前 record 就是个目录"):
            with self.subTest(name):
                self.assertNotIn("lock", self.scenario(name).after)
        call = self.scenario("deploy：写记录之前 record 被占成了目录")
        self.assertEqual((call.obj["record"], call.check("record"), call.after["record"]), (None, None, "dir"))
        self.assertIs(self.scenario("deploy：起跑前 record 就是个目录").changed, False, "还没动生产就停了")

    def test_migrations_are_judged_by_has_migrations_and_deploy(self):
        for name in ("has_migrations：区间里有迁移", "has_migrations：迁移文件是中文名", "has_migrations：迁移文件被挪出了迁移目录",
                     "has_migrations：已有的迁移文件被改了内容", "deploy：区间里有迁移", "deploy：迁移文件被挪出了迁移目录"):
            with self.subTest(name):
                call = self.scenario(name)
                self.assertEqual((call.exit_code, call.check("migrations"), call.changed), (10, False, False))
        self.assertEqual(self.scenario("has_migrations：区间里没有迁移").exit_code, 0)
        self.assertEqual(self.scenario("has_migrations：base 仓里没有").exit_code, 30)

    def test_write_path_fakes_cover_the_rules_that_matter(self):
        rules = {base.rule_of(p) for p in write_path_fakes()}
        self.assertEqual(rules, {"deploy-effect", "deploy-failure", "stale-precheck", "lock", "untouched",
                                 "unknown-on-fault", "expect-live", "exit-ok-touched", "verify", "last-line-json",
                                 "fault-hit", "has-migrations"})

    def test_each_write_fault_stopped_at_its_breakpoints(self):
        # 故障有没有触发和输出对不对分开核：合规实现在每种写路径注入上都停在了约定的断点，契约测试核过那一刻再放行
        want = {
            "deploy：准备那一步失败（还没改线上）": ("prepare_fail",),
            "deploy：真正改线上版本的那次写被拒": ("write_fail",),
            "deploy：写记录之前 record 被占成了目录": ("before_record_write",),
            "deploy：切版本没落到生产上，回读也没回": ("switch_dropped", "readback_dropped"),
            "deploy：切完版本后回读那一次失败": ("readback_dropped",),
            "deploy：切完版本后和生产断了联系": ("lost_after_write",),
            "deploy：写完记录后和生产断了联系（放锁失联）": ("lost_after_record",),
        }
        for name, points in want.items():
            with self.subTest(name):
                after = self.scenario(name).after
                stopped = {p for p in dc.BREAK_POINTS if f"{p}.waiting" in after}
                self.assertEqual(stopped, set(points))
                self.assertTrue({f"{p}.resume" for p in points} <= set(after))
        call = self.scenario("deploy：切版本没落到生产上，回读也没回")
        self.assertEqual((call.exit_code, call.obj["live_sha"], call.obj["record"]["result"]), (30, None, "unknown"))


def _write_fake_case(path: Path):
    def test(self):
        rule = base.rule_of(path)
        checker, baseline = self.results[path], self.results[COMPLIANT]
        self.assertEqual({f.rule for f in checker.failures}, {rule},
                         f"{path.name} 应该只红在 {rule} 上：\n" + "\n".join(str(f) for f in checker.failures))
        self.assertEqual([c.scenario for c in checker.calls if b"Traceback" in c.stderr], [],
                         f"{path.name} 是崩了，不是违反契约")
        red = {f.scenario for f in checker.failures}
        want = {c.scenario: normalized(c) for c in baseline.calls}
        strayed = [c.scenario for c in checker.calls
                   if c.scenario not in red and not c.scenario.startswith("握手") and normalized(c) != want[c.scenario]]
        self.assertEqual(strayed, [], f"{path.name} 在没被判红的场景里也偏离了合规实现")
    test.__doc__ = path.name
    return test


def _ok_variant_case(path: Path):
    def test(self):
        checker = self.results[path]
        self.assertEqual([str(f) for f in checker.failures], [], f"{path.name} 是合规的变体，不该红")
        self.assertEqual(checker.stopped, "")
        self.assertEqual(len(checker.scenarios), len(self.results[COMPLIANT].scenarios), "七组的场景都要跑到")
    test.__doc__ = path.name
    return test


for _path in ok_variants():
    setattr(SandboxRunTest, f"test_{_path.stem}_passes_every_group", _ok_variant_case(_path))


for _path in write_path_fakes():
    setattr(SandboxRunTest, f"test_{_path.stem}_is_red_for_its_rule_only", _write_fake_case(_path))


if __name__ == "__main__":
    unittest.main()
