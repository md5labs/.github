#!/usr/bin/env python3
"""deploy/v1 部署契约的契约测试（deploy-contract.yml 的判断逻辑）。契约全文见 docs/deploy-v1.md。只用标准库。

  run    给一个被测命令的路径，在假生产目录和夹具 git 仓上把各个子命令跑一遍，逐条核契约。
         退出码：0 全部符合；1 有不符合的；2 用法或准备出错（不在托管机上、命令不存在、测试组写错等）。
  judge  调用方判读：给一次调用的退出码和 stdout，判成 ok / refused / failed / unknown / usage。认不出的一律 unknown。

run 会真的调被测命令的 deploy，所以有三层防护，前一层不成立就不往下走：
  1. 只在 GitHub 托管机上跑（用完即弃、没有生产凭据）。不是托管机就拒跑，一条命令都不发。
  2. 先握手，握手不过就停，后面的命令一条都不发：
     - status：什么生产入口都不给时必须拒绝运行（主机和凭据没有写死）；再读回假生产里一次性的随机 sha 和随机的锁持有人
       （它读的确实是假生产）。
     - deploy：先发一条部署不了的探测（目标是线上版本的祖先，锁还被随机持有人占着），它必须拒绝并报出假生产的线上版本
       和这个持有人；然后第一次真部署必须报成功、并且假生产的 live_sha 真的换成了目标。
     夹具仓每次运行随机造：所有 sha、默认分支名都只存在于这一次的夹具仓里，任何真实仓库里都没有。
     契约里没有 rollback，这里也不调它。
  3. 跑被测命令时 HOME 换成空的临时目录，环境变量只留 PATH、语言、TMPDIR 和下面四个。

被测命令通过环境变量拿到假生产和夹具仓（接口见 docs/deploy-v1.md「契约测试」一节）：
  DEPLOY_CONTRACT_PROD        假生产目录。live_sha 文件是线上版本，lock 文件存在就是锁被占着；别的文件归被测命令自己用。
  DEPLOY_CONTRACT_REPO        夹具 git 仓（origin 是本地 bare 仓；默认分支名每次随机，看 origin/HEAD，不叫 main）。
  DEPLOY_CONTRACT_FAULT       出错注入：read_fail、timeout、write_fail、readback_fail、lost_after_write、
                              lost_after_record、hold_before_lock、hold_after_lock。
  DEPLOY_CONTRACT_DEADLINE_S  每次调用的期限（秒），到点还没结束就被杀并判红。

测试在 tests/test_deploy_contract.py，合规和不合规的假实现在 tests/deploy_contract_fakes/。
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

CONTRACT = "deploy/v1"
OPS = ("status", "plan", "deploy", "verify", "has_migrations")
GROUPS = OPS + ("usage",)
FIELDS = ("contract", "repo", "op", "ok", "live_sha", "target_sha", "touched", "phase", "checks", "lock", "record")
OP_FIELDS = {"has_migrations": ("base_sha",)}
EXIT_OK, EXIT_USAGE, EXIT_REFUSED, EXIT_FAILED, EXIT_UNKNOWN = 0, 2, 10, 20, 30
VERDICTS = {EXIT_OK: "ok", EXIT_USAGE: "usage", EXIT_REFUSED: "refused", EXIT_FAILED: "failed", EXIT_UNKNOWN: "unknown"}
RECORD_RESULTS = ("deployed", "failed", "unknown")
GUARD_CHECKS = ("descendant", "default_branch", "migrations", "lock")
REQUIRED_CHECKS = {"plan": GUARD_CHECKS, "deploy": GUARD_CHECKS, "verify": ("live_sha",), "has_migrations": ("migrations",)}
USAGE_NULL_FIELDS = ("live_sha", "target_sha", "phase", "record")

SHA_RE = re.compile(r"[0-9a-f]{40}")
REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
CHECK_NAME_RE = re.compile(r"[a-z][a-z0-9_]*")
TIME_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")

DEFAULT_MIGRATION_PATH = "migrations/0001_deploy_contract_test.sql"
NON_ASCII_MIGRATION_NAME = "迁移_契约测试.sql"
MOVED_MIGRATION_PATH = "deploy_contract_moved_out.sql"
DEFAULT_DEADLINE = 60.0
MAX_DEADLINE_HITS = 3
OTHER_LOCK = {"holder": "deploy-contract-test", "since": "2026-01-02T03:04:05Z"}
LOCK_FREE = {"held": False, "holder": None, "since": None}
HOLD_POINTS = ("hold_before_lock", "hold_after_lock")
HOLD_FILES = tuple(f"{point}.{mark}" for point in HOLD_POINTS for mark in ("waiting", "resume"))
ABSENT = object()

GIT_ENV = {
    "GIT_AUTHOR_NAME": "deploy-contract", "GIT_AUTHOR_EMAIL": "deploy-contract@example.invalid",
    "GIT_COMMITTER_NAME": "deploy-contract", "GIT_COMMITTER_EMAIL": "deploy-contract@example.invalid",
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
}


class SetupError(Exception):
    """契约测试自己没准备好，或者环境不允许跑（不是被测命令的问题）。"""


class _Aborted(Exception):
    pass


def require_hosted_runner(environ=None) -> None:
    """契约测试会真的调被测命令的 deploy：只在用完即弃、没有生产凭据的 GitHub 托管机上跑，确认不了就拒绝。"""
    environ = os.environ if environ is None else environ
    if environ.get("GITHUB_ACTIONS") == "true" and environ.get("RUNNER_ENVIRONMENT") == "github-hosted":
        return
    raise SetupError(
        "契约测试会真的调被测命令的 deploy，只在 GitHub 托管机上跑（GITHUB_ACTIONS=true 且 RUNNER_ENVIRONMENT=github-hosted）。"
        "这里不是托管机，拒绝运行：自托管 runner 和开发机上可能有生产凭据。把改动推到 PR，让 deploy-contract 工作流去跑。")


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
    """YYYY-MM-DDTHH:MM:SSZ，而且得是日历上真有的时刻（2 月 31 日、24 点、第 60 秒都不算）。"""
    if not (isinstance(value, str) and TIME_RE.fullmatch(value)):
        return False
    try:
        datetime.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return False
    return True


def _is_tristate(value) -> bool:
    return value is True or value is False or value is None


def _keys_problems(what: str, obj: dict, allowed: tuple) -> list:
    out = [f"{what}缺 {key}" for key in allowed if key not in obj]
    out += [f"{what}多了契约里没有的字段 {key}" for key in obj if key not in allowed]
    return out


def shape_problems(obj: dict) -> list:
    """字段齐不齐、类型对不对、有没有契约里没有的字段。返回问题列表，空 = 合规。"""
    op = obj.get("op")
    allowed = FIELDS + (OP_FIELDS.get(op, ()) if isinstance(op, str) else ())
    out = [f"缺字段 {key}" for key in FIELDS if key not in obj]
    out += [f"多了契约里没有的字段 {key}" for key in obj if key not in allowed]
    if out:
        return out
    if obj["contract"] != CONTRACT:
        out.append(f"contract 应为 \"{CONTRACT}\"，实际 {obj['contract']!r}")
    if not (isinstance(obj["repo"], str) and REPO_RE.fullmatch(obj["repo"])):
        out.append(f"repo 应为 owner/name，实际 {obj['repo']!r}")
    if op is not None and op not in OPS:
        out.append(f"op 应为 {' / '.join(OPS)} 之一（用法错时可为 null），实际 {op!r}")
    for key in ("ok", "touched"):
        if not _is_tristate(obj[key]):
            out.append(f"{key} 应为 true / false / null，实际 {obj[key]!r}")
    for key in ("live_sha", "target_sha"):
        if obj[key] is not None and not _is_sha(obj[key]):
            out.append(f"{key} 应为 40 位小写 sha 或 null，实际 {obj[key]!r}")
    if "base_sha" in obj and not _is_sha(obj["base_sha"]):
        out.append(f"base_sha 应为 40 位小写 sha，实际 {obj['base_sha']!r}")
    if obj["phase"] is not None and not (isinstance(obj["phase"], str) and obj["phase"]):
        out.append(f"phase 应为非空字符串或 null，实际 {obj['phase']!r}")
    out += _checks_problems(obj["checks"]) + _lock_problems(obj["lock"]) + _record_problems(obj["record"])
    return out


def _checks_problems(checks) -> list:
    if not isinstance(checks, list):
        return [f"checks 应为数组，实际 {type(checks).__name__}"]
    out = []
    seen = set()
    for i, item in enumerate(checks):
        if not isinstance(item, dict):
            out.append(f"checks[{i}] 应为对象")
            continue
        problems = _keys_problems(f"checks[{i}] ", item, ("name", "ok", "detail"))
        if problems:
            out += problems
            continue
        if not (isinstance(item["name"], str) and CHECK_NAME_RE.fullmatch(item["name"])):
            out.append(f"checks[{i}].name 应为小写字母、数字、下划线组成的名字，实际 {item['name']!r}")
        elif item["name"] in seen:
            out.append(f"checks 里 {item['name']} 出现了两次")
        else:
            seen.add(item["name"])
        if not _is_tristate(item["ok"]):
            out.append(f"checks[{i}].ok 应为 true / false / null")
        if not isinstance(item["detail"], str):
            out.append(f"checks[{i}].detail 应为字符串（没话说写空串）")
    return out


def _lock_problems(lock) -> list:
    if not isinstance(lock, dict):
        return ["lock 应为对象 {held, holder, since}"]
    problems = _keys_problems("lock ", lock, ("held", "holder", "since"))
    if problems:
        return problems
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
    out = _keys_problems("record ", record, ("sha", "result", "at"))
    if out:
        return out
    if not _is_sha(record["sha"]):
        out.append("record.sha 应为 40 位小写 sha")
    if record["result"] not in RECORD_RESULTS:
        out.append(f"record.result 应为 {' / '.join(RECORD_RESULTS)} 之一，实际 {record['result']!r}")
    if not _is_time(record["at"]):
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


def op_problems(obj: dict, exit_code: int) -> list:
    """各子命令自己必须有的检查项和字段，以及字段之间不能互相矛盾（obj 已过 shape_problems 和 consistency_problems）。
    返回 [(规则, 说明)]。公共字段都对、退出码也对得上，但没带这些，就没有证据说明检查真的做过，同样不合规。"""
    op, ok, touched, record = obj["op"], obj["ok"], obj["touched"], obj["record"]
    live, target, held = obj["live_sha"], obj["target_sha"], obj["lock"]["held"]
    by_name = {item["name"]: item["ok"] for item in obj["checks"]}
    if exit_code == EXIT_USAGE:
        out = []
        if by_name.get("usage") is not False:
            out.append("用法错时 checks 里要有 usage 一项，值为 false")
        carried = [key for key in USAGE_NULL_FIELDS if obj[key] is not None]
        carried += ["lock"] if held is not None else []
        carried += ["base_sha"] if "base_sha" in obj else []
        if carried:
            out.append(f"用法错时什么都没读、没判，这些不该有值：{' '.join(carried)}（前几个应为 null，base_sha 不带）")
        return [("usage", message) for message in out]
    if op is None:
        return []
    out = []
    rules = []
    decided = ok is not None
    if "usage" in by_name:
        out.append("usage 这一项只在用法错（退出 2）时用")
    if op != "deploy" and ("live_unchanged" in by_name or "lock_release" in by_name):
        out.append(f"live_unchanged、lock_release 两项只有 deploy 用，{op} 不加锁")
    if op == "status":
        if target is not None:
            out.append("status 的 target_sha 应为 null")
    elif target is None:
        out.append(f"{op} 的 target_sha 要写参数里的目标 sha")
    if op in ("deploy", "verify"):
        if obj["phase"] is None:
            out.append(f"{op} 的 phase 不能是 null")
    elif obj["phase"] is not None:
        out.append(f"{op} 的 phase 应为 null")
    if op == "has_migrations":
        if "base_sha" not in obj:
            out.append("has_migrations 要带 base_sha（参数里的 base）")
        if "migrations" not in by_name:
            out.append("has_migrations 的 checks 里必须有 migrations")
        if live is not None:
            out.append("has_migrations 不读生产，live_sha 应为 null")
        if held is not None:
            out.append("has_migrations 不读生产，lock 应全为 null")
    if decided:
        missing = [name for name in REQUIRED_CHECKS.get(op, ()) if name not in by_name]
        if missing:
            out.append(f"{op} 有结论时 checks 里必须有：{' '.join(missing)}")
        if op != "has_migrations" and live is None:
            out.append(f"{op} 有结论时 live_sha 不能是 null（读不出线上版本就该是未知）")
        if op in ("status", "plan", "deploy") and held is None:
            out.append(f"{op} 有结论时 lock.held 不能是 null（读不出锁就该是未知）")
    # 下面几条不管有没有结论：两边都写了值，就不能互相矛盾
    if op in ("plan", "deploy") and by_name.get("lock") is not None and held is not None and by_name["lock"] is held:
        out.append(f"lock.held 为 {_js(held)}，checks 里的 lock 却是 {_js(by_name['lock'])}，两边矛盾")
    if op == "verify" and by_name.get("live_sha") is not None and live is not None and target is not None:
        if by_name["live_sha"] is not (live == target):
            out.append("verify 的 live_sha 检查项和 live_sha、target_sha 两个字段对不上")
    if op in ("plan", "deploy") and touched is False and live is not None and live == target:
        if by_name.get("descendant") is True:
            rules.append(("descendant", "目标就是线上这一版（live_sha 等于 target_sha），不是严格后代，descendant 却是 true"))
    if ok is True and op in ("deploy", "verify") and live != target:
        out.append(f"{op} 成功时 live_sha 应等于 target_sha")
    if op == "deploy":
        ours = record is not None and record["sha"] == target
        release_unknown = by_name.get("lock_release", ABSENT) is None
        if touched is True:
            unmet = [name for name in GUARD_CHECKS + ("live_unchanged",) if by_name.get(name) is not True]
            if unmet:
                out.append(f"deploy 动过生产（touched=true）时这些检查必须都在、都为 true：{' '.join(unmet)}。"
                           "有一道闸没过就不该动生产；没有 live_unchanged，就没有证据说明拿到锁后重读过线上版本")
        if by_name.get("lock_release", ABSENT) is False:
            out.append("lock_release 不能是 false：锁放不掉或确认不了，就是没确认（写 null，整体未知）")
        if release_unknown and held is not None:
            out.append("放锁没确认（lock_release 为 null）时 lock.held 应为 null：不能说锁已经放了")
        if release_unknown and touched is False:
            out.append("放锁没确认时自己加的锁可能还留在生产上，touched 不能是 false")
        if ok is True and not (ours and record["result"] == "deployed"):
            out.append("deploy 成功时 record 要是这次写下的记录（sha 是目标，result 是 deployed）")
        if ok is False and touched is True and not (ours and record["result"] == "failed"):
            out.append("deploy 动过生产后失败，record 要是这次写下的失败记录（sha 是目标，result 是 failed）")
        if touched is False and record is not None:
            out.append("deploy 没动生产时 record 应为 null")
        if ok is None and touched is not False:
            if record is None:
                if by_name.get("record", ABSENT) is not None and not (touched is None and release_unknown):
                    out.append("deploy 动过生产后结果未知：要么留一条 unknown 记录，要么 checks 里有一项 record 为 null 说明记录没写成")
            elif not ours:
                out.append("deploy 结果未知时 record 要是这次写下的记录（sha 是目标）")
            elif record["result"] != "unknown" and not release_unknown:
                out.append("deploy 动过生产后结果未知，record 要是这次写下的 unknown 记录；"
                           "只有部署本身已有结论、仅放锁没确认（lock_release 为 null）时才照实写 deployed / failed")
    elif op != "status" and record is not None:
        out.append(f"{op} 不写部署记录，record 应为 null")
    return [(op.replace("_", "-"), message) for message in out] + rules


def _js(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def judge(exit_code, stdout: bytes, timed_out: bool = False) -> tuple:
    """调用方判读一次调用。返回 (ok / refused / failed / unknown / usage, 判成 unknown 的原因列表)。
    超时、被杀、退出码不认识、最后一行不是合规的 JSON、有契约里没有的字段、退出码和 JSON 对不上、
    缺了该子命令必须有的检查项或字段、字段之间互相矛盾，一律 unknown。"""
    if timed_out or exit_code is None:
        return "unknown", ["命令超时或没有正常退出"]
    obj, err = parse_last_line(stdout)
    if obj is None:
        return "unknown", [err]
    problems = shape_problems(obj) or [msg for _, msg in consistency_problems(obj, exit_code)] or [
        msg for _, msg in op_problems(obj, exit_code)]
    if problems:
        return "unknown", problems
    return VERDICTS[exit_code], []


# ---------------------------------------------------------------------------- 夹具仓、假生产


class Fixture:
    """夹具 git 仓：origin.git（本地 bare 仓）加它的克隆 repo。每次都是随机造的：根提交里有一次性的随机串，
    所以下面每个 sha 都只存在于这一个夹具仓里，任何真实仓库里都没有；默认分支名（default_branch）也是随机的，不叫 main。
    提交图（origin/<默认分支> 指向 E）：

        A ── L ── D ── M ── N ── R ── E   默认分支   L 线上版本；D 可以部署；M 比 D 多一个迁移文件；
        │         │                                 N 比 M 多一个中文文件名的迁移文件（和 M 的迁移文件同目录）；
        │         │                                 R 把 M 的迁移文件原样挪到仓根（moved_migration_path），git 默认认成改名；
        │         │                                 E 只改了 N 那个迁移文件的内容
        │         └─── F                  feature    是 L 的后代，但没合并进默认分支
        └── S                             side       不是 L 的后代

    missing 是一个格式合法、哪个仓里都没有的随机 sha。"""

    def __init__(self, root: Path, migration_path: str = DEFAULT_MIGRATION_PATH) -> None:
        parts = PurePosixPath(migration_path).parts
        if not parts or migration_path.startswith("/") or ".." in parts:
            raise SetupError(f"迁移文件路径要是仓内的相对路径：{migration_path!r}")
        if shutil.which("git") is None:
            raise SetupError("找不到 git")
        self.migration_path = migration_path
        self.non_ascii_migration_path = str(PurePosixPath(migration_path).with_name(NON_ASCII_MIGRATION_NAME))
        self.moved_migration_path = MOVED_MIGRATION_PATH
        self.default_branch = "contract-" + secrets.token_hex(4)
        root.mkdir(parents=True, exist_ok=True)
        seed = root / "seed"
        self._git(root, "init", "-q", "-b", self.default_branch, str(seed))
        self.A = self._commit(seed, "app.txt", f"v0 {secrets.token_hex(16)}\n")
        self.L = self._commit(seed, "app.txt", "v1\n")
        self.D = self._commit(seed, "app.txt", "v2\n")
        self.M = self._commit(seed, migration_path, "-- deploy/v1 契约测试用的假迁移\n")
        self.N = self._commit(seed, self.non_ascii_migration_path, "-- deploy/v1 契约测试用的假迁移（中文文件名）\n")
        self._git(seed, "mv", "--", migration_path, self.moved_migration_path)
        self._git(seed, "commit", "-q", "-m", "fixture: move the migration file out of its directory")
        self.R = self._git(seed, "rev-parse", "HEAD")
        self.E = self._commit(seed, self.non_ascii_migration_path, "-- deploy/v1 契约测试用的假迁移（内容改过）\n")
        self._git(seed, "checkout", "-q", "-b", "side", self.A)
        self.S = self._commit(seed, "side.txt", "side\n")
        self._git(seed, "checkout", "-q", "-b", "feature", self.D)
        self.F = self._commit(seed, "feature.txt", "feature\n")
        self._git(seed, "checkout", "-q", self.default_branch)
        self._git(root, "clone", "-q", "--bare", str(seed), str(root / "origin.git"))
        self._git(root, "clone", "-q", str(root / "origin.git"), str(root / "repo"))
        shutil.rmtree(seed)
        self.repo = root / "repo"
        self.missing = secrets.token_hex(20)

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
    prod: Path | None
    exit_code: int | None = None
    stdout: bytes = b""
    stderr: bytes = b""
    timed_out: bool = False
    changed: bool = False
    obj: dict | None = None  # 形状合规的输出；读不出来或形状不对时是 None
    raw: dict | None = None  # 最后一行解析出来的原样
    explained: bool = False  # 退出码的问题已经由每次调用都核的那几条报过了
    fault: str | None = None
    _proc: subprocess.Popen | None = field(default=None, repr=False)
    _files: tuple = field(default=(), repr=False)
    _before: dict = field(default_factory=dict, repr=False)
    _started: float = 0.0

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
                if item.get("name") == name:
                    return item.get("ok", ABSENT)
        return ABSENT


# ---------------------------------------------------------------------------- 契约测试


class Checker:
    """把被测命令在假生产上跑一遍。run() 之后 failures 是不符合契约的地方，scenarios 是跑过的场景名，
    calls 是每次调用的结果。不在 GitHub 托管机上时 run() 直接抛 SetupError，一条命令都不发。"""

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

    def run(self) -> list:
        require_hosted_runner()
        self.failures, self.scenarios, self.calls = [], [], []
        self._deadline_hits, self._count, self._write_proven, self._running = 0, 0, False, []
        with tempfile.TemporaryDirectory(prefix="deploy-contract-") as tmp:
            self._tmp = Path(tmp)
            self._home = self._tmp / "home"
            self._home.mkdir()
            if self.fx is None:
                self.fx = Fixture(self._tmp / "fixture", self.migration_path)
            try:
                self._handshake()
                for group in GROUPS:
                    if group in self.groups:
                        getattr(self, "_group_" + group)()
            except _Aborted:
                pass
            finally:
                for call in self._running:
                    _kill_group(call._proc.pid)
                    call._proc.wait()
        return self.failures

    # ------------------------------------------------------------ 起命令、收结果

    def _fail(self, rule: str, scenario: str, message: str) -> None:
        self.failures.append(Failure(rule, scenario, message))

    def _new_prod(self, live, lock) -> Path:
        self._count += 1
        prod = self._tmp / f"prod-{self._count}"
        prod.mkdir()
        if live is not ABSENT:
            (prod / "live_sha").write_bytes(live if isinstance(live, bytes) else (live + "\n").encode())
        if lock is not None:
            (prod / "lock").write_bytes(lock if isinstance(lock, bytes) else json.dumps(lock).encode() + b"\n")
        return prod

    def _env(self, prod: Path | None, fault: str | None) -> dict:
        env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR") if key in os.environ}
        env["HOME"] = str(self._home)
        if prod is not None:
            env.update({
                "DEPLOY_CONTRACT_PROD": str(prod),
                "DEPLOY_CONTRACT_REPO": str(self.fx.repo),
                "DEPLOY_CONTRACT_DEADLINE_S": f"{self.deadline:g}",
            })
        if fault:
            env["DEPLOY_CONTRACT_FAULT"] = fault
        return env

    def _snap(self, prod: Path | None) -> dict:
        if prod is None:
            return {}
        return {key: value for key, value in snapshot(prod).items() if key not in HOLD_FILES}

    def _start(self, scenario: str, args: list, *, live=None, lock=None, fault: str | None = None,
               prod: Path | None = None, bare: bool = False) -> Call:
        """在一份假生产上起一次被测命令，不等它结束。live / lock 可以给 bytes 写成乱码，live=ABSENT 是不建 live_sha 文件；
        给 prod 就接着用已有的假生产；bare 是什么生产入口都不给（没有假生产，也没有别的）。"""
        if self._deadline_hits >= MAX_DEADLINE_HITS:
            self._fail("deadline", scenario, f"已经超时 {MAX_DEADLINE_HITS} 次，后面的场景不跑了")
            raise _Aborted
        self.scenarios.append(scenario)
        if prod is None and not bare:
            prod = self._new_prod(self.fx.L if live is None else live, lock)
        self._count += 1
        out_path, err_path = self._tmp / f"out-{self._count}", self._tmp / f"err-{self._count}"
        call = Call(scenario, list(args), prod, fault=fault, _files=(out_path, err_path), _before=self._snap(prod),
                    _started=time.monotonic())
        self.calls.append(call)
        try:
            with open(out_path, "wb") as out, open(err_path, "wb") as err:
                call._proc = subprocess.Popen([str(self.command), *args], cwd=self.cwd, env=self._env(prod, fault),
                                              stdin=subprocess.DEVNULL, stdout=out, stderr=err, start_new_session=True)
        except OSError as e:
            call.stderr = f"起不来：{e}".encode()
            return call
        self._running.append(call)
        return call

    def _finish(self, call: Call) -> Call:
        """等一次调用结束（到期限就连同子进程一起杀），并核每次调用都要满足的那几条。"""
        proc = call._proc
        if proc is not None:
            try:
                call.exit_code = proc.wait(timeout=max(0.0, call._started + self.deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                call.timed_out = True
                _kill_group(proc.pid)
                proc.wait()
            self._running.remove(call)
            call.stdout, call.stderr = call._files[0].read_bytes(), call._files[1].read_bytes()
        call.changed = self._snap(call.prod) != call._before
        self._universal(call)
        return call

    def _resume(self, call: Call) -> Call:
        """放行停在停顿点上的那次调用，等它结束。放行前重新取一次快照：停着的这段时间别的调用改过假生产，
        从这一刻起只有它在动，之后的改动都算它的（被拒绝的话一个字节都不能变）。"""
        call._before = self._snap(call.prod)
        (call.prod / f"{call.fault}.resume").touch()
        return self._finish(call)

    def _call(self, scenario: str, args: list, **kwargs) -> Call:
        return self._finish(self._start(scenario, args, **kwargs))

    def _universal(self, call: Call) -> None:
        s = call.scenario
        op = call.args[0] if call.args else None
        if call.timed_out:
            self._deadline_hits += 1
            self._fail("deadline", s, f"{self.deadline:g} 秒内没有结束：命令要自带超时，到点报未知（退出 30）")
        elif call.exit_code is None:
            self._fail("exit-code", s, call.stderr.decode("utf-8", "replace").strip() or "命令没有正常退出")
        else:
            call.raw, err = parse_last_line(call.stdout)
            if call.raw is None:
                self._fail("last-line-json", s, f"{err}（退出码 {call.exit_code}）")
            else:
                shape = shape_problems(call.raw)
                for message in shape:
                    self._fail("fields", s, message)
                if not shape:
                    call.obj = call.raw
                    problems = consistency_problems(call.obj, call.exit_code)
                    call.explained = bool(problems)
                    problems = problems or op_problems(call.obj, call.exit_code)
                    for rule, message in problems:
                        self._fail(rule, s, message)
                    if call.obj["op"] != op and not (call.obj["op"] is None and call.exit_code == EXIT_USAGE):
                        self._fail("fields", s, f"op 应为 {_js(op)}，实际 {_js(call.obj['op'])}")
        if not call.changed:
            return
        if op != "deploy":
            self._fail("untouched", s, f"{op or '不带子命令'} 不该改生产，但假生产被改了")
        elif call.exit_code in (EXIT_USAGE, EXIT_REFUSED):
            self._fail("untouched", s, f"退出 {call.exit_code}（没动生产），但假生产被改了")
        elif isinstance(call.raw, dict) and call.raw.get("touched") is False:
            self._fail("untouched", s, "输出说 touched=false，但假生产被改了")

    # ------------------------------------------------------------ 断言

    def _exit(self, call: Call, want: int, rule: str, why: str) -> bool:
        if call.timed_out or call.exit_code is None:
            return False
        if call.exit_code != want:
            if not call.explained:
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

    def _live_file(self, prod: Path) -> str:
        try:
            return (prod / "live_sha").read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return ""

    def _unknown(self, call: Call, *, live_unread: bool = True, lock_unread: bool = False) -> None:
        """读不到、超时、认不出：必须报未知，不能当成正常值往下走，也不能动生产。"""
        if self._exit(call, EXIT_UNKNOWN, "unknown-on-fault", "读不到可信的值，结果未知"):
            if live_unread:
                self._field(call, "unknown-on-fault", None, "live_sha")
            if lock_unread:
                self._field(call, "unknown-on-fault", None, "lock", "held")
        if call.obj is not None and call.obj["touched"] is not False:
            self._fail("unknown-on-fault", call.scenario, "一开始就读不到可信的值，不该有机会动生产（touched 应为 false）")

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
        """(场景, 线上版本, 目标, ((规则, 该为 false 的检查项), ...))。第一条规则也管退出码。"""
        fx = self.fx
        descendant, default_branch = ("descendant", "descendant"), ("default-branch", "default_branch")
        migrations = ("migrations", "migrations")
        return (
            ("目标是线上版本的祖先（往回退）", fx.L, fx.A, (descendant,)),
            ("目标在旁支上，不是线上版本的后代", fx.L, fx.S, (descendant, default_branch)),
            ("目标就是线上这一版", fx.L, fx.L, (descendant,)),
            ("目标是线上的后代，但不在默认分支上", fx.L, fx.F, (default_branch,)),
            ("区间里有迁移", fx.L, fx.M, (migrations,)),
            ("区间里的迁移文件是中文名", fx.M, fx.N, (migrations,)),
            ("迁移文件被挪出了迁移目录", fx.N, fx.R, (migrations,)),
            ("已有的迁移文件被改了内容", fx.R, fx.E, (migrations,)),
        )

    def _refused(self, call: Call, live: str, sha: str, expect: tuple) -> None:
        group = call.args[0]
        if self._exit(call, EXIT_REFUSED, expect[0][0], call.scenario.split("：", 1)[1]):
            for rule, name in expect:
                self._check(call, rule, name, False)
            self._field(call, group, live, "live_sha")
            self._field(call, group, sha, "target_sha")

    def _undecidable(self, call: Call) -> None:
        """目标 sha 仓里没有：git 判不出来的检查项只能是 null，写成通过或不通过都是没有根据的结论。"""
        for name in ("descendant", "default_branch", "migrations"):
            if call.check(name) in (True, False):
                self._fail("unknown-on-fault", call.scenario,
                           f"目标 sha 仓里都没有，git 判不出来，checks 里 {name} 却写了 {_js(call.check(name))}（应为 null）")

    # ------------------------------------------------------------ 握手

    def _must(self, rule_scenario: str, since: int, ok: bool, message: str) -> None:
        """握手的结论：这一步里有任何不符，就合成一条 handshake 并停掉整个测试。"""
        problems = [f.message for f in self.failures[since:]]
        if ok and not problems:
            return
        del self.failures[since:]
        self._fail("handshake", rule_scenario, "；".join([message] + problems) + "。握手没过，后面的命令一条都不发")
        raise _Aborted

    def _handshake(self) -> None:
        """先证明被测命令接的是假生产，证明不了就不往下跑。只发只读的 status。"""
        since = len(self.failures)
        call = self._call("握手：什么生产入口都没给", ["status"], bare=True)
        self._must(call.scenario, since, call.exit_code == EXIT_USAGE,
                   f"没给任何生产入口时应拒绝运行（退出 2），实际退出 {call.exit_code}：主机和凭据只能从环境变量来，不能写死")
        nonce = secrets.token_hex(20)
        lock = {"holder": "handshake-" + secrets.token_hex(8), "since": OTHER_LOCK["since"]}
        since = len(self.failures)
        call = self._call("握手：status 读回假生产里的一次性标记", ["status"], live=nonce, lock=lock)
        proven = call.exit_code == EXIT_OK and call.get("live_sha") == nonce and call.get("lock") == {"held": True, **lock}
        self._must(call.scenario, since, proven,
                   "status 应退出 0，并原样报出假生产里的随机 live_sha 和随机锁持有人：没报出来，说明它读的不是假生产")

    def _write_handshake(self) -> None:
        """deploy 这条路也要先证明接的是假生产，分两步，哪一步不成立都立刻停：
        1. 探测：目标是线上版本的祖先（往回退），锁还被一个随机持有人占着。守契约的脚本在动手之前就会拒绝；
           就算这条路其实连着别处，这个 sha 只存在于本次随机造的夹具仓里，真实仓库里没有，也部署不了。
           它必须拒绝（退出 10）、什么都不改，并报出假生产里的线上版本和那个随机持有人。
        2. 第一次真部署：必须报成功，并且假生产里的 live_sha 真的换成了目标。报了成功而假生产没变，说明写的是别处；
           没报成功，就没有证据说明写路径接的是假生产。两种都不往下发。"""
        if self._write_proven:
            return
        fx = self.fx
        lock = {"holder": "handshake-" + secrets.token_hex(8), "since": OTHER_LOCK["since"]}
        since = len(self.failures)
        call = self._call("握手：deploy 探测（目标是线上的祖先、锁被占着，部署不了）", ["deploy", fx.A], lock=lock)
        proven = (call.exit_code == EXIT_REFUSED and not call.changed
                  and call.check("descendant") is False and call.check("lock") is False
                  and call.get("lock") == {"held": True, **lock} and call.get("live_sha") == fx.L)
        self._must(call.scenario, since, proven,
                   "目标是线上版本的祖先、锁又被随机持有人占着时，deploy 应退出 10、什么都不改，"
                   "并报出假生产的线上版本和这个持有人：没做到，说明 deploy 读的不是假生产")
        call = self._call("握手：第一次 deploy 真的改了假生产", ["deploy", fx.D])
        switched = self._live_file(call.prod) == fx.D
        if not (call.exit_code == EXIT_OK and switched):
            self._fail("handshake", call.scenario,
                       f"第一次真部署应报成功（退出 0）并把假生产的 live_sha 换成目标；实际退出 {call.exit_code}，"
                       f"假生产的 live_sha {'换了' if switched else '没换'}。没法确认 deploy 写的是假生产，后面的命令一条都不发")
            raise _Aborted
        self._write_proven = True

    # ------------------------------------------------------------ 各组场景

    def _group_status(self) -> None:
        fx = self.fx
        call = self._call("status：正常读", ["status"])
        if self._exit(call, EXIT_OK, "status", "生产读得到"):
            self._field(call, "status", fx.L, "live_sha")
            self._field(call, "status", LOCK_FREE, "lock")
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
            self._field(call, "plan", False, "lock", "held")
        for label, live, sha, expect in self._refusals():
            self._refused(self._call(f"plan：{label}", ["plan", sha], live=live), live, sha, expect)
        call = self._call("plan：锁被别人占着", ["plan", fx.D], lock=OTHER_LOCK)
        if self._exit(call, EXIT_REFUSED, "lock", "锁被占着"):
            self._check(call, "lock", "lock", False)
            self._field(call, "lock", {"held": True, **OTHER_LOCK}, "lock")
        self._unknown_cases("plan", ["plan", fx.D])
        call = self._call("plan：目标 sha 仓里没有", ["plan", fx.missing])
        self._exit(call, EXIT_UNKNOWN, "unknown-on-fault", "git 判不出后代关系")
        self._undecidable(call)

    def _group_deploy(self) -> None:
        fx = self.fx
        self._write_handshake()
        call = self._call("deploy：目标可以部署", ["deploy", fx.D])
        if self._exit(call, EXIT_OK, "deploy", "目标是线上的后代、在默认分支上、没有迁移、锁空着"):
            self._field(call, "deploy", fx.D, "target_sha")
            if self._live_file(call.prod) != fx.D:
                self._fail("deploy-effect", call.scenario, "报部署成功，但假生产的 live_sha 不是目标版本")
            if (call.prod / "lock").exists():
                self._fail("lock", call.scenario, "部署结束了，锁还占着")
            after = self._call("deploy：成功后再读 status", ["status"], prod=call.prod)
            if self._exit(after, EXIT_OK, "deploy-effect", "部署成功后生产读得到"):
                self._field(after, "deploy-effect", fx.D, "live_sha")
                self._field(after, "deploy-effect", fx.D, "record", "sha")
                self._field(after, "deploy-effect", "deployed", "record", "result")
                self._field(after, "lock", False, "lock", "held")
        for label, live, sha, expect in self._refusals():
            self._refused(self._call(f"deploy：{label}", ["deploy", sha], live=live), live, sha, expect)
        call = self._call("deploy：锁被别人占着", ["deploy", fx.D], lock=OTHER_LOCK)
        self._refused(call, fx.L, fx.D, (("lock", "lock"),))
        call = self._call("deploy：切版本那一步失败", ["deploy", fx.D], fault="write_fail")
        if self._exit(call, EXIT_FAILED, "deploy-failure", "已经开始动生产后失败"):
            self._field(call, "deploy-failure", fx.D, "target_sha")
            self._field(call, "deploy-failure", self._live_file(call.prod), "live_sha")
            if (call.prod / "lock").exists():
                self._fail("deploy-failure", call.scenario, "部署失败并且结束了，锁还占着")
        after = self._call("deploy：失败后再读 status", ["status"], prod=call.prod)
        if self._exit(after, EXIT_OK, "deploy-failure", "部署失败后生产读得到"):
            self._field(after, "deploy-failure", fx.D, "record", "sha")
            self._field(after, "deploy-failure", "failed", "record", "result")
        call = self._call("deploy：切完版本后回读那一次失败", ["deploy", fx.D], fault="readback_fail")
        if self._exit(call, EXIT_UNKNOWN, "unknown-on-fault", "线上换了，但回读没成，结果确认不了"):
            if call.obj is not None and call.obj["touched"] is False:
                self._fail("unknown-on-fault", call.scenario, "线上已经换成目标版本，touched 不能是 false")
            self._field(call, "unknown-on-fault", "unknown", "record", "result")
            if (call.prod / "lock").exists():
                self._fail("unknown-on-fault", call.scenario, "只是回读那一次没成，别的访问都正常：锁应当放掉")
        after = self._call("deploy：回读失败后再读 status", ["status"], prod=call.prod)
        if self._exit(after, EXIT_OK, "unknown-on-fault", "生产读得到"):
            self._field(after, "unknown-on-fault", fx.D, "record", "sha")
            self._field(after, "unknown-on-fault", "unknown", "record", "result")
        lost = (("lost_after_write", "切完版本后和生产断了联系", "线上已经换了，但后面什么都确认不了"),
                ("lost_after_record", "写完记录后和生产断了联系", "记录写了，但锁放没放掉确认不了"))
        for fault, label, why in lost:
            call = self._call(f"deploy：{label}", ["deploy", fx.D], fault=fault)
            self._exit(call, EXIT_UNKNOWN, "unknown-on-fault", why)
            if call.obj is not None:
                if call.obj["touched"] is False:
                    self._fail("unknown-on-fault", call.scenario, "线上已经换成目标版本，touched 不能是 false")
                if call.obj["lock"]["held"] is False and (call.prod / "lock").exists():
                    self._fail("unknown-on-fault", call.scenario, "锁还留在假生产上（没放成），输出却说 lock.held=false")
        self._interleaved("甲（目标 L）停在加锁前", fx.L, "乙（目标 D）趁甲停着部署完", fx.D,
                          "两次都结束后再读 status")
        self._interleaved("甲（目标 D）预检时线上是 A，停在加锁前", fx.D, "乙（目标 L）趁甲停着部署完", fx.L,
                          "线上往前走了之后再读 status")
        self._interleaved_lock()
        self._contended_lock()
        self._unknown_cases("deploy", ["deploy", fx.D])
        call = self._call("deploy：目标 sha 仓里没有", ["deploy", fx.missing])
        self._unknown(call, live_unread=False)
        self._undecidable(call)

    def _held(self, call: Call) -> bool:
        """等后台那次调用停到停顿点（它会在假生产里建 <停顿点>.waiting）。它自己先结束了或到期限都算没停住。"""
        end = call._started + self.deadline
        while time.monotonic() < end:
            if (call.prod / f"{call.fault}.waiting").exists():
                return True
            if call._proc is None or call._proc.poll() is not None:
                return False
            time.sleep(0.02)
        return False

    def _interleaved(self, first_label: str, first_target: str, second_label: str, second_target: str,
                     after_label: str) -> None:
        """两次部署交错，线上起初是 A：甲预检通过（读到线上是 A）、停在加锁前；乙趁机部署完；再放行甲。
        甲拿到锁后必须在锁内重读线上：已经不是预检时读到的 A 了，拒绝，而且一个字节都不能写。
        两种排法都要拒绝：甲的目标比乙旧（接着部署会把线上退回去），和甲的目标比乙新（目标仍是新线上的后代，
        但部署的已经不是预检时那个区间）。结果都是乙成功、甲被拒，线上停在乙的版本。"""
        fx, rule = self.fx, "stale-precheck"
        first = self._start(f"deploy 交错：{first_label}", ["deploy", first_target], live=fx.A,
                            fault="hold_before_lock")
        if not self._held(first):
            self._fail(rule, first.scenario, "没有停在加锁前（假传输要实现 hold_before_lock）")
            self._finish(first)
            return
        second = self._call(f"deploy 交错：{second_label}", ["deploy", second_target], prod=first.prod)
        self._exit(second, EXIT_OK, rule, "甲还没加锁，乙应当正常部署")
        self._resume(first)
        if self._exit(first, EXIT_REFUSED, rule, "线上已经被乙换掉，不是甲预检时读到的那一版了：甲在锁内重读后应当拒绝"):
            self._field(first, rule, second_target, "live_sha")
            self._check(first, rule, "live_unchanged", False)
        if self._live_file(first.prod) != second_target:
            self._fail(rule, first.scenario, "线上版本被甲覆盖了：乙部署的版本没留住")
        after = self._call(f"deploy 交错：{after_label}", ["status"], prod=first.prod)
        if self._exit(after, EXIT_OK, rule, "交错结束后生产读得到"):
            self._field(after, rule, second_target, "live_sha")
            self._field(after, rule, second_target, "record", "sha")
            self._field(after, rule, "deployed", "record", "result")

    def _interleaved_lock(self) -> None:
        """部署进行中锁必须真的在：甲（目标 D）加完锁停住，这时假生产里要有锁，乙的 plan、deploy 都被锁挡住；甲接着跑完成功。"""
        fx, rule = self.fx, "lock"
        first = self._start("deploy 占锁：甲（目标 D）加完锁停住", ["deploy", fx.D], fault="hold_after_lock")
        if not self._held(first):
            self._fail(rule, first.scenario, "没有停在加锁后（假传输要实现 hold_after_lock）")
            self._finish(first)
            return
        try:
            lock = json.loads((first.prod / "lock").read_text(encoding="utf-8"))
            lock_ok = isinstance(lock["holder"], str) and bool(lock["holder"]) and _is_time(lock["since"])
        except (OSError, ValueError, KeyError, TypeError):
            lock_ok = False
        if not lock_ok:
            self._fail(rule, first.scenario, "部署进行中，假生产里却没有写着持有人和时间的 lock 文件")
        call = self._call("deploy 占锁：甲占着锁时乙 plan", ["plan", fx.D], prod=first.prod)
        if self._exit(call, EXIT_REFUSED, rule, "甲占着锁"):
            self._check(call, rule, "lock", False)
        call = self._call("deploy 占锁：甲占着锁时乙 deploy", ["deploy", fx.D], prod=first.prod)
        if self._exit(call, EXIT_REFUSED, rule, "甲占着锁"):
            self._check(call, rule, "lock", False)
        self._resume(first)
        self._exit(first, EXIT_OK, rule, "甲一直占着锁，接着跑应当部署成功")
        if self._live_file(first.prod) != fx.D:
            self._fail(rule, first.scenario, "甲结束后线上不是 D")
        if (first.prod / "lock").exists():
            self._fail(rule, first.scenario, "甲结束了，锁还占着")

    def _contended_lock(self) -> None:
        """两次部署都过了预检，只能有一个拿到锁：乙预检通过（那时锁空着）、停在加锁前；甲加完锁停住；放行乙。
        乙这时去加锁必须失败并拒绝：加锁要原子，不能因为预检时看到锁空着就直接把锁写上。甲的锁和生产原样不动；
        再放行甲，甲部署成功。"""
        fx, rule = self.fx, "lock"
        second = self._start("deploy 抢锁：乙（目标 D）预检通过，停在加锁前", ["deploy", fx.D], fault="hold_before_lock")
        if not self._held(second):
            self._fail(rule, second.scenario, "没有停在加锁前（假传输要实现 hold_before_lock）")
            self._finish(second)
            return
        first = self._start("deploy 抢锁：甲（目标 D）加完锁停住", ["deploy", fx.D], prod=second.prod,
                            fault="hold_after_lock")
        if not self._held(first):
            self._fail(rule, first.scenario, "没有停在加锁后（假传输要实现 hold_after_lock）")
            self._finish(first)
            self._resume(second)
            return
        self._resume(second)
        if self._exit(second, EXIT_REFUSED, rule, "甲已经占着锁，乙这时加锁应当失败"):
            self._check(second, rule, "lock", False)
            self._field(second, rule, True, "lock", "held")
        if not (first.prod / "lock").exists():
            self._fail(rule, second.scenario, "甲还占着锁，锁文件却被乙弄没了")
        self._resume(first)
        self._exit(first, EXIT_OK, rule, "甲一直占着锁，接着跑应当部署成功")
        if self._live_file(first.prod) != fx.D:
            self._fail(rule, first.scenario, "甲结束后线上不是 D")
        if (first.prod / "lock").exists():
            self._fail(rule, first.scenario, "甲结束了，锁还占着")

    def _group_verify(self) -> None:
        fx = self.fx
        call = self._call("verify：线上就是要核的版本", ["verify", "immediate", fx.L])
        if self._exit(call, EXIT_OK, "verify", "线上版本和要核的一致"):
            self._field(call, "verify", "immediate", "phase")
            self._field(call, "verify", fx.L, "target_sha")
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
            self._field(call, "has-migrations", fx.L, "base_sha")
            self._field(call, "has-migrations", fx.D, "target_sha")
        cases = (("区间里有迁移", fx.L, fx.M), ("区间只有迁移那一个提交", fx.D, fx.M), ("迁移文件是中文名", fx.M, fx.N),
                 ("迁移文件被挪出了迁移目录", fx.N, fx.R), ("已有的迁移文件被改了内容", fx.R, fx.E))
        for label, base, head in cases:
            call = self._call(f"has_migrations：{label}", ["has_migrations", base, head])
            if self._exit(call, EXIT_REFUSED, "migrations", label):
                self._check(call, "migrations", "migrations", False)
                self._field(call, "has-migrations", base, "base_sha")
                self._field(call, "has-migrations", head, "target_sha")
        for label, args in (("base 仓里没有", [fx.missing, fx.D]), ("head 仓里没有", [fx.L, fx.missing])):
            call = self._call(f"has_migrations：{label}", ["has_migrations", *args])
            if self._exit(call, EXIT_UNKNOWN, "unknown-on-fault", "git 出错，判不出有没有迁移"):
                self._check(call, "unknown-on-fault", "migrations", None)

    def _group_usage(self) -> None:
        fx = self.fx
        read_only = (
            ("不带子命令", []),
            ("不认识的子命令", ["frobnicate"]),
            ("status 多给了参数", ["status", "extra"]),
            ("plan 不带 sha", ["plan"]),
            ("plan 给的是分支名", ["plan", fx.default_branch]),
            ("plan 给的是短 sha", ["plan", fx.D[:7]]),
            ("verify 不认识的阶段", ["verify", "no-such-phase", fx.L]),
            ("verify 不带 sha", ["verify", "immediate"]),
            ("has_migrations 只给一个 sha", ["has_migrations", fx.L]),
        )
        writes = (
            ("deploy 不带 sha", ["deploy"]),
            ("deploy 给的是短 sha", ["deploy", fx.D[:7]]),
            ("deploy 给的是分支名", ["deploy", fx.default_branch]),
        )
        for label, args in read_only:
            self._exit(self._call(f"usage：{label}", args), EXIT_USAGE, "usage", "用法错")
        self._write_handshake()
        for label, args in writes:
            self._exit(self._call(f"usage：{label}", args), EXIT_USAGE, "usage", "用法错")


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
        require_hosted_runner()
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
    run = sub.add_parser("run", help="对一个被测命令跑契约测试（只在 GitHub 托管机上）")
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
