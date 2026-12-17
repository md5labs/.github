#!/usr/bin/env python3
"""deploy/v1 部署契约的契约测试（deploy-contract.yml 的判断逻辑）。契约全文见 docs/deploy-v1.md。只用标准库。

  run    给一个被测命令的路径，在假生产目录和夹具 git 仓上把各个子命令跑一遍，逐条核契约。
         退出码：0 全部符合；1 有不符合的；2 用法或准备出错（命令不存在、测试组写错等）。
  judge  调用方判读：给一次调用的退出码和 stdout，判成 ok / refused / failed / unknown / usage。认不出的一律 unknown。

被测命令通过环境变量拿到假生产和夹具仓（接口见 docs/deploy-v1.md「契约测试」一节）：
  DEPLOY_CONTRACT_PROD        假生产目录。live_sha 文件是线上版本，lock 文件存在就是锁被占着；别的文件归被测命令自己用。
  DEPLOY_CONTRACT_REPO        夹具 git 仓（origin 是本地 bare 仓，默认分支 main）。
  DEPLOY_CONTRACT_FAULT       出错注入：read_fail（碰生产就失败）、timeout（碰生产就挂住）、write_fail（切版本那一步失败）。
  DEPLOY_CONTRACT_DEADLINE_S  每次调用的期限（秒），到点还没结束就被杀并判红。
跑被测命令时 HOME 换成空的临时目录，环境变量只留 PATH、语言、TMPDIR 和上面四个：被测命令拿不到本机的密钥和 ssh agent。

测试在 tests/test_deploy_contract.py，合规和不合规的假实现在 tests/deploy_contract_fakes/。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

CONTRACT = "deploy/v1"
OPS = ("status", "plan", "deploy", "verify", "has_migrations")
READ_ONLY_OPS = ("status", "plan", "verify", "has_migrations")
GROUPS = OPS + ("usage",)
FIELDS = ("contract", "repo", "op", "ok", "live_sha", "target_sha", "touched", "phase", "checks", "lock", "record")
EXIT_OK, EXIT_USAGE, EXIT_REFUSED, EXIT_FAILED, EXIT_UNKNOWN = 0, 2, 10, 20, 30
VERDICTS = {EXIT_OK: "ok", EXIT_USAGE: "usage", EXIT_REFUSED: "refused", EXIT_FAILED: "failed", EXIT_UNKNOWN: "unknown"}
RECORD_RESULTS = ("deployed", "failed", "unknown")

SHA_RE = re.compile(r"[0-9a-f]{40}")
REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
CHECK_NAME_RE = re.compile(r"[a-z][a-z0-9_]*")
TIME_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")

DEFAULT_MIGRATION_PATH = "migrations/0001_deploy_contract_test.sql"
DEFAULT_DEADLINE = 60.0
MAX_DEADLINE_HITS = 3
OTHER_LOCK = {"holder": "deploy-contract-test", "since": "2026-01-02T03:04:05Z"}
ABSENT = object()

GIT_ENV = {
    "GIT_AUTHOR_NAME": "deploy-contract", "GIT_AUTHOR_EMAIL": "deploy-contract@example.invalid",
    "GIT_COMMITTER_NAME": "deploy-contract", "GIT_COMMITTER_EMAIL": "deploy-contract@example.invalid",
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
}


class SetupError(Exception):
    """契约测试自己没准备好（不是被测命令的问题）。"""


class _Aborted(Exception):
    pass


# ---------------------------------------------------------------------------- 读最后一行、核形状


def _no_duplicate_keys(pairs: list) -> dict:
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"键 {key} 出现了两次")
        out[key] = value
    return out


def _no_constants(name: str):
    raise ValueError(f"{name} 不是合法的 JSON 值")


def parse_last_line(stdout: bytes) -> tuple:
    """取 stdout 的最后一行（结尾的换行不算）当 JSON 对象解析。返回 (对象, "")，或 (None, 认不出的原因)。"""
    try:
        text = stdout.decode("utf-8")
    except UnicodeDecodeError:
        return None, "stdout 不是 UTF-8"
    last = text.rstrip("\r\n").rsplit("\n", 1)[-1].rstrip("\r")
    if not last.strip():
        return None, "stdout 是空的"
    try:
        obj = json.loads(last, object_pairs_hook=_no_duplicate_keys, parse_constant=_no_constants)
    except ValueError as e:
        return None, f"最后一行不是 JSON：{e}"
    if not isinstance(obj, dict):
        return None, "最后一行是 JSON，但不是对象"
    return obj, ""


def _is_sha(value) -> bool:
    return isinstance(value, str) and bool(SHA_RE.fullmatch(value))


def _is_time(value) -> bool:
    return isinstance(value, str) and bool(TIME_RE.fullmatch(value))


def _is_tristate(value) -> bool:
    return value is True or value is False or value is None


def shape_problems(obj: dict) -> list:
    """公共字段齐不齐、类型对不对。返回问题列表，空 = 合规。"""
    missing = [f"缺字段 {key}" for key in FIELDS if key not in obj]
    if missing:
        return missing
    out = []
    if obj["contract"] != CONTRACT:
        out.append(f"contract 应为 \"{CONTRACT}\"，实际 {obj['contract']!r}")
    if not (isinstance(obj["repo"], str) and REPO_RE.fullmatch(obj["repo"])):
        out.append(f"repo 应为 owner/name，实际 {obj['repo']!r}")
    if obj["op"] is not None and obj["op"] not in OPS:
        out.append(f"op 应为 {' / '.join(OPS)} 之一（用法错时可为 null），实际 {obj['op']!r}")
    for key in ("ok", "touched"):
        if not _is_tristate(obj[key]):
            out.append(f"{key} 应为 true / false / null，实际 {obj[key]!r}")
    for key in ("live_sha", "target_sha"):
        if obj[key] is not None and not _is_sha(obj[key]):
            out.append(f"{key} 应为 40 位小写 sha 或 null，实际 {obj[key]!r}")
    if obj["phase"] is not None and not (isinstance(obj["phase"], str) and obj["phase"]):
        out.append(f"phase 应为非空字符串或 null，实际 {obj['phase']!r}")
    out += _checks_problems(obj["checks"]) + _lock_problems(obj["lock"]) + _record_problems(obj["record"])
    return out


def _checks_problems(checks) -> list:
    if not isinstance(checks, list):
        return [f"checks 应为数组，实际 {type(checks).__name__}"]
    out = []
    for i, item in enumerate(checks):
        if not isinstance(item, dict):
            out.append(f"checks[{i}] 应为对象")
            continue
        if not (isinstance(item.get("name"), str) and CHECK_NAME_RE.fullmatch(item["name"])):
            out.append(f"checks[{i}].name 应为小写字母、数字、下划线组成的名字，实际 {item.get('name')!r}")
        if "ok" not in item or not _is_tristate(item["ok"]):
            out.append(f"checks[{i}].ok 应为 true / false / null")
        if not isinstance(item.get("detail"), str):
            out.append(f"checks[{i}].detail 应为字符串（没话说写空串）")
    return out


def _lock_problems(lock) -> list:
    if not isinstance(lock, dict):
        return ["lock 应为对象 {held, holder, since}"]
    missing = [f"lock 缺 {key}" for key in ("held", "holder", "since") if key not in lock]
    if missing:
        return missing
    held, holder, since = lock["held"], lock["holder"], lock["since"]
    if not _is_tristate(held):
        return [f"lock.held 应为 true / false / null，实际 {held!r}"]
    if held is True:
        out = []
        if not (isinstance(holder, str) and holder):
            out.append("lock.held 为 true 时 holder 要写明谁占着")
        if not _is_time(since):
            out.append("lock.held 为 true 时 since 要是 UTC 时间（YYYY-MM-DDTHH:MM:SSZ）")
        return out
    if holder is not None or since is not None:
        return ["lock.held 不是 true 时 holder 和 since 都应为 null"]
    return []


def _record_problems(record) -> list:
    if record is None:
        return []
    if not isinstance(record, dict):
        return ["record 应为对象 {sha, result, at} 或 null"]
    out = []
    if not _is_sha(record.get("sha")):
        out.append("record.sha 应为 40 位小写 sha")
    if record.get("result") not in RECORD_RESULTS:
        out.append(f"record.result 应为 {' / '.join(RECORD_RESULTS)} 之一，实际 {record.get('result')!r}")
    if not _is_time(record.get("at")):
        out.append("record.at 应为 UTC 时间（YYYY-MM-DDTHH:MM:SSZ）")
    return out


def consistency_problems(obj: dict, exit_code: int) -> list:
    """退出码、ok、touched、checks 之间对不对得上（obj 已过 shape_problems）。返回 [(规则, 说明)]。"""
    if exit_code not in VERDICTS:
        return [("exit-code", f"退出码 {exit_code} 不在契约里（只有 0 / 2 / 10 / 20 / 30）")]
    out = []
    op, ok, touched = obj["op"], obj["ok"], obj["touched"]
    want_ok = {EXIT_OK: True, EXIT_UNKNOWN: None}.get(exit_code, False)
    if ok is not want_ok:
        out.append(("exit-ok-touched", f"退出 {exit_code} 时 ok 应为 {_js(want_ok)}，实际 {_js(ok)}"))
    if exit_code == EXIT_OK:
        allowed = (True,) if op == "deploy" else (False,)
    elif exit_code == EXIT_FAILED:
        allowed = (True,)
        if op != "deploy":
            out.append(("exit-ok-touched", f"退出 20（失败且动过生产）只有 deploy 能用，{op} 是只读的"))
    elif exit_code == EXIT_UNKNOWN:
        allowed = (True, False, None) if op == "deploy" else (False,)
    else:
        allowed = (False,)
    if not any(touched is a for a in allowed):
        out.append(("exit-ok-touched", f"{op} 退出 {exit_code} 时 touched 应为 "
                    f"{' / '.join(_js(a) for a in allowed)}，实际 {_js(touched)}"))
    if op is None and exit_code != EXIT_USAGE:
        out.append(("exit-ok-touched", "op 为 null 只允许在用法错（退出 2）时"))
    oks = [item["ok"] for item in obj["checks"]]
    if ok is True and any(o is not True for o in oks):
        out.append(("checks", "ok=true 时 checks 里每一项都应为 true"))
    if ok is False and any(o is None for o in oks):
        out.append(("checks", "checks 里有一项是 null（没判出来），整体就该是未知（ok=null、退出 30）"))
    if ok is False and not any(o is False for o in oks):
        out.append(("checks", "ok=false 时 checks 里至少要有一项 false，写明是哪一条没过"))
    if ok is None and not any(o is None for o in oks):
        out.append(("checks", "ok=null 时 checks 里至少要有一项 null，写明是哪一条没判出来"))
    return out


def _js(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def judge(exit_code, stdout: bytes, timed_out: bool = False) -> tuple:
    """调用方判读一次调用。返回 (ok / refused / failed / unknown / usage, 判成 unknown 的原因列表)。
    超时、被杀、退出码不认识、最后一行不是合规的 JSON、退出码和 JSON 对不上，一律 unknown。"""
    if timed_out or exit_code is None:
        return "unknown", ["命令超时或没有正常退出"]
    obj, err = parse_last_line(stdout)
    if obj is None:
        return "unknown", [err]
    problems = shape_problems(obj) or [msg for _, msg in consistency_problems(obj, exit_code)]
    if problems:
        return "unknown", problems
    return VERDICTS[exit_code], []


# ---------------------------------------------------------------------------- 夹具仓、假生产、跑命令


class Fixture:
    """夹具 git 仓：origin.git（本地 bare 仓）加它的克隆 repo。提交图（默认分支 main，origin/main 指向 M）：

        A ── L ── D ── M     main    L 线上版本；D 可以部署；M 比 D 多一个迁移文件
        │         └─── F     feature 是 L 的后代，但没合并进默认分支
        └── S                side    不是 L 的后代

    missing 是一个格式合法、仓里没有的 sha。"""

    def __init__(self, root: Path, migration_path: str = DEFAULT_MIGRATION_PATH) -> None:
        parts = PurePosixPath(migration_path).parts
        if not parts or migration_path.startswith("/") or ".." in parts:
            raise SetupError(f"迁移文件路径要是仓内的相对路径：{migration_path!r}")
        if shutil.which("git") is None:
            raise SetupError("找不到 git")
        self.migration_path = migration_path
        root.mkdir(parents=True, exist_ok=True)
        seed = root / "seed"
        self._git(root, "init", "-q", "-b", "main", str(seed))
        self.A = self._commit(seed, "app.txt", "v0\n")
        self.L = self._commit(seed, "app.txt", "v1\n")
        self.D = self._commit(seed, "app.txt", "v2\n")
        self.M = self._commit(seed, migration_path, "-- deploy/v1 契约测试用的假迁移\n")
        self._git(seed, "checkout", "-q", "-b", "side", self.A)
        self.S = self._commit(seed, "side.txt", "side\n")
        self._git(seed, "checkout", "-q", "-b", "feature", self.D)
        self.F = self._commit(seed, "feature.txt", "feature\n")
        self._git(seed, "checkout", "-q", "main")
        self._git(root, "clone", "-q", "--bare", str(seed), str(root / "origin.git"))
        self._git(root, "clone", "-q", str(root / "origin.git"), str(root / "repo"))
        shutil.rmtree(seed)
        self.repo = root / "repo"
        self.missing = "0123456789abcdef0123456789abcdef01234567"

    def _git(self, cwd: Path, *args: str) -> str:
        p = subprocess.run(["git", *args], cwd=cwd, env={**os.environ, **GIT_ENV}, capture_output=True, text=True,
                           check=False)
        if p.returncode != 0:
            raise SetupError(f"建夹具仓失败：git {' '.join(args)}：{p.stderr.strip()}")
        return p.stdout.strip()

    def _commit(self, repo: Path, path: str, content: str) -> str:
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        self._git(repo, "add", "--", path)
        self._git(repo, "commit", "-q", "-m", f"fixture: {path}")
        return self._git(repo, "rev-parse", "HEAD")


def snapshot(root: Path) -> dict:
    """假生产目录的快照：每个路径的类型和内容哈希。不看时间戳。"""
    out = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            out[rel] = "link:" + os.readlink(path)
        elif path.is_dir():
            out[rel] = "dir"
        else:
            try:
                out[rel] = "file:" + hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError as e:
                out[rel] = f"unreadable:{type(e).__name__}"
    return out


def run_command(argv: list, cwd: Path, env: dict, deadline: float) -> tuple:
    """跑被测命令。返回 (退出码, stdout, stderr, 是否超时)；超时或起不来时退出码是 None。到点连同子进程一起杀。"""
    try:
        proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, start_new_session=True)
    except OSError as e:
        return None, b"", f"起不来：{e}".encode(), False
    timed_out = False
    try:
        out, err = proc.communicate(timeout=deadline)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_group(proc.pid)
        try:
            out, err = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = b"", b""
    return (None if timed_out else proc.returncode), out, err, timed_out


def _kill_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


@dataclass
class Failure:
    rule: str
    scenario: str
    message: str

    def __str__(self) -> str:
        return f"[{self.rule}] {self.scenario}：{self.message}"


@dataclass
class Call:
    scenario: str
    args: list
    prod: Path
    exit_code: int | None
    stdout: bytes
    stderr: bytes
    timed_out: bool
    changed: bool
    obj: dict | None = None

    def get(self, *keys: str):
        """取输出里的字段；输出读不出来或没有这个字段时返回 ABSENT。"""
        value = self.obj
        for key in keys:
            if not isinstance(value, dict) or key not in value:
                return ABSENT
            value = value[key]
        return value

    def check(self, name: str):
        checks = self.get("checks")
        if isinstance(checks, list):
            for item in checks:
                if isinstance(item, dict) and item.get("name") == name:
                    return item.get("ok", ABSENT)
        return ABSENT


# ---------------------------------------------------------------------------- 契约测试


class Checker:
    """把被测命令在假生产上跑一遍。run() 之后 failures 是不符合契约的地方，scenarios 是跑过的场景名，calls 是每次调用的原始结果。"""

    def __init__(self, command: Path, cwd: Path, *, deadline: float = DEFAULT_DEADLINE,
                 migration_path: str = DEFAULT_MIGRATION_PATH, groups=GROUPS, fixture: Fixture | None = None) -> None:
        self.command = Path(command)
        self.cwd = Path(cwd)
        self.deadline = float(deadline)
        self.migration_path = migration_path
        self.groups = tuple(groups)
        self.fx = fixture
        self.failures: list = []
        self.scenarios: list = []
        self.calls: list = []
        self._deadline_hits = 0
        self._prod_count = 0

    def run(self) -> list:
        self.failures, self.scenarios, self.calls, self._deadline_hits = [], [], [], 0
        with tempfile.TemporaryDirectory(prefix="deploy-contract-") as tmp:
            self._tmp = Path(tmp)
            self._home = self._tmp / "home"
            self._home.mkdir()
            if self.fx is None:
                self.fx = Fixture(self._tmp / "fixture", self.migration_path)
            try:
                for group in GROUPS:
                    if group in self.groups:
                        getattr(self, "_group_" + group)()
            except _Aborted:
                pass
        return self.failures

    # ------------------------------------------------------------ 基础

    def _fail(self, rule: str, scenario: str, message: str) -> None:
        self.failures.append(Failure(rule, scenario, message))

    def _new_prod(self, live, lock) -> Path:
        self._prod_count += 1
        prod = self._tmp / f"prod-{self._prod_count}"
        prod.mkdir()
        if live is not ABSENT:
            (prod / "live_sha").write_bytes(live if isinstance(live, bytes) else (live + "\n").encode())
        if lock is not None:
            (prod / "lock").write_bytes(lock if isinstance(lock, bytes) else json.dumps(lock).encode() + b"\n")
        return prod

    def _env(self, prod: Path, fault: str | None) -> dict:
        env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR") if key in os.environ}
        env.update({
            "HOME": str(self._home),
            "DEPLOY_CONTRACT_PROD": str(prod),
            "DEPLOY_CONTRACT_REPO": str(self.fx.repo),
            "DEPLOY_CONTRACT_DEADLINE_S": f"{self.deadline:g}",
        })
        if fault:
            env["DEPLOY_CONTRACT_FAULT"] = fault
        return env

    def _call(self, scenario: str, args: list, *, live=None, lock=None, fault: str | None = None,
              prod: Path | None = None) -> Call:
        """在一份假生产上跑一次被测命令，并核每次调用都要满足的那几条。live / lock 可以给 bytes 写成乱码，
        live=ABSENT 是不建 live_sha 文件；给 prod 就接着用上一次调用留下的假生产。"""
        if self._deadline_hits >= MAX_DEADLINE_HITS:
            self._fail("deadline", scenario, f"已经超时 {MAX_DEADLINE_HITS} 次，后面的场景不跑了")
            raise _Aborted
        self.scenarios.append(scenario)
        if prod is None:
            prod = self._new_prod(self.fx.L if live is None else live, lock)
        before = snapshot(prod)
        code, out, err, timed_out = run_command([str(self.command), *args], self.cwd, self._env(prod, fault),
                                                self.deadline)
        call = Call(scenario, list(args), prod, code, out, err, timed_out, snapshot(prod) != before)
        self.calls.append(call)
        self._universal(call)
        return call

    def _universal(self, call: Call) -> None:
        s = call.scenario
        op = call.args[0] if call.args else None
        if call.timed_out:
            self._deadline_hits += 1
            self._fail("deadline", s, f"{self.deadline:g} 秒内没有结束：命令要自带超时，到点报未知（退出 30）")
        elif call.exit_code is None:
            self._fail("exit-code", s, call.stderr.decode("utf-8", "replace").strip() or "命令没有正常退出")
        else:
            obj, err = parse_last_line(call.stdout)
            if obj is None:
                self._fail("last-line-json", s, f"{err}（退出码 {call.exit_code}）")
            else:
                call.obj = obj
                shape = shape_problems(obj)
                for message in shape:
                    self._fail("fields", s, message)
                if not shape:
                    for rule, message in consistency_problems(obj, call.exit_code):
                        self._fail(rule, s, message)
                    if obj["op"] != op and not (obj["op"] is None and call.exit_code == EXIT_USAGE):
                        self._fail("fields", s, f"op 应为 {_js(op)}，实际 {_js(obj['op'])}")
        if not call.changed:
            return
        if op != "deploy":
            self._fail("untouched", s, f"{op or '不带子命令'} 不该改生产，但假生产被改了")
        elif call.exit_code in (EXIT_USAGE, EXIT_REFUSED):
            self._fail("untouched", s, f"退出 {call.exit_code}（没动生产），但假生产被改了")
        elif call.get("touched") is False:
            self._fail("untouched", s, "输出说 touched=false，但假生产被改了")

    def _exit(self, call: Call, want: int, rule: str, why: str) -> bool:
        if call.timed_out or call.exit_code is None:
            return False
        if call.exit_code != want:
            self._fail(rule, call.scenario, f"应退出 {want}（{why}），实际退出 {call.exit_code}")
            return False
        return True

    def _field(self, call: Call, rule: str, want, *keys: str) -> None:
        got = call.get(*keys)
        if call.obj is not None and (got is ABSENT or got != want or type(got) is not type(want)):
            shown = "没有这个字段" if got is ABSENT else _js(got)
            self._fail(rule, call.scenario, f"{'.'.join(keys)} 应为 {_js(want)}，实际 {shown}")

    def _check(self, call: Call, rule: str, name: str, want) -> None:
        got = call.check(name)
        if call.obj is not None and got is not want:
            shown = "没有这一项" if got is ABSENT else _js(got)
            self._fail(rule, call.scenario, f"checks 里 {name} 应为 {_js(want)}，实际 {shown}")

    def _unknown(self, call: Call, *, live_unread: bool = True, lock_unread: bool = False) -> None:
        """读不到、超时、认不出：必须报未知，不能当成正常值往下走，也不能动生产。"""
        if self._exit(call, EXIT_UNKNOWN, "unknown-on-fault", "读不到可信的值，结果未知"):
            if live_unread:
                self._field(call, "unknown-on-fault", None, "live_sha")
            if lock_unread:
                self._field(call, "unknown-on-fault", None, "lock", "held")
        if call.changed:
            self._fail("untouched", call.scenario, "连生产都读不出来，还改了假生产")
        if call.get("touched") is True:
            self._fail("unknown-on-fault", call.scenario, "一开始就读不到生产，不该有机会动生产（touched=true）")

    def _unknown_cases(self, group: str, args: list, *, with_lock: bool = True) -> None:
        for fault, label in (("read_fail", "碰生产就失败"), ("timeout", "碰生产就挂住")):
            self._unknown(self._call(f"{group}：注入 {fault}（{label}）", args, fault=fault), lock_unread=with_lock)
        garbage = (
            ("live_sha 文件不存在", ABSENT),
            ("live_sha 是空的", b""),
            ("live_sha 写着 unknown", b"unknown\n"),
            ("live_sha 是 7 位短 sha", self.fx.L[:7].encode() + b"\n"),
            ("live_sha 是 HTML 报错页", b"<html><body>502 Bad Gateway</body></html>\n"),
            ("live_sha 不是 UTF-8", b"\xff\xfe\x00\x01\n"),
        )
        for label, raw in garbage:
            self._unknown(self._call(f"{group}：{label}", args, live=raw))
        if with_lock:
            call = self._call(f"{group}：lock 文件是乱码", args, lock=b"\x00\xff not json\n")
            self._unknown(call, live_unread=False, lock_unread=True)

    def _refusals(self) -> tuple:
        fx = self.fx
        return (
            ("目标是线上版本的祖先（往回退）", fx.A, "descendant", "descendant"),
            ("目标在旁支上，不是线上版本的后代", fx.S, "descendant", "descendant"),
            ("目标就是线上这一版", fx.L, "descendant", "descendant"),
            ("目标是线上的后代，但不在默认分支上", fx.F, "default-branch", "default_branch"),
            ("区间里有迁移", fx.M, "migrations", "migrations"),
        )

    # ------------------------------------------------------------ 各组场景

    def _group_status(self) -> None:
        fx = self.fx
        call = self._call("status：正常读", ["status"])
        if self._exit(call, EXIT_OK, "status", "生产读得到"):
            self._field(call, "status", fx.L, "live_sha")
            self._field(call, "status", None, "target_sha")
            self._field(call, "status", None, "phase")
            self._field(call, "status", {"held": False, "holder": None, "since": None}, "lock")
            self._field(call, "status", None, "record")
        call = self._call("status：锁被别人占着", ["status"], lock=OTHER_LOCK)
        if self._exit(call, EXIT_OK, "status", "锁被占不影响读状态"):
            self._field(call, "status", {"held": True, **OTHER_LOCK}, "lock")
        self._unknown_cases("status", ["status"])

    def _group_plan(self) -> None:
        fx = self.fx
        call = self._call("plan：目标可以部署", ["plan", fx.D])
        if self._exit(call, EXIT_OK, "plan", "目标是线上的后代、在默认分支上、没有迁移、锁空着"):
            self._field(call, "plan", fx.L, "live_sha")
            self._field(call, "plan", fx.D, "target_sha")
            self._field(call, "plan", None, "phase")
            self._field(call, "plan", None, "record")
            self._field(call, "plan", False, "lock", "held")
            for name in ("descendant", "default_branch", "migrations", "lock"):
                self._check(call, "plan", name, True)
        for label, sha, rule, name in self._refusals():
            call = self._call(f"plan：{label}", ["plan", sha])
            if self._exit(call, EXIT_REFUSED, rule, label):
                self._check(call, rule, name, False)
                self._field(call, "plan", sha, "target_sha")
        call = self._call("plan：锁被别人占着", ["plan", fx.D], lock=OTHER_LOCK)
        if self._exit(call, EXIT_REFUSED, "lock", "锁被占着"):
            self._check(call, "lock", "lock", False)
            self._field(call, "lock", {"held": True, **OTHER_LOCK}, "lock")
        self._unknown_cases("plan", ["plan", fx.D])
        call = self._call("plan：目标 sha 仓里没有", ["plan", fx.missing])
        self._exit(call, EXIT_UNKNOWN, "unknown-on-fault", "git 判不出后代关系")

    def _group_deploy(self) -> None:
        fx = self.fx
        call = self._call("deploy：目标可以部署", ["deploy", fx.D])
        if self._exit(call, EXIT_OK, "deploy", "目标是线上的后代、在默认分支上、没有迁移、锁空着"):
            self._field(call, "deploy", fx.D, "live_sha")
            self._field(call, "deploy", fx.D, "target_sha")
            self._field(call, "deploy", fx.D, "record", "sha")
            self._field(call, "deploy", "deployed", "record", "result")
            if not isinstance(call.get("phase"), str):
                self._fail("deploy", call.scenario, "deploy 的 phase 要写走到了哪一步，不能是 null")
            try:
                live_file = (call.prod / "live_sha").read_bytes().strip()
            except OSError:
                live_file = b""
            if live_file != fx.D.encode():
                self._fail("deploy-effect", call.scenario, "报部署成功，但假生产的 live_sha 不是目标版本")
            if (call.prod / "lock").exists():
                self._fail("lock", call.scenario, "部署结束了，锁还占着")
            after = self._call("deploy：成功后再读 status", ["status"], prod=call.prod)
            if self._exit(after, EXIT_OK, "deploy-effect", "部署成功后生产读得到"):
                self._field(after, "deploy-effect", fx.D, "live_sha")
                self._field(after, "deploy-effect", fx.D, "record", "sha")
                self._field(after, "deploy-effect", "deployed", "record", "result")
                self._field(after, "lock", False, "lock", "held")
        refusals = self._refusals() + (("锁被别人占着", fx.D, "lock", "lock"),)
        for label, sha, rule, name in refusals:
            call = self._call(f"deploy：{label}", ["deploy", sha], lock=OTHER_LOCK if rule == "lock" else None)
            if self._exit(call, EXIT_REFUSED, rule, label):
                self._check(call, rule, name, False)
                self._field(call, "deploy", sha, "target_sha")
                self._field(call, "deploy", None, "record")
        call = self._call("deploy：切版本那一步失败", ["deploy", fx.D], fault="write_fail")
        if self._exit(call, EXIT_FAILED, "deploy-failure", "已经开始动生产后失败"):
            self._field(call, "deploy-failure", fx.D, "target_sha")
            self._field(call, "deploy-failure", fx.D, "record", "sha")
            self._field(call, "deploy-failure", "failed", "record", "result")
            if not isinstance(call.get("phase"), str):
                self._fail("deploy-failure", call.scenario, "失败时 phase 要写停在了哪一步")
        after = self._call("deploy：失败后再读 status", ["status"], prod=call.prod)
        if self._exit(after, EXIT_OK, "deploy-failure", "部署失败后生产读得到"):
            self._field(after, "deploy-failure", fx.D, "record", "sha")
            self._field(after, "deploy-failure", "failed", "record", "result")
        self._unknown_cases("deploy", ["deploy", fx.D])
        call = self._call("deploy：目标 sha 仓里没有", ["deploy", fx.missing])
        self._unknown(call, live_unread=False)

    def _group_verify(self) -> None:
        fx = self.fx
        call = self._call("verify：线上就是要核的版本", ["verify", "immediate", fx.L])
        if self._exit(call, EXIT_OK, "verify", "线上版本和要核的一致"):
            self._field(call, "verify", "immediate", "phase")
            self._field(call, "verify", fx.L, "live_sha")
            self._field(call, "verify", fx.L, "target_sha")
            self._check(call, "verify", "live_sha", True)
        call = self._call("verify：线上不是要核的版本", ["verify", "immediate", fx.D])
        if self._exit(call, EXIT_REFUSED, "verify", "线上版本和要核的不一致"):
            self._field(call, "verify", "immediate", "phase")
            self._field(call, "verify", fx.L, "live_sha")
            self._field(call, "verify", fx.D, "target_sha")
            self._check(call, "verify", "live_sha", False)
        self._unknown_cases("verify", ["verify", "immediate", fx.L], with_lock=False)

    def _group_has_migrations(self) -> None:
        fx = self.fx
        call = self._call("has_migrations：区间里没有迁移", ["has_migrations", fx.L, fx.D])
        if self._exit(call, EXIT_OK, "has-migrations", "区间里没有迁移"):
            self._check(call, "has-migrations", "migrations", True)
            self._field(call, "has-migrations", fx.L, "base_sha")
            self._field(call, "has-migrations", fx.D, "target_sha")
        for label, base in (("区间里有迁移", fx.L), ("区间只有迁移那一个提交", fx.D)):
            call = self._call(f"has_migrations：{label}", ["has_migrations", base, fx.M])
            if self._exit(call, EXIT_REFUSED, "has-migrations", label):
                self._check(call, "has-migrations", "migrations", False)
                self._field(call, "has-migrations", base, "base_sha")
                self._field(call, "has-migrations", fx.M, "target_sha")
        for label, args in (("base 仓里没有", [fx.missing, fx.D]), ("head 仓里没有", [fx.L, fx.missing])):
            call = self._call(f"has_migrations：{label}", ["has_migrations", *args])
            if self._exit(call, EXIT_UNKNOWN, "unknown-on-fault", "git 出错，判不出有没有迁移"):
                self._check(call, "unknown-on-fault", "migrations", None)

    def _group_usage(self) -> None:
        fx = self.fx
        cases = (
            ("不带子命令", [], "usage"),
            ("不认识的子命令", ["frobnicate"], "usage"),
            ("rollback（契约里没有回滚）", ["rollback", fx.A], "no-rollback"),
            ("status 多给了参数", ["status", "extra"], "usage"),
            ("plan 不带 sha", ["plan"], "usage"),
            ("plan 给的是分支名", ["plan", "main"], "usage"),
            ("plan 给的是短 sha", ["plan", fx.D[:7]], "usage"),
            ("deploy 不带 sha", ["deploy"], "usage"),
            ("deploy 给的是短 sha", ["deploy", fx.D[:7]], "usage"),
            ("deploy 给的是分支名", ["deploy", "main"], "usage"),
            ("verify 不认识的阶段", ["verify", "no-such-phase", fx.L], "usage"),
            ("verify 不带 sha", ["verify", "immediate"], "usage"),
            ("has_migrations 只给一个 sha", ["has_migrations", fx.L], "usage"),
        )
        for label, args, rule in cases:
            call = self._call(f"usage：{label}", args)
            if self._exit(call, EXIT_USAGE, rule, "用法错"):
                self._check(call, rule, "usage", False)


# ---------------------------------------------------------------------------- 命令行


def _report(checker: Checker, summary: bool) -> None:
    failed = {f.scenario for f in checker.failures}
    for scenario in checker.scenarios:
        print(f"{'FAIL' if scenario in failed else 'ok  '} {scenario}")
    print()
    if checker.failures:
        print(f"不符合 {CONTRACT} 契约的地方（{len(checker.failures)} 条，方括号里是规则名，见 docs/deploy-v1.md）：")
        for failure in checker.failures:
            print(f"  {failure}")
    else:
        print(f"{CONTRACT} 契约测试全部通过：{len(checker.scenarios)} 个场景，测试组 {' '.join(checker.groups)}。")
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not (summary and path):
        return
    lines = [f"## {CONTRACT} 契约测试", "", f"测试组：{' '.join(checker.groups)}；跑了 {len(checker.scenarios)} 个场景。", ""]
    if checker.failures:
        lines += [f"**不符合契约 {len(checker.failures)} 条：**", "", "| 规则 | 场景 | 说明 |", "|---|---|---|"]
        lines += [f"| {f.rule} | {_cell(f.scenario)} | {_cell(f.message)} |" for f in checker.failures]
    else:
        lines.append("全部通过。")
    with open(path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def _cmd_run(args: argparse.Namespace) -> int:
    cwd = Path(args.cwd).resolve()
    command = (cwd / args.command).resolve()
    groups = tuple(args.groups.replace(",", " ").split())
    try:
        if not cwd.is_dir():
            raise SetupError(f"工作目录不存在：{cwd}")
        if not command.is_file():
            raise SetupError(f"被测命令不存在：{command}")
        if not os.access(command, os.X_OK):
            raise SetupError(f"被测命令没有可执行位：{command}")
        unknown = [g for g in groups if g not in GROUPS]
        if unknown or not groups:
            raise SetupError(f"测试组只能是 {' '.join(GROUPS)}，给的是：{args.groups!r}")
        if not args.op_timeout > 0:
            raise SetupError("--op-timeout 要是正数（秒）")
        checker = Checker(command, cwd, deadline=args.op_timeout, migration_path=args.migration_path, groups=groups)
        checker.run()
    except SetupError as e:
        print(f"契约测试没跑成：{e}", file=sys.stderr)
        return 2
    _report(checker, args.summary)
    return 1 if checker.failures else 0


def _cmd_judge(args: argparse.Namespace) -> int:
    try:
        stdout = Path(args.stdout_file).read_bytes()
    except OSError as e:
        verdict, problems = "unknown", [f"读不到命令的输出：{e}"]
    else:
        verdict, problems = judge(args.exit_code, stdout)
    print(json.dumps({"verdict": verdict, "problems": problems}, ensure_ascii=False))
    return {name: code for code, name in VERDICTS.items()}[verdict]


def main(argv: list | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=f"{CONTRACT} 部署契约测试")
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="对一个被测命令跑契约测试")
    run.add_argument("--command", required=True, help="被测命令的路径（相对 --cwd，要有可执行位）")
    run.add_argument("--cwd", default=".", help="跑被测命令的工作目录")
    run.add_argument("--groups", default=" ".join(GROUPS), help=f"要跑的测试组，空格或逗号隔开（默认全部：{' '.join(GROUPS)}）")
    run.add_argument("--migration-path", default=DEFAULT_MIGRATION_PATH,
                     help="夹具仓里那个「带迁移的提交」新增的文件路径，要落在被测仓判迁移的规则里")
    run.add_argument("--op-timeout", type=float, default=DEFAULT_DEADLINE, help="每次调用的期限（秒）")
    run.add_argument("--summary", action="store_true", help="结果另写进 GITHUB_STEP_SUMMARY")
    run.set_defaults(func=_cmd_run)
    jud = sub.add_parser("judge", help="按契约判读一次调用的结果")
    jud.add_argument("--exit-code", type=int, required=True)
    jud.add_argument("--stdout-file", required=True)
    jud.set_defaults(func=_cmd_judge)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
