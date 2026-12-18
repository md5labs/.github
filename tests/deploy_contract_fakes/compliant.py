#!/usr/bin/env python3
"""deploy/v1 的合规假实现（只读部分）：契约测试拿它自测，各仓接线时也可以照着看。契约全文见 docs/deploy-v1.md。

只实现 status 和 plan 两个只读子命令：契约测试目前只测这两个。别的子命令（deploy、verify、has_migrations）在这里
一律按用法错拒绝（退出 2）；写路径的参考实现和写路径的契约测试一起做（LES-157）。这份假实现从不往「生产」里写东西。

「生产」是 DEPLOY_CONTRACT_PROD 指的目录（live_sha、lock、record 三个文件），代码仓是 DEPLOY_CONTRACT_REPO 指的夹具仓，
DEPLOY_CONTRACT_FAULT 注入出错。
没给生产入口就拒绝运行，不回落到任何写死的主机或路径。
一次读失败不影响别的：线上版本、锁、部署记录各读各的，读成了的照常报，没读成的写 null，整体是未知。
迁移规则：区间里新增、修改、删除、移入、移出的文件，只要有一头的路径落在名叫 migrations 的目录下，就算有迁移。
plan 可以带 --expect-live <批准时的线上 sha>（只认写在目标 sha 后面这一种写法）：读到的线上版本不是它就拒绝。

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
OPS = ("status", "plan")
RECORD_RESULTS = ("deployed", "failed", "unknown")
SHA_RE = re.compile(r"[0-9a-f]{40}")
TIME_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
EXIT_OK, EXIT_USAGE, EXIT_REFUSED, EXIT_UNKNOWN = 0, 2, 10, 30
EXPECT_LIVE_FLAG = "--expect-live"
LOCK_NOT_READ = {"held": None, "holder": None, "since": None}
LOCK_FREE = {"held": False, "holder": None, "since": None}


class ProdError(Exception):
    """碰生产没拿到可信结果：失败、超时、内容认不出。一律按未知处理。"""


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

    def has_entry(self) -> bool:
        """生产入口只从环境变量来。这份假实现只有假生产一个入口。"""
        return bool(os.environ.get("DEPLOY_CONTRACT_PROD")) and bool(os.environ.get("DEPLOY_CONTRACT_REPO"))

    # ---------------------------------------------------------------- 假生产（相当于 ssh 那一层），只读

    def transport(self) -> None:
        """每次碰生产都先过这里。"""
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

    def read_live(self) -> str:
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
        return EXIT_UNKNOWN if result["ok"] is None else EXIT_REFUSED

    def write(self, result: dict) -> None:
        print(f"[fake] {result['op']}: ok={result['ok']}")
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))

    def emit(self, op, ok, *, live=None, target=None, checks=(), lock=None, record=None, code=None) -> int:
        result = {
            "contract": CONTRACT, "repo": self.repo_name, "op": op, "ok": ok, "live_sha": live, "target_sha": target,
            "touched": False, "phase": None, "checks": list(checks), "lock": dict(lock or LOCK_NOT_READ),
            "record": record,
        }
        code = self.exit_code(result) if code is None else code
        self.write(result)
        return code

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
        shapes = {"status": 0, "plan": 1}
        if op not in shapes:
            raise UsageError(f"这份假实现只有 status 和 plan，没有：{op}")
        if op == "plan" and len(args) == 3 and args[1] == EXPECT_LIVE_FLAG:
            args = [args[0], args[2]]
        elif len(args) != shapes[op]:
            raise UsageError(f"{op} 要 {shapes[op]} 个参数（plan 可以再带 {EXPECT_LIVE_FLAG} <sha>），给了 {len(args)} 个")
        for sha in args:
            if not self.is_sha(sha):
                raise UsageError(f"要 40 位小写 sha，给的是：{sha}")
        return op, args

    def main(self, argv: list) -> int:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")
        try:
            op, args = self.parse(argv)
        except UsageError as e:
            print(f"用法：status | plan <sha> [{EXPECT_LIVE_FLAG} <sha>]", file=sys.stderr)
            op = argv[0] if argv and argv[0] in OPS else None
            return self.emit(op, False, checks=[check("usage", False, str(e))], code=EXIT_USAGE)
        try:
            return getattr(self, "op_" + op)(*args)
        except Exception as e:  # 没料到的错也要给出契约结果：按未知报，不能不带最后一行 JSON 就退出
            print(f"[fake] {op} 出了没料到的错：{type(e).__name__}", file=sys.stderr)
            expected = [check("live_expected", None, "没比成")] if len(args) > 1 else []
            return self.emit(op, None, target=args[0] if args else None,
                             checks=[check("internal_error", None, type(e).__name__)] + expected)


if __name__ == "__main__":
    sys.exit(FakeDeploy().main(sys.argv[1:]))
