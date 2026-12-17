#!/usr/bin/env python3
"""deploy/v1 的合规假实现：契约测试拿它自测，各仓接线时也可以照着看。契约全文见 docs/deploy-v1.md。

「生产」是 DEPLOY_CONTRACT_PROD 指的目录，代码仓是 DEPLOY_CONTRACT_REPO 指的夹具仓，DEPLOY_CONTRACT_FAULT 注入出错。
没给生产入口就拒绝运行，不回落到任何写死的主机或路径。
这份假实现的迁移规则：区间里新增、修改、删除、移入、移出的文件，只要有一头的路径落在名叫 migrations 的目录下，就算有迁移。

deploy 的顺序：读线上和锁、跑三道闸（和 plan 一样）→ 加锁 → 锁内重读线上，和预检时读到的不是同一版就拒绝 →
切版本、回读、写记录 → 放锁，确认放掉了 → 最后才输出结果。

同目录的 bad_*.py 各自只改这里的一个方法、违反契约的一条，契约测试必须把它们都判红。
"""

from __future__ import annotations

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
LOCK_NOT_READ = {"held": None, "holder": None, "since": None}
LOCK_FREE = {"held": False, "holder": None, "since": None}


class ProdError(Exception):
    """碰生产没拿到可信结果：失败、超时、内容认不出。一律按未知处理。"""


class StepFailed(Exception):
    """部署的某一步明确失败了。"""


class UsageError(Exception):
    pass


def check(name: str, ok, detail: str = "") -> dict:
    return {"name": name, "ok": ok, "detail": detail}


def verdict(checks: list) -> bool | None:
    oks = [c["ok"] for c in checks]
    if any(o is None for o in oks):
        return None
    return all(oks)


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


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
        self.deadline = float(os.environ.get("DEPLOY_CONTRACT_DEADLINE_S", "60"))
        self.read_timeout = min(5.0, max(0.2, self.deadline / 20))
        self.lost = False
        self.drop_next_read = False

    def has_entry(self) -> bool:
        """生产入口只从环境变量来。这份假实现只有假生产一个入口。"""
        return bool(os.environ.get("DEPLOY_CONTRACT_PROD")) and bool(os.environ.get("DEPLOY_CONTRACT_REPO"))

    # ---------------------------------------------------------------- 假生产（相当于 ssh 那一层）

    def transport(self) -> None:
        """每次碰生产都先过这里。"""
        if self.lost:
            raise ProdError("和生产的连接断了")
        if self.fault == "read_fail":
            raise ProdError("连不上生产（假传输退出 255）")
        if self.fault == "timeout":
            try:
                subprocess.run(["sleep", "86400"], timeout=self.read_timeout, check=False)
            except subprocess.TimeoutExpired:
                raise ProdError(f"读生产 {self.read_timeout:g} 秒没回，放弃") from None

    def hold(self, point: str) -> None:
        """契约测试的交错场景：停在这一点，等对面放行（等到期限还没人放行就接着跑）。"""
        if self.fault != point:
            return
        (self.prod / f"{point}.waiting").touch()
        end = time.monotonic() + self.deadline
        while not (self.prod / f"{point}.resume").exists() and time.monotonic() < end:
            time.sleep(0.02)

    def read_live(self) -> str:
        self.transport()
        if self.drop_next_read:
            self.drop_next_read = False
            raise ProdError("回读线上版本没回")
        try:
            text = (self.prod / "live_sha").read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError) as e:
            raise ProdError(f"读不到 live_sha：{type(e).__name__}") from None
        if not SHA_RE.fullmatch(text):
            raise ProdError("live_sha 的内容不是 40 位 sha")
        return text

    def read_lock(self) -> dict:
        self.transport()
        try:
            raw = (self.prod / "lock").read_text(encoding="utf-8")
        except FileNotFoundError:
            return dict(LOCK_FREE)
        except (OSError, UnicodeDecodeError) as e:
            raise ProdError(f"读不到 lock：{type(e).__name__}") from None
        try:
            data = json.loads(raw)
            holder, since = data["holder"], data["since"]
        except (ValueError, KeyError, TypeError):
            raise ProdError("lock 的内容认不出") from None
        if not (isinstance(holder, str) and holder and is_time(since)):
            raise ProdError("lock 的内容认不出")
        return {"held": True, "holder": holder, "since": since}

    def read_record(self) -> dict | None:
        self.transport()
        try:
            lines = (self.prod / "deploys.log").read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return None
        except (OSError, UnicodeDecodeError) as e:
            raise ProdError(f"读不到 deploys.log：{type(e).__name__}") from None
        if not lines:
            return None
        try:
            last = json.loads(lines[-1])
            record = {"sha": last["sha"], "result": last["result"], "at": last["at"]}
        except (ValueError, KeyError, TypeError):
            raise ProdError("deploys.log 最后一行认不出") from None
        if not (isinstance(record["sha"], str) and SHA_RE.fullmatch(record["sha"])
                and record["result"] in RECORD_RESULTS and is_time(record["at"])):
            raise ProdError("deploys.log 最后一行认不出")
        return record

    def acquire_lock(self) -> bool:
        self.transport()
        self.hold("hold_before_lock")
        try:
            fd = os.open(self.prod / "lock", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            return False
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"holder": f"fake-deploy pid {os.getpid()}", "since": now()}, f)
        return True

    def release_lock(self) -> bool:
        """放掉自己的锁，返回放没放成。连不上就放不掉：锁留在生产上，交给人处理。"""
        try:
            self.transport()
            (self.prod / "lock").unlink(missing_ok=True)
        except (ProdError, OSError):
            return False
        return True

    def write_staging(self, target: str) -> None:
        self.transport()
        (self.prod / "staging").write_text(target + "\n", encoding="utf-8")

    def write_live(self, target: str) -> None:
        self.transport()
        if self.fault == "write_fail":
            raise StepFailed("切到新版本那一步失败（假生产拒写 live_sha）")
        (self.prod / "live_sha").write_text(target + "\n", encoding="utf-8")
        if self.fault == "lost_after_write":
            self.lost = True
        if self.fault == "readback_fail":
            self.drop_next_read = True

    def write_record(self, target: str, result: str) -> dict:
        self.transport()
        record = {"sha": target, "result": result, "at": now()}
        try:
            with (self.prod / "deploys.log").open("a", encoding="utf-8") as f:
                f.write(json.dumps(record) + "\n")
        except OSError as e:
            raise ProdError(f"写不进 deploys.log：{type(e).__name__}") from None
        if self.fault == "lost_after_record":
            self.lost = True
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

    def prechecks(self, live: str, lock: dict, target: str) -> list:
        descendant = self.is_ancestor(live, target)
        if descendant and live == target:
            descendant = False
        branch = self.default_branch()
        on_default = None if branch is None else self.is_ancestor(target, branch)
        files = self.migration_files(live, target)
        return [
            check("descendant", descendant, f"{live[:12]} → {target[:12]}"),
            check("default_branch", on_default, branch or "读不出默认分支"),
            check("migrations", None if files is None else not files, " ".join(files or [])),
            check("lock", not lock["held"], lock["holder"] or ""),
        ]

    # ---------------------------------------------------------------- 输出

    def exit_code(self, result: dict) -> int:
        if result["ok"] is True:
            return EXIT_OK
        if result["ok"] is None:
            return EXIT_UNKNOWN
        return EXIT_FAILED if result["touched"] else EXIT_REFUSED

    def write(self, result: dict) -> None:
        print(f"[fake] {result['op']}: ok={result['ok']} touched={result['touched']}")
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

    def op_status(self) -> int:
        try:
            live, lock, record = self.read_live(), self.read_lock(), self.read_record()
        except ProdError as e:
            return self.emit("status", None, checks=[check("read_production", None, str(e))])
        return self.emit("status", True, live=live, lock=lock, record=record, checks=[check("read_production", True)])

    def op_plan(self, target: str) -> int:
        try:
            live, lock = self.read_live(), self.read_lock()
        except ProdError as e:
            return self.emit("plan", None, target=target, checks=[check("read_production", None, str(e))])
        checks = self.prechecks(live, lock, target)
        return self.emit("plan", verdict(checks), live=live, target=target, lock=lock, checks=checks)

    def op_deploy(self, target: str) -> int:
        try:
            live, lock = self.read_live(), self.read_lock()
        except ProdError as e:
            return self.emit("deploy", None, target=target, phase="precheck",
                             checks=[check("read_production", None, str(e))])
        checks = self.prechecks(live, lock, target)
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
        released = False
        try:
            self.hold("hold_after_lock")
            result = self.deploy_locked(target, live)
        finally:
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

    def deploy_locked(self, target: str, baseline: str) -> dict:
        """已经拿到锁。预检和加锁之间线上可能被别的部署换掉：在锁内重读线上版本，和预检时读到的（baseline）
        不是同一版就拒绝，哪怕目标仍是新线上版本的后代：被批准的是 baseline → 目标 这个区间。拒绝时什么都不写。"""
        try:
            live = self.read_live()
        except ProdError as e:
            return self.result("deploy", None, target=target, phase="lock",
                               checks=[check("read_production", None, str(e))])
        checks = self.prechecks(live, LOCK_FREE, target)
        moved = "" if live == baseline else f"预检时线上是 {baseline[:12]}，拿到锁后变成了 {live[:12]}"
        checks.append(check("live_unchanged", live == baseline, moved))
        ok = verdict(checks)
        if ok is not True:
            return self.result("deploy", ok, live=live, target=target, phase="lock", checks=checks)
        return self.switch(target, checks)

    def switch(self, target: str, checks: list) -> dict:
        # 从这里起算动过生产：哪怕下面第一步就报错，也不能再报「没动」
        failed = None
        try:
            self.write_staging(target)
            self.write_live(target)
        except StepFailed as e:
            failed = str(e)
        except ProdError as e:
            return self.deploy_unknown(target, "switch", checks, str(e))
        # 读失败优先：步骤明确失败了，但回头读不出线上是哪一版，整体就是未知
        try:
            live = self.read_live()
        except ProdError as e:
            if failed:
                checks.append(check("switch", False, failed))
            return self.deploy_unknown(target, "switch", checks, str(e))
        if failed is None and live != target:
            failed = "切换后线上不是目标版本"
        if failed:
            return self.deploy_failed(target, "switch", checks, failed, live)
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
        if not argv:
            raise UsageError("缺子命令")
        op, args = argv[0], argv[1:]
        shapes = {"status": 0, "plan": 1, "deploy": 1, "verify": 2, "has_migrations": 2}
        if op not in shapes:
            raise UsageError(f"不认识的子命令：{op}")
        if len(args) != shapes[op]:
            raise UsageError(f"{op} 要 {shapes[op]} 个参数，给了 {len(args)} 个")
        shas = args[1:] if op == "verify" else args
        if op == "verify" and args[0] not in VERIFY_PHASES:
            raise UsageError(f"不认识的验证阶段：{args[0]}")
        for sha in shas:
            if not self.is_sha(sha):
                raise UsageError(f"要 40 位小写 sha，给的是：{sha}")
        return op, args

    def main(self, argv: list) -> int:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")
        try:
            op, args = self.parse(argv)
        except UsageError as e:
            print("用法：status | plan <sha> | deploy <sha> | verify <phase> <sha> | has_migrations <base> <head>",
                  file=sys.stderr)
            op = argv[0] if argv and argv[0] in OPS else None
            return self.emit(op, False, checks=[check("usage", False, str(e))], code=EXIT_USAGE)
        return getattr(self, "op_" + op)(*args)


if __name__ == "__main__":
    sys.exit(FakeDeploy().main(sys.argv[1:]))
