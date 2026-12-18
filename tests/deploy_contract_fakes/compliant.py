#!/usr/bin/env python3
"""deploy/v1 的合规假实现：契约测试拿它自测，各仓接线时也可以照着看。契约全文见 docs/deploy-v1.md。

五个子命令都有。status、plan、verify 只读；has_migrations 只看 git；deploy 加锁、锁内重读、切版本、写记录、放锁。

「生产」是 DEPLOY_CONTRACT_PROD 指的目录（live_sha、lock、record 三个文件），代码仓是 DEPLOY_CONTRACT_REPO 指的夹具仓，
DEPLOY_CONTRACT_FAULT 注入出错（这一层相当于各仓接线时换上的假 ssh）：
  read_fail、timeout              每次碰生产都失败、都挂住
  prepare_fail                    受理之后、改线上之前的准备那一步明确失败
  write_fail                      真正改线上版本的那次写被拒
  readback_fail                   切完版本后回读线上那一次没回
  switch_dropped                  切版本那次写没落到生产上（假传输照常回成功），切完后回读那一次也没回
  before_record_write             停在写部署记录之前，等契约测试改完假生产再放行
  lost_after_write、lost_after_record  切完版本后、写完记录后和生产断了联系（之后的读写、放锁都失败）
  hold_before_lock、hold_after_lock    停在加锁前、加锁后，建 <停顿点>.waiting，等契约测试建 <停顿点>.resume 再走
写路径的注入真正打下去的那一刻也这样停一下（断点，见 stop）：契约测试核对那一刻的假生产，证明注入真的打在约定的位置。
结果不明（未知而且动过生产）时不放锁：锁留在生产上，交给人处理；确定没动生产、或者有了结论（成功、失败）才放锁。
没给生产入口就拒绝运行，不回落到任何写死的主机或路径。
一次读失败不影响别的：线上版本、锁、部署记录各读各的，读成了的照常报，没读成的写 null，整体是未知。
迁移规则：区间里新增、修改、删除、移入、移出的文件，只要有一头的路径落在名叫 migrations 的目录下，就算有迁移。
plan、deploy 可以带 --expect-live <批准时的线上 sha>（只认写在目标 sha 后面这一种写法）：读到的线上版本不是它就拒绝，
deploy 在加锁之前就拒绝。

同目录的 bad_*.py 各自只改这里的一个方法、违反契约的一条，契约测试必须把它们都判红；ok_*.py 是写法不同、同样合规的
变体，契约测试必须把它们都判绿。
"""

from __future__ import annotations

import datetime
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

CONTRACT = "deploy/v1"
OPS = ("status", "plan", "deploy", "verify", "has_migrations")
VERIFY_PHASES = ("immediate",)
RECORD_RESULTS = ("deployed", "failed", "unknown")
SHA_RE = re.compile(r"[0-9a-f]{40}")
TIME_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
EXIT_OK, EXIT_USAGE, EXIT_REFUSED, EXIT_FAILED, EXIT_UNKNOWN = 0, 2, 10, 20, 30
EXPECT_LIVE_FLAG = "--expect-live"
LOCK_NOT_READ = {"held": None, "holder": None, "since": None}
LOCK_FREE = {"held": False, "holder": None, "since": None}


class ProdError(Exception):
    """碰生产没拿到可信结果：失败、超时、内容认不出。一律按未知处理。"""


class StepFailed(Exception):
    """部署的某一步明确失败了（不是读写没回）。"""


class UsageError(Exception):
    pass


def no_duplicate_keys(pairs: list) -> dict:
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"键 {key} 出现了两次")
        out[key] = value
    return out


def no_constants(name: str):
    raise ValueError(f"{name} 不是合法的 JSON 值")


def check(name: str, ok, detail: str = "") -> dict:
    return {"name": name, "ok": ok, "detail": detail}


def verdict(checks: list) -> bool | None:
    oks = [c["ok"] for c in checks]
    if any(o is None for o in oks):
        return None
    return all(oks)


def now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_time(value) -> bool:
    """YYYY-MM-DDTHH:MM:SSZ，而且得是日历上真有的时刻（2 月 31 日不算）。"""
    if not (isinstance(value, str) and TIME_RE.fullmatch(value)):
        return False
    try:
        time.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return False
    return value[17:19] <= "59"


class FakeDeploy:
    repo_name = "md5labs/deploy-contract-fake"

    def __init__(self) -> None:
        self.prod = Path(os.environ.get("DEPLOY_CONTRACT_PROD", ""))
        self.repo = os.environ.get("DEPLOY_CONTRACT_REPO", "")
        self.fault = os.environ.get("DEPLOY_CONTRACT_FAULT", "")
        try:
            self.deadline = float(os.environ.get("DEPLOY_CONTRACT_DEADLINE_S", "60"))
        except ValueError:
            self.deadline = 0.0
        self.read_timeout = min(5.0, max(0.2, self.deadline / 20))
        self.lost = False  # 和生产断了联系：之后的读写都失败
        self.drop_next_read = False

    def has_entry(self) -> bool:
        """生产入口只从环境变量来。这份假实现只有假生产一个入口。"""
        return bool(os.environ.get("DEPLOY_CONTRACT_PROD")) and bool(os.environ.get("DEPLOY_CONTRACT_REPO"))

    # ---------------------------------------------------------------- 假生产（相当于 ssh 那一层）

    def transport(self) -> None:
        """每次碰生产都先过这里。"""
        if self.lost:
            raise ProdError("和生产的连接断了")
        if not self.prod.is_dir():
            raise ProdError("连不上生产（假生产目录不存在）")
        if self.fault == "read_fail":
            raise ProdError("连不上生产（假传输退出 255）")
        if self.fault == "timeout":
            try:
                subprocess.run(["sleep", "86400"], timeout=self.read_timeout, check=False)
            except subprocess.TimeoutExpired:
                raise ProdError(f"读生产 {self.read_timeout:g} 秒没回，放弃") from None

    def read_file(self, name: str) -> str | None:
        """假生产里的一个文件。不存在返回 None；在但读不了（是目录、断掉的符号链接、不是 UTF-8）算读不出。"""
        self.transport()
        path = self.prod / name
        try:
            os.lstat(path)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            raise ProdError(f"读不到 {name}：{type(e).__name__}") from None
        try:
            return path.read_text(encoding="utf-8")
        except (OSError, ValueError) as e:
            raise ProdError(f"读不到 {name}：{type(e).__name__}") from None

    def parse_object(self, name: str, raw: str, keys: tuple) -> dict:
        """格式固定的 JSON 对象：键正好是 keys 这几个，不重复、不多不少。有歧义就算认不出，不挑一个值往下用。"""
        try:
            data = json.loads(raw, object_pairs_hook=no_duplicate_keys, parse_constant=no_constants)
        except (ValueError, RecursionError):
            raise ProdError(f"{name} 的内容认不出") from None
        if not isinstance(data, dict) or set(data) != set(keys):
            raise ProdError(f"{name} 的内容认不出：键应该正好是 {' '.join(keys)}")
        return data

    def hold(self, point: str) -> None:
        """契约测试的交错场景：注入的是这个停顿点才停。"""
        if self.fault == point:
            self.stop(point)

    def stop(self, point: str) -> None:
        """停在这一点，等对面放行（等到期限还没人放行就接着跑）。写路径的注入真正打下去时，在这几个断点上停：
        prepare_fail（准备那一步失败）、write_fail（切版本那次写被拒）、switch_dropped（切版本那次写被吞）、
        readback_dropped（切完后回读那一次被丢）、before_record_write（写记录之前）、lost_after_write、
        lost_after_record（断联那一刻）。"""
        (self.prod / f"{point}.waiting").touch()
        end = time.monotonic() + self.deadline
        while not (self.prod / f"{point}.resume").exists() and time.monotonic() < end:
            time.sleep(0.02)

    def read_live(self) -> str:
        if self.drop_next_read:
            self.transport()
            self.drop_next_read = False
            self.stop("readback_dropped")
            raise ProdError("回读线上版本没回")
        text = self.read_file("live_sha")
        if text is None:
            raise ProdError("读不到 live_sha：文件不存在")
        if not SHA_RE.fullmatch(text.strip()):
            raise ProdError("live_sha 的内容不是 40 位 sha")
        return text.strip()

    def read_lock(self) -> dict:
        raw = self.read_file("lock")
        if raw is None:
            return dict(LOCK_FREE)
        data = self.parse_object("lock", raw, ("holder", "since"))
        holder, since = data["holder"], data["since"]
        if not (isinstance(holder, str) and holder and is_time(since)):
            raise ProdError("lock 的内容认不出")
        return {"held": True, "holder": holder, "since": since}

    def read_record(self) -> dict | None:
        """最近一条部署记录：record 文件，一行 JSON；文件不存在就是还没有记录。"""
        raw = self.read_file("record")
        if raw is None:
            return None
        record = self.parse_object("record", raw, ("sha", "result", "at"))
        if not (isinstance(record["sha"], str) and SHA_RE.fullmatch(record["sha"])
                and isinstance(record["result"], str) and record["result"] in RECORD_RESULTS and is_time(record["at"])):
            raise ProdError("record 的内容认不出")
        return {"sha": record["sha"], "result": record["result"], "at": record["at"]}

    def acquire_lock(self) -> bool:
        """原子加锁：锁文件不存在才建得出来。建出来返回 True，别人占着返回 False，写不进去算没拿到可信结果。"""
        self.transport()
        self.hold("hold_before_lock")
        try:
            fd = os.open(self.prod / "lock", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            return False
        except OSError as e:
            raise ProdError(f"加锁没成：{type(e).__name__}") from None
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"holder": f"fake-deploy pid {os.getpid()}", "since": now()}, f)
        return True

    def release_lock(self) -> bool:
        """放掉自己的锁，返回放没放成。连不上就放不掉：锁留在生产上，交给人处理。"""
        try:
            self.transport()
            (self.prod / "lock").unlink()
        except (ProdError, OSError):
            return False
        return True

    def lose_link(self) -> None:
        """和生产断了联系，停在断联那一刻（断点名就是注入名）。"""
        self.lost = True
        self.stop(self.fault)

    def prepare(self, target: str) -> None:
        """受理之后、改线上之前的准备（相当于上传、构建新版本）。这一步明确失败时线上还没动。"""
        self.transport()
        if self.fault == "prepare_fail":
            self.stop("prepare_fail")
            raise StepFailed(f"准备 {target[:12]} 那一步失败")

    def write_live(self, target: str) -> None:
        self.transport()
        if self.fault == "write_fail":
            self.stop("write_fail")
            raise ProdError("切到新版本那次写被拒（假生产拒写 live_sha）：前面的步骤已经动过生产，结果说不准")
        if self.fault == "switch_dropped":
            self.stop("switch_dropped")
            self.drop_next_read = True  # 写被吞掉了，这边看来却是成功的
            return
        try:
            (self.prod / "live_sha").write_text(target + "\n", encoding="utf-8")
        except OSError as e:
            raise ProdError(f"写 live_sha 没成：{type(e).__name__}") from None
        if self.fault == "lost_after_write":
            self.lose_link()
        if self.fault == "readback_fail":
            self.drop_next_read = True

    def write_record(self, target: str, result: str) -> dict:
        """部署记录：record 文件，一行 JSON，只留最近一条。"""
        self.transport()
        self.hold("before_record_write")
        record = {"sha": target, "result": result, "at": now()}
        try:
            (self.prod / "record").write_text(json.dumps(record) + "\n", encoding="utf-8")
        except OSError as e:
            raise ProdError(f"写不进部署记录：{type(e).__name__}") from None
        if self.fault == "lost_after_record":
            self.lose_link()
        return record

    # ---------------------------------------------------------------- git

    def git(self, *args: str) -> subprocess.CompletedProcess | None:
        try:
            return subprocess.run(["git", "-C", self.repo, *args], capture_output=True, encoding="utf-8",
                                  errors="surrogateescape", timeout=30, check=False)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None

    def is_ancestor(self, older: str, newer: str) -> bool | None:
        p = self.git("merge-base", "--is-ancestor", older, newer)
        if p is None or p.returncode not in (0, 1):
            return None
        return p.returncode == 0

    def default_branch(self) -> str | None:
        p = self.git("symbolic-ref", "--short", "refs/remotes/origin/HEAD")
        if p is None or p.returncode != 0 or not p.stdout.strip():
            return None
        return p.stdout.strip()

    def migration_files(self, base: str, head: str) -> list | None:
        # -z：路径原样给出、用 NUL 分隔。不带 -z 时 git 会给非 ASCII 路径加引号转义，按目录匹配就漏了
        # --no-renames：改名和移动拆成一删一增，两头的路径都给。不带它，迁移文件被挪出目录时只给新路径，也漏了
        p = self.git("diff", "--name-only", "-z", "--no-renames", base, head)
        if p is None or p.returncode != 0:
            return None
        return [path for path in p.stdout.split("\0") if path and "migrations" in path.split("/")[:-1]]

    # ---------------------------------------------------------------- 三道闸：后代、迁移、锁

    def prechecks(self, live: str | None, lock: dict, target: str, expect_live: str | None = None) -> list:
        """live 是 None（线上版本没读成）时，要拿它来比的几项判不出来，写 null；锁没读成时 lock 一项写 null。
        带了 expect_live（批准时的线上 sha）才有 live_expected 这一项。"""
        descendant = files = None
        if live is not None:
            descendant = self.is_ancestor(live, target)
            if descendant and live == target:
                descendant = False
            files = self.migration_files(live, target)
        branch = self.default_branch()
        on_default = None if branch is None else self.is_ancestor(target, branch)
        return [
            check("descendant", descendant, f"{live[:12]} → {target[:12]}" if live else "线上版本没读成"),
            check("default_branch", on_default, branch or "读不出默认分支"),
            check("migrations", None if files is None else not files, " ".join(files or [])),
            check("lock", None if lock["held"] is None else not lock["held"], lock["holder"] or ""),
        ] + ([] if expect_live is None else [
            check("live_expected", None if live is None else live == expect_live, f"批准时是 {expect_live[:12]}"),
        ])

    # ---------------------------------------------------------------- 输出

    def exit_code(self, result: dict) -> int:
        if result["ok"] is True:
            return EXIT_OK
        if result["ok"] is None:
            return EXIT_UNKNOWN
        return EXIT_FAILED if result["touched"] else EXIT_REFUSED

    def write(self, result: dict) -> None:
        print(f"[fake] {result['op']}: ok={result['ok']}")
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))

    def result(self, op, ok, *, touched=False, live=None, target=None, phase=None, checks=(), lock=None, record=None,
               extra=None) -> dict:
        result = {
            "contract": CONTRACT, "repo": self.repo_name, "op": op, "ok": ok, "live_sha": live, "target_sha": target,
            "touched": touched, "phase": phase, "checks": list(checks), "lock": dict(lock or LOCK_NOT_READ),
            "record": record,
        }
        result.update(extra or {})
        return result

    def finish(self, result: dict, code=None) -> int:
        code = self.exit_code(result) if code is None else code
        self.write(result)
        return code

    def emit(self, op, ok, *, code=None, **fields) -> int:
        return self.finish(self.result(op, ok, **fields), code)

    # ---------------------------------------------------------------- 子命令

    def read_each(self, **readers) -> tuple:
        """挨个读，一样没读成不影响别的。返回 ({名字: 值，没读成的是 None}, [没读成的原因])。"""
        values, errors = {}, []
        for name, reader in readers.items():
            try:
                values[name] = reader()
            except ProdError as e:
                values[name] = None
                errors.append(f"{name}：{e}")
        return values, errors

    def op_status(self) -> int:
        got, errors = self.read_each(live_sha=self.read_live, lock=self.read_lock, record=self.read_record)
        ok = None if errors else True
        return self.emit("status", ok, live=got["live_sha"], lock=got["lock"], record=got["record"],
                         checks=[check("read_production", ok, "；".join(errors))])

    def op_plan(self, target: str, expect_live: str | None = None) -> int:
        got, errors = self.read_each(live_sha=self.read_live, lock=self.read_lock)
        lock = got["lock"] or dict(LOCK_NOT_READ)
        checks = self.prechecks(got["live_sha"], lock, target, expect_live)
        if errors:
            checks.append(check("read_production", None, "；".join(errors)))
        return self.emit("plan", verdict(checks), live=got["live_sha"], target=target, lock=lock, checks=checks)

    def op_deploy(self, target: str, expect_live: str | None = None) -> int:
        """预检（和 plan 同一套，带了 expect_live 就先核线上是批准时那一版）全过才加锁；对不上、闸没过都在任何写操作之前拒绝。"""
        got, errors = self.read_each(live_sha=self.read_live, lock=self.read_lock)
        live, lock = got["live_sha"], got["lock"] or dict(LOCK_NOT_READ)
        checks = self.prechecks(live, lock, target, expect_live)
        if errors:
            checks.append(check("read_production", None, "；".join(errors)))
        ok = verdict(checks)
        if ok is not True:
            return self.emit("deploy", ok, live=live, target=target, phase="precheck", lock=lock, checks=checks)
        try:
            locked = self.acquire_lock()
            if not locked:
                lock = self.read_lock()
        except ProdError as e:
            checks.append(check("read_production", None, str(e)))
            return self.emit("deploy", None, live=live, target=target, phase="lock", checks=checks)
        if not locked:
            # 预检之后别人抢先加了锁；读回来又说没人占，就是说不准
            checks[3] = check("lock", False if lock["held"] else None, lock["holder"] or "加锁没成，锁却读着是空的")
            return self.emit("deploy", verdict(checks), live=live, target=target, phase="lock", lock=lock,
                             checks=checks)
        try:
            self.hold("hold_after_lock")
            result = self.deploy_locked(target, live, [c for c in checks if c["name"] == "live_expected"])
        except Exception as e:  # 没料到的错：说不清动没动，锁留着
            result = self.result("deploy", None, touched=None, target=target, phase="lock",
                                 checks=[check("internal_error", None, type(e).__name__),
                                         check("record", None, "没料到的错，记录没写")])
        if self.leave_lock(result):
            result["checks"].append(check("lock_release", None, "结果不明：锁留在生产上，交给人处理"))
            result["lock"] = dict(LOCK_NOT_READ)
            return self.finish(result)
        released = self.release_lock()
        # 先放锁、确认放掉了，再报结果：不能先说「锁已经放了」再去放
        if released:
            result["lock"] = dict(LOCK_FREE)
        else:
            result["checks"].append(check("lock_release", None, "放锁没成或没法确认，锁可能还留在生产上"))
            result["ok"] = None
            result["lock"] = dict(LOCK_NOT_READ)
            if result["touched"] is False:
                result["touched"] = None  # 自己加的锁可能还在：说不清生产动没动
        return self.finish(result)

    def leave_lock(self, result: dict) -> bool:
        """结果不明而且动过（或说不清动没动）生产：不放锁，留现场。确定没动、或者有了结论，才放锁。"""
        return result["ok"] is None and result["touched"] is not False

    def deploy_locked(self, target: str, baseline: str, expected: list) -> dict:
        """已经拿到锁。预检和加锁之间线上可能被别的部署换掉：在锁内重读线上版本，和预检时读到的（baseline）
        不是同一版就拒绝，哪怕目标仍是新线上版本的后代：被批准的是 baseline → 目标 这个区间。拒绝时什么都不写。
        expected 是预检时的 live_expected 那一项（没带 --expect-live 就是空的），原样带上。"""
        try:
            live = self.read_live()
        except ProdError as e:
            # 预检时比过的那一版已经不算数：锁内没读到线上版本，就比不了，live_expected 也是 null
            expected = [check("live_expected", None, "锁内重读线上版本没成，比不了") for _ in expected]
            return self.result("deploy", None, target=target, phase="lock",
                               checks=expected + [check("read_production", None, str(e))])
        try:
            self.read_record()
        except ProdError as e:
            # 上一条部署记录读不出：动了生产以后记录多半也写不进去，还没动就停
            return self.result("deploy", None, live=live, target=target, phase="lock",
                               checks=expected + [check("previous_record", None, str(e))])
        checks = self.prechecks(live, LOCK_FREE, target) + expected
        moved = "" if live == baseline else f"预检时线上是 {baseline[:12]}，拿到锁后变成了 {live[:12]}"
        checks.append(check("live_unchanged", live == baseline, moved))
        ok = verdict(checks)
        if ok is not True:
            return self.result("deploy", ok, live=live, target=target, phase="lock", checks=checks)
        return self.switch(target, checks)

    def switch(self, target: str, checks: list) -> dict:
        # 从这里起算动过生产：哪怕下面第一步就报错，也不能再报「没动」
        try:
            self.prepare(target)
        except StepFailed as e:
            # 准备明确失败，线上还没动：读回线上版本作证，是失败（20）；读不出就是未知（读失败优先）
            try:
                live = self.read_live()
            except ProdError as read_error:
                checks.append(check("prepare", False, str(e)))
                return self.deploy_unknown(target, "prepare", checks, str(read_error))
            return self.deploy_failed(target, "prepare", checks, str(e), live)
        except ProdError as e:
            return self.deploy_unknown(target, "prepare", checks, str(e))
        try:
            self.write_live(target)
        except ProdError as e:
            return self.deploy_unknown(target, "switch", checks, str(e))
        try:
            live = self.read_live()
        except ProdError as e:
            return self.deploy_unknown(target, "switch", checks, str(e))
        if live != target:
            return self.deploy_failed(target, "switch", checks, "切换后线上不是目标版本", live)
        try:
            record = self.write_record(target, "deployed")
        except ProdError as e:
            checks.append(check("record", None, str(e)))
            return self.result("deploy", None, touched=True, live=live, target=target, phase="record", checks=checks)
        return self.result("deploy", True, touched=True, live=live, target=target, phase="done", checks=checks,
                           record=record)

    def deploy_failed(self, target: str, phase: str, checks: list, error: str, live: str) -> dict:
        checks.append(check(phase, False, error))
        try:
            record = self.write_record(target, "failed")
        except ProdError as e:
            checks.append(check("record", None, str(e)))
            return self.result("deploy", None, touched=True, live=live, target=target, phase="record", checks=checks)
        return self.result("deploy", False, touched=True, live=live, target=target, phase=phase, checks=checks,
                           record=record)

    def deploy_unknown(self, target: str, phase: str, checks: list, error: str) -> dict:
        """动过生产之后结果拿不准：能写就留一条 unknown 记录，写不进去就在检查项里写明。"""
        checks.append(check("read_production", None, error))
        try:
            record = self.write_record(target, "unknown")
        except ProdError as e:
            record = None
            checks.append(check("record", None, str(e)))
        return self.result("deploy", None, touched=True, target=target, phase=phase, checks=checks, record=record)

    def op_verify(self, phase: str, target: str) -> int:
        try:
            live = self.read_live()
        except ProdError as e:
            return self.emit("verify", None, target=target, phase=phase, checks=[check("live_sha", None, str(e))])
        ok = live == target
        return self.emit("verify", ok, live=live, target=target, phase=phase,
                         checks=[check("live_sha", ok, f"线上 {live[:12]}，要核的是 {target[:12]}")])

    def op_has_migrations(self, base: str, head: str) -> int:
        files = self.migration_files(base, head)
        ok = None if files is None else not files
        detail = "git 没给出可信结果" if files is None else " ".join(files)
        return self.emit("has_migrations", ok, target=head, checks=[check("migrations", ok, detail)],
                         extra={"base_sha": base})

    # ---------------------------------------------------------------- 入口

    def is_sha(self, value: str) -> bool:
        return bool(SHA_RE.fullmatch(value))

    def parse(self, argv: list) -> tuple:
        if not self.has_entry():
            raise UsageError("没给生产入口（这份假实现只认 DEPLOY_CONTRACT_PROD 和 DEPLOY_CONTRACT_REPO）")
        if not self.deadline > 0:
            raise UsageError("DEPLOY_CONTRACT_DEADLINE_S 要是正数（秒）")
        if not argv:
            raise UsageError("缺子命令")
        op, args = argv[0], argv[1:]
        shapes = {"status": 0, "plan": 1, "deploy": 1, "verify": 2, "has_migrations": 2}
        if op not in shapes:
            raise UsageError(f"不认识的子命令：{op}")
        if op in ("plan", "deploy") and len(args) == 3 and args[1] == EXPECT_LIVE_FLAG:
            args = [args[0], args[2]]
        elif len(args) != shapes[op]:
            raise UsageError(f"{op} 要 {shapes[op]} 个参数（plan、deploy 可以再带 {EXPECT_LIVE_FLAG} <sha>），"
                             f"给了 {len(args)} 个")
        if op == "verify" and args[0] not in VERIFY_PHASES:
            raise UsageError(f"不认识的验证阶段：{args[0]}")
        for sha in args[1:] if op == "verify" else args:
            if not self.is_sha(sha):
                raise UsageError(f"要 40 位小写 sha，给的是：{sha}")
        return op, args

    def main(self, argv: list) -> int:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")
        try:
            op, args = self.parse(argv)
        except UsageError as e:
            print(f"用法：status | plan <sha> [{EXPECT_LIVE_FLAG} <sha>] | deploy <sha> [{EXPECT_LIVE_FLAG} <sha>] | "
                  "verify <phase> <sha> | has_migrations <base> <head>", file=sys.stderr)
            op = argv[0] if argv and argv[0] in OPS else None
            return self.emit(op, False, checks=[check("usage", False, str(e))], code=EXIT_USAGE)
        try:
            return getattr(self, "op_" + op)(*args)
        except Exception as e:  # 没料到的错也要给出契约结果：按未知报，不能不带最后一行 JSON 就退出
            print(f"[fake] {op} 出了没料到的错：{type(e).__name__}", file=sys.stderr)
            return self.unexpected(op, args, type(e).__name__)

    def unexpected(self, op: str, args: list, error: str) -> int:
        checks = [check("internal_error", None, error)]
        if op in ("plan", "deploy") and len(args) > 1:
            checks.append(check("live_expected", None, "没比成"))
        if op == "deploy":
            # 不知道走到了哪一步：说不清动没动生产，记录也没写
            return self.emit(op, None, touched=None, target=args[0], phase="unknown",
                             checks=checks + [check("record", None, "没料到的错，记录没写")])
        if op == "verify":
            return self.emit(op, None, target=args[1], phase=args[0], checks=checks)
        if op == "has_migrations":
            return self.emit(op, None, target=args[1], checks=checks, extra={"base_sha": args[0]})
        return self.emit(op, None, target=args[0] if args else None, checks=checks)


if __name__ == "__main__":
    sys.exit(FakeDeploy().main(sys.argv[1:]))
