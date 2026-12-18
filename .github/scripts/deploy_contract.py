#!/usr/bin/env python3
"""deploy/v1 部署契约的契约测试（deploy-contract.yml 的判断逻辑）。契约全文见 docs/deploy-v1.md。只用标准库。

  run    给一个被测命令的路径，在假生产目录和夹具 git 仓上把它的子命令跑一遍，逐条核契约。给了 --sandbox-image 时五个子命令
         都测，每次调用都在隔离容器里跑；不给时只测只读的四组（status、plan、usage、expect_live），只在托管机上跑。
         退出码：0 全部符合；1 有不符合的；2 用法或准备出错（不在托管机上、命令不存在、测试组写错、隔离探测不过等）。
  judge  调用方判读：给一次调用的退出码和 stdout，判成 ok / refused / failed / unknown / usage。认不出的一律 unknown。
         五个子命令的输出都判，纯解析，不执行任何东西。

被测命令不管怎么写都不能碰到生产，所以从环境上隔离（LES-157）：
  1. 每次调用都在一次性的 docker 容器里：--network none、去掉全部 capability、根文件系统只读、HOME 是空的 tmpfs、镜像里没有
     ssh 客户端；只挂这次的工作目录和被测仓（只读），环境变量只给 PATH、语言、HOME、TMPDIR 和下面四个。假生产在容器外核对。
  2. 跑被测命令前先在同样配置的容器里探测（只有 lo、连不上外网而且原因是没有网络、看不到宿主机的凭据、没有多余的环境变量
     和 capability），不过就停，一条被测命令都不发。
  3. 先握手：什么生产入口都不给时 status 必须拒绝运行（主机和凭据没有写死）；再让 status 读回假生产里一次性的随机 sha
     和随机的锁持有人（它读的确实是假生产）。握手不过就停；之后只要记下一条不符合，后面的 deploy 一条都不发。
不给 --sandbox-image 时：只在 GitHub 托管机上跑（不是托管机就拒跑），HOME 换成空的临时目录，被测命令只会收到只读子命令。
夹具仓每次运行随机造：所有 sha、默认分支名都只存在于这一次的夹具仓里，任何真实仓库里都没有。

被测命令通过环境变量拿到假生产和夹具仓（接口见 docs/deploy-v1.md「契约测试」一节）：
  DEPLOY_CONTRACT_PROD        假生产目录。live_sha 文件是线上版本，lock 文件存在就是锁被占着，record 文件是最近一条部署记录。
  DEPLOY_CONTRACT_REPO        夹具 git 仓（origin 是本地 bare 仓；默认分支名每次随机，看 origin/HEAD，不叫 main）。
  DEPLOY_CONTRACT_FAULT       出错注入：read_fail、timeout、prepare_fail、write_fail、readback_fail、switch_dropped、before_record_write、lost_after_*、hold_*（见文档）。
                              写路径的注入打下去那一刻，假传输在假生产里建 <断点>.waiting、等 <断点>.resume（断点见文档）。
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
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

CONTRACT = "deploy/v1"
OPS = ("status", "plan", "deploy", "verify", "has_migrations")
RUN_OPS = ("status", "plan")  # 契约测试只发这两个只读子命令；judge 五个都判
GROUPS = RUN_OPS + ("usage", "expect_live")
EXPECT_LIVE_FLAG = "--expect-live"  # plan、deploy 可带：批准时的线上 sha（LES-202）
EXPECT_LIVE_OPS = ("plan", "deploy")
WRITE_OPS = ("deploy", "verify", "has_migrations")
SANDBOX_GROUPS = GROUPS + WRITE_OPS  # 写路径的三组只在隔离容器里跑
HOLD_POINTS = ("hold_before_lock", "hold_after_lock")
# 写路径的注入真正打下去的那一刻，假传输停在这些断点上（建 <断点>.waiting，等 <断点>.resume），契约测试核对那一刻的假生产
BREAK_POINTS = ("prepare_fail", "write_fail", "switch_dropped", "readback_dropped", "before_record_write", "lost_after_write",
                "lost_after_record")
HOLD_FILES = frozenset(f"{point}.{state}" for point in HOLD_POINTS + BREAK_POINTS for state in ("waiting", "resume"))
SANDBOX_HOME = "/home/contract"
SANDBOX_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
SANDBOX_DOCKERFILE = Path(__file__).with_name("deploy_contract_sandbox.Dockerfile")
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
RECORD_AT = "2026-01-01T02:03:04Z"
LOCK_FREE = {"held": False, "holder": None, "since": None}
LOCK_NOT_READ = {"held": None, "holder": None, "since": None}
# 契约测试把 record 的位置占成空目录时给它设的时间（2001-01-01 加一个零头）：自然写进去、换一个目录都不会落回这个值
RECORD_DIR_TIME_NS = 978_307_200_123_456_789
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


class _DeploysStopped(Exception):
    """前面已经有不符合契约的地方，这一组里后面的调用不再发；别的组（verify、has_migrations 不写生产）照常跑。"""


def require_hosted_runner(environ=None) -> None:
    """契约测试执行的是被测仓的部署脚本，它接没接上假生产要跑了才知道：只在用完即弃、没有生产凭据的 GitHub 托管机上跑，
    确认不了就拒绝。"""
    environ = os.environ if environ is None else environ
    if environ.get("GITHUB_ACTIONS") == "true" and environ.get("RUNNER_ENVIRONMENT") == "github-hosted":
        return
    raise SetupError(
        "契约测试要执行被测的部署脚本，只在 GitHub 托管机上跑（GITHUB_ACTIONS=true 且 RUNNER_ENVIRONMENT=github-hosted）。"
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
            out.append(f"checks[{i}].name 应以小写字母开头，后面只用小写字母、数字、下划线（如 http_5xx_rate），"
                       f"实际 {item['name']!r}")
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


def expect_live_of(args: list) -> str | None:
    """调用参数里 --expect-live 后面的值（批准时的线上 sha）；没带、或者后面没有值时是 None。"""
    if EXPECT_LIVE_FLAG in args:
        i = args.index(EXPECT_LIVE_FLAG)
        if i + 1 < len(args):
            return args[i + 1]
    return None


def op_problems(obj: dict, exit_code: int, expect_live: str | None = None) -> list:
    """各子命令自己必须有的检查项和字段，以及字段之间不能互相矛盾（obj 已过 shape_problems 和 consistency_problems）。
    返回 [(规则, 说明)]。公共字段都对、退出码也对得上，但没带这些，就没有证据说明检查真的做过，同样不合规。
    expect_live 是这次调用带的 --expect-live 的值（没带就是 None），用来核 live_expected 这一项。"""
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
    if expect_live is not None and op not in EXPECT_LIVE_OPS:
        return [("expect-live", f"带了 {EXPECT_LIVE_FLAG} 的调用只会是 plan、deploy，拿到的却是 {op} 的结果："
                                f"这次输出没核过批准时的线上版本")]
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
    if op == "plan":
        # plan 只读一次：线上版本没读到，后代和迁移就没法判；锁没读到，锁这一项也没法判。写了 true 或 false 都是没有根据的结论
        guessed = [name for name in ("descendant", "migrations") if live is None and by_name.get(name) is not None]
        guessed += ["lock"] if held is None and by_name.get("lock") is not None else []
        if guessed:
            rules.append(("unknown-on-fault", f"plan 没读到线上版本或锁，checks 里 {' '.join(guessed)} 却有结论"
                          "（应为 null）：没读到的东西不能判通过，也不能判不通过"))
    if ok is True and op in ("deploy", "verify") and live != target:
        out.append(f"{op} 成功时 live_sha 应等于 target_sha")
    if op == "deploy":
        ours = record is not None and record["sha"] == target
        release_unknown = by_name.get("lock_release", ABSENT) is None
        # 部署本身有结论、只是放锁没确认：除了 lock_release，别的检查项都有结论
        release_only = release_unknown and [name for name, value in by_name.items() if value is None] == ["lock_release"]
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
        if ok is None and touched is not False and not release_unknown:
            rules.append(("lock", "deploy 结果不明而且动过（或说不清动没动）生产时，锁要原样留在生产上交给人处理："
                                  "checks 里要有一项 lock_release 为 null，lock 三项都是 null，不能报锁已经放了"))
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
            elif record["result"] != "unknown" and not release_only:
                out.append("deploy 动过生产后结果未知，record 要是这次写下的 unknown 记录；"
                           "只有部署本身已有结论、仅放锁没确认（lock_release 为 null）时才照实写 deployed / failed")
    elif op != "status" and record is not None:
        out.append(f"{op} 不写部署记录，record 应为 null")
    rules += [("expect-live", message) for message in _expect_live_problems(obj, by_name, expect_live)]
    return [(op.replace("_", "-"), message) for message in out] + rules


def _expect_live_problems(obj: dict, by_name: dict, expect_live: str | None) -> list:
    """live_expected 这一项（LES-202）：带了 --expect-live 才有，而且要和读到的线上版本对得上；对不上就得在任何写操作
    （包括加锁）之前拒绝。"""
    op, touched, live = obj["op"], obj["touched"], obj["live_sha"]
    got = by_name.get("live_expected", ABSENT)
    if op not in EXPECT_LIVE_OPS:  # 带了参数却不是 plan、deploy 的，op_problems 里已经判了
        return [f"live_expected 只有 plan、deploy 用，{op} 不该有"] if got is not ABSENT else []
    if expect_live is None:
        return [f"调用时没带 {EXPECT_LIVE_FLAG}，checks 里却有 live_expected"] if got is not ABSENT else []
    if got is ABSENT:
        return [f"带了 {EXPECT_LIVE_FLAG} 时 checks 里必须有 live_expected（线上版本没读到就写 null）"]
    out = []
    # plan 只读一次线上版本；deploy 没动生产、锁内重读也没发现变化时，live_sha 就是预检时拿来比的那一版
    compared = op == "plan" or (touched is False and by_name.get("live_unchanged", ABSENT) is not False)
    if compared and live is None and got is not None:
        out.append(f"没读到线上版本，live_expected 却写了 {_js(got)}（应为 null）")
    if compared and live is not None and got is not None and got is not (live == expect_live):
        out.append(f"读到的线上版本是 {live}，批准时是 {expect_live}，live_expected 却是 {_js(got)}")
    # 有 live_unchanged（锁内重读）或 lock_release（放锁）就是加过锁；别人占着锁（lock.held 为 true）不算
    locked = "live_unchanged" in by_name or "lock_release" in by_name
    if op == "deploy" and got is False and (touched is not False or locked):
        out.append("线上不是批准时那一版（live_expected 为 false）就该在任何写操作之前拒绝：不能加锁，也不能动生产")
    if op == "deploy" and touched is True and got is None:
        out.append("deploy 动过生产时 live_expected 必须是 true：没比成就不该动生产")
    return out


def _js(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def judge(exit_code, stdout: bytes, timed_out: bool = False, expect_live: str | None = None) -> tuple:
    """调用方判读一次调用。返回 (ok / refused / failed / unknown / usage, 判成 unknown 的原因列表)。
    超时、被杀、退出码不认识、最后一行不是合规的 JSON、有契约里没有的字段、退出码和 JSON 对不上、
    缺了该子命令必须有的检查项或字段、字段之间互相矛盾，一律 unknown。
    expect_live 是调用时给 --expect-live 的值：带了就要有对得上的 live_expected，没带就不许有。"""
    if timed_out or exit_code is None:
        return "unknown", ["命令超时或没有正常退出"]
    obj, err = parse_last_line(stdout)
    if obj is None:
        return "unknown", [err]
    # 用法错（退出 2）时被测命令本来就该拒掉写错的值，照常判；别的结局里批准时的线上版本必须是完整的 sha
    if expect_live is not None and exit_code != EXIT_USAGE and not SHA_RE.fullmatch(expect_live):
        return "unknown", [f"判读给的 {EXPECT_LIVE_FLAG} 要是 40 位小写 sha，给的是 {expect_live!r}"]
    problems = shape_problems(obj) or [msg for _, msg in consistency_problems(obj, exit_code)] or [
        msg for _, msg in op_problems(obj, exit_code, expect_live)]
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
    after: dict = field(default_factory=dict)  # 调用结束时假生产的快照（含停顿文件）；Checker 跑完临时目录就删了，事后只能看它
    obj: dict | None = None  # 形状合规的输出；读不出来或形状不对时是 None
    raw: dict | None = None  # 最后一行解析出来的原样
    explained: bool = False  # 退出码的问题已经由每次调用都核的那几条报过了
    fault: str | None = None
    frozen: dict | None = None  # 断联注入放行那一刻假生产的快照：断联之后不该再变
    break_lock: dict | None = None  # 停在断点上时假生产里的部署锁：结果不明时核对结束要仍是这一把
    record_dir: tuple | None = None  # 契约测试占成目录的 record 的身份（设备、inode、mtime、ctime），结束时要原样
    _proc: subprocess.Popen | None = None
    _files: tuple = ()
    _before: dict | None = None
    _started: float = 0.0
    _name: str = ""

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


# ---------------------------------------------------------------------------- 隔离容器


class Sandbox:
    """被测命令跑在一次性的 docker 容器里，从环境上碰不到生产：
      - 断网：--network none，容器里只有 lo；
      - 没有凭据：HOME 是空的 tmpfs，宿主机的 HOME、~/.ssh、docker socket 都不挂进去；环境变量只给显式列出的几个；
        镜像里没有 ssh 客户端；
      - 没有特权：去掉全部 capability、no-new-privileges、根文件系统只读；
      - 只挂两样：这一次的工作目录（假生产、夹具仓，可写）和被测仓（只读），容器里外路径相同。
    假生产在容器外核对：契约测试直接读工作目录里的文件。
    每次运行先在同样配置的容器里跑一遍探测（probe），证明上面几条都成立，证明不了就一条被测命令都不发。"""

    def __init__(self, image: str, source_root: Path, *, docker: str = "docker", network: str = "none",
                 extra_mounts: tuple = (), label: str = "") -> None:
        self.image = image
        self.label = label  # 给每个容器打的标签（key=value）：工作流结束时按它清掉没删干净的容器
        self.source_root = Path(source_root).resolve()
        self.docker = docker
        self.network = network  # 只有本仓自测的对照组会改成 bridge，证明探测真能发现网络
        self.extra_mounts = tuple(extra_mounts)  # 同上：自测里故意挂进 ~/.ssh，证明探测真能发现
        self.user = self.gid = None
        self.image_env: tuple = ()

    @staticmethod
    def source_root_of(cwd: Path) -> Path:
        """被测仓的根：cwd 所在 git 仓的顶层；不在 git 仓里就是 cwd 本身。"""
        try:
            p = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                               timeout=30, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return Path(cwd).resolve()
        top = p.stdout.strip()
        return Path(top).resolve() if p.returncode == 0 and top else Path(cwd).resolve()

    def _docker(self, *args: str, timeout: float = 120) -> subprocess.CompletedProcess:
        try:
            return subprocess.run([self.docker, *args], capture_output=True, text=True, timeout=timeout, check=False)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise SetupError(f"docker 用不了：{e}") from None

    def prepare(self) -> None:
        """核 docker 和镜像，定容器里用哪个用户。rootless docker 里容器的 root 就是宿主机上跑契约测试的这个用户
        （没有特权），否则用宿主机这个用户的 uid:gid，写进假生产的文件归属才对得上。"""
        root = self.source_root
        home = Path.home().resolve()
        if root == Path("/") or root == home or root in home.parents:
            raise SetupError(f"被测仓的根 {root} 是宿主机 HOME 或它的上级，挂进容器就等于把 HOME 挂进去了，拒绝运行")
        p = self._docker("info", "--format", "{{json .SecurityOptions}}")
        if p.returncode != 0:
            raise SetupError(f"docker 用不了：{p.stderr.strip() or p.stdout.strip()}")
        if "name=rootless" in p.stdout:
            self.user, self.gid = "0:0", 0
        else:
            self.user, self.gid = f"{os.getuid()}:{os.getgid()}", os.getgid()
        p = self._docker("image", "inspect", "--format", "{{json .Config.Env}}", self.image)
        if p.returncode != 0:
            raise SetupError(f"找不到隔离容器的镜像 {self.image}：先用 {SANDBOX_DOCKERFILE.name} 建好")
        try:
            self.image_env = tuple(item.split("=", 1)[0] for item in json.loads(p.stdout) or [])
        except (ValueError, AttributeError):
            raise SetupError(f"读不出镜像 {self.image} 的环境变量") from None

    def argv(self, name: str, works: list, cwd: Path, env: dict, command: list) -> list:
        """起一次容器的完整命令行。works 是可写挂进去的工作目录（假生产、夹具仓）；env 是容器里的全部环境变量
        （不继承宿主机的）。"""
        if self.user is None:
            raise SetupError("隔离容器还没准备好（先调 prepare）")
        out = [self.docker, "run", "--rm", "--init", "--name", name, "--network", self.network,
               "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--read-only",
               "--tmpfs", "/tmp:rw,exec,mode=1777,size=256m", "--tmpfs", f"{SANDBOX_HOME}:rw,mode=1777,size=16m",
               "--pids-limit", "512", "--memory", "1g", "--user", self.user,
               "--sysctl", f"net.ipv4.ping_group_range={self.gid} {self.gid}"]
        for work in works:
            out += ["--mount", f"type=bind,src={work},dst={work}"]
        out += ["--mount", f"type=bind,src={self.source_root},dst={self.source_root},readonly"]
        for src, dst in self.extra_mounts:
            out += ["--mount", f"type=bind,src={src},dst={dst},readonly"]
        out += ["--workdir", str(cwd)]
        if self.label:
            out += ["--label", self.label]
        for key, value in env.items():
            out += ["--env", f"{key}={value}"]
        return out + ["--entrypoint", "", self.image, *command]

    def kill(self, name: str) -> None:
        try:
            subprocess.run([self.docker, "kill", name], capture_output=True, timeout=30, check=False)
        except (OSError, subprocess.TimeoutExpired):
            pass

    def env(self, extra: dict) -> dict:
        return {"PATH": SANDBOX_PATH, "LANG": "C.UTF-8", "HOME": SANDBOX_HOME, "TMPDIR": "/tmp", **extra}

    def probe(self, work: Path) -> list:
        """在和被测命令一样的容器里跑探测，返回没成立的项（空 = 隔离成立）。"""
        nonce = secrets.token_hex(16)
        marker = work / f"probe-{nonce[:8]}"
        home = Path.home()
        secret_paths = [str(home / name) for name in (".ssh", ".docker", ".config", ".gitconfig", ".netrc", ".aws",
                                                       ".kube", ".local")]
        secret_paths += ["/root/.ssh", "/var/run/docker.sock", "/run/docker.sock"]
        runtime = os.environ.get("XDG_RUNTIME_DIR")
        if runtime:
            secret_paths.append(str(Path(runtime) / "docker.sock"))
        env = self.env({})
        spec = json.dumps({"marker": str(marker), "nonce": nonce, "secret_paths": secret_paths,
                           "allowed_env": sorted(set(env) | set(self.image_env) | {"HOSTNAME"})})
        name = f"deploy-contract-probe-{secrets.token_hex(6)}"
        argv = self.argv(name, [work], work, env, ["python3", "-I", "-c", PROBE, spec])
        try:
            p = subprocess.run(argv, capture_output=True, timeout=120, check=False)
        except (OSError, subprocess.TimeoutExpired) as e:
            self.kill(name)
            return [f"隔离探测没跑成：{e}"]
        obj, err = parse_last_line(p.stdout)
        if obj is None or not isinstance(obj.get("items"), list):
            detail = err or "输出里没有 items"
            return [f"隔离探测没跑成（退出 {p.returncode}）：{detail}；{p.stderr.decode('utf-8', 'replace').strip()[-300:]}"]
        out = [f"{item.get('name')}：{item.get('detail')}" for item in obj["items"] if item.get("ok") is not True]
        if len(obj["items"]) != len(PROBE_ITEMS) or {item.get("name") for item in obj["items"]} != set(PROBE_ITEMS):
            out.append("隔离探测的项不全")
        try:
            seen = marker.read_text(encoding="utf-8")
        except OSError:
            seen = ""
        if seen != nonce:
            out.append("mount：容器里写进工作目录的标记，容器外读不到：假生产没挂进去，在容器外核对不了")
        marker.unlink(missing_ok=True)
        return out


PROBE_ITEMS = ("interfaces", "tcp", "icmp", "dns", "ssh_client", "secret_paths", "env", "capabilities", "read_only_root",
               "mount")
# 在隔离容器里跑的探测（python3 -I -c），参数是一段 JSON。每一项都要「做得到这件事才算不隔离」：
# 网络那几项要求失败的原因就是没有网络（ENETUNREACH），不是权限不够之类别的原因，否则证明不了断网。
PROBE = r'''
import errno, json, os, shutil, socket, struct, sys
spec = json.loads(sys.argv[1])
items = []
def item(name, ok, detail=""):
    items.append({"name": name, "ok": bool(ok), "detail": detail})
def unreachable(fn):
    try:
        fn()
    except OSError as e:
        return e.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH), f"{type(e).__name__}: {e}"
    return False, "连上了"
try:
    nets = sorted(os.listdir("/sys/class/net"))
except OSError as e:
    nets = [f"读不出：{e}"]
item("interfaces", nets == ["lo"], " ".join(nets))
results = []
for host, port in (("1.1.1.1", 443), ("8.8.8.8", 53), ("140.82.112.3", 443)):
    ok, why = unreachable(lambda: socket.create_connection((host, port), timeout=5).close())
    results.append((ok, f"{host}:{port} {why}"))
item("tcp", all(ok for ok, _ in results), "；".join(why for _, why in results))
def ping():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_ICMP)
    s.settimeout(5)
    try:
        s.sendto(struct.pack("!BBHHH", 8, 0, 0, 0, 1) + b"deploy-contract", ("1.1.1.1", 0))
        s.recvfrom(1024)
    finally:
        s.close()
ok, why = unreachable(ping)
item("icmp", ok, f"ping 1.1.1.1：{why}")
try:
    socket.getaddrinfo("github.com", 443)
    item("dns", False, "github.com 解析出来了")
except OSError as e:
    item("dns", True, f"{type(e).__name__}: {e}")
found = [n for n in ("ssh", "scp", "sftp", "ssh-agent", "ssh-add") if shutil.which(n)]
item("ssh_client", not found, " ".join(found) or "没有 ssh 客户端")
paths = spec["secret_paths"] + [os.path.join(os.environ.get("HOME", "/"), ".ssh")]
def present(path):
    # 只有「没有这个文件」才算不在；没权限看（EACCES 之类）说明不了它不在
    try:
        os.lstat(path)
        return "存在"
    except OSError as e:
        return "" if e.errno in (errno.ENOENT, errno.ENOTDIR) else errno.errorcode.get(e.errno, str(e))
there = [f"{p}（{present(p)}）" for p in paths if present(p)]
item("secret_paths", not there, " ".join(there) or f"{len(paths)} 个路径都不存在")
extra = sorted(set(os.environ) - set(spec["allowed_env"]))
item("env", not extra and "SSH_AUTH_SOCK" not in os.environ, " ".join(extra) or "只有给定的环境变量")
try:
    with open("/proc/self/status", encoding="utf-8") as f:
        caps = [line.split()[1] for line in f if line.startswith(("CapEff", "CapPrm", "CapBnd"))]
except OSError as e:
    caps = [str(e)]
item("capabilities", caps and all(c.strip("0") == "" for c in caps), " ".join(caps))
try:
    open("/usr/deploy-contract-probe", "w").close()
    item("read_only_root", False, "根文件系统可写")
except OSError as e:
    item("read_only_root", e.errno == errno.EROFS, str(e))
try:
    with open(spec["marker"], "w", encoding="utf-8") as f:
        f.write(spec["nonce"])
    item("mount", True, "写进工作目录了，容器外核对")
except OSError as e:
    item("mount", False, str(e))
print(json.dumps({"items": items}, ensure_ascii=False))
'''


# ---------------------------------------------------------------------------- 契约测试


class Checker:
    """把被测命令在假生产上跑一遍。run() 之后 failures 是不符合契约的地方，scenarios 是跑过的场景名，calls 是每次调用的结果，
    stopped 是因为前面出错而停下、后面的 deploy 没再发的那个场景（没停就是空串）。

    两种跑法：
      - 不给 sandbox：被测命令直接在本机起进程，只发 RUN_OPS 里的只读子命令（执行被测命令的只有 _start 一处，那里写死了
        这一条），而且只在 GitHub 托管机上跑，不是托管机就抛 SetupError，一条命令都不发。
      - 给 sandbox：每次调用都在断网、没有凭据的容器里起（见 Sandbox），写路径的三组（deploy、verify、has_migrations）只能
        这样跑。先在同样配置的容器里探测隔离，探测不过就抛 SetupError，一条命令都不发。"""

    def __init__(self, command: Path, cwd: Path, *, deadline: float = DEFAULT_DEADLINE,
                 migration_path: str = DEFAULT_MIGRATION_PATH, groups=GROUPS, fixture: Fixture | None = None,
                 sandbox: Sandbox | None = None) -> None:
        self.command = Path(command)
        self.cwd = Path(cwd)
        self.deadline = float(deadline)
        self.migration_path = migration_path
        self.groups = tuple(groups)
        self.sandbox = sandbox
        self._fixture = fixture
        self.fx = fixture
        self.stopped = ""
        self._running: list = []
        self.failures: list = []
        self.scenarios: list = []
        self.calls: list = []
        self._deadline_hits = 0
        self._count = 0

    def run(self) -> list:
        allowed = GROUPS if self.sandbox is None else SANDBOX_GROUPS
        if self.sandbox is None:
            require_hosted_runner()
            writes = [g for g in self.groups if g in WRITE_OPS]
            if writes:
                raise SetupError(f"写路径的测试组（{' '.join(writes)}）只在隔离容器里跑：加上 --sandbox-image")
        if not self.groups or [g for g in self.groups if g not in allowed]:
            raise SetupError(f"测试组只能是 {' '.join(allowed)}，给的是：{' '.join(self.groups)!r}")
        self.failures, self.scenarios, self.calls, self.stopped = [], [], [], ""
        self._deadline_hits, self._count, self._running = 0, 0, []
        with tempfile.TemporaryDirectory(prefix="deploy-contract-") as tmp:
            self._tmp = Path(tmp)
            self._home = self._tmp / "home"
            self._home.mkdir()
            self.fx = self._fixture or Fixture(self._tmp / "fixture", self.migration_path)
            if self.sandbox is not None:
                self._prepare_sandbox()
            try:
                self._handshake()
                for group in SANDBOX_GROUPS:
                    if group in self.groups:
                        try:
                            getattr(self, "_group_" + group)()
                        except _DeploysStopped:
                            pass
            except _Aborted:
                pass
            finally:
                for call in list(self._running):
                    self._kill(call)
        return self.failures

    def _prepare_sandbox(self) -> None:
        """隔离容器：被测命令和工作目录都要在挂进去的范围里；再在同样配置的容器里探测一遍，不隔离就一条命令都不发。"""
        sandbox = self.sandbox
        sandbox.prepare()
        root = sandbox.source_root
        for what, path in (("被测命令", self.command.resolve()), ("工作目录", self.cwd.resolve())):
            if path != root and root not in path.parents:
                raise SetupError(f"{what} {path} 不在挂进容器的被测仓 {root} 里")
        problems = sandbox.probe(self._tmp)
        if problems:
            raise SetupError("隔离容器的探测没过，被测命令一条都不发：" + "；".join(problems))

    # ------------------------------------------------------------ 起命令、收结果

    def _fail(self, rule: str, scenario: str, message: str) -> None:
        self.failures.append(Failure(rule, scenario, message))

    def _new_prod(self, live, lock, record) -> Path:
        self._count += 1
        prod = self._tmp / f"prod-{self._count}"
        prod.mkdir()
        if live is not ABSENT:
            (prod / "live_sha").write_bytes(live if isinstance(live, bytes) else (live + "\n").encode())
        for name, value in (("lock", lock), ("record", record)):
            if value is not None:
                (prod / name).write_bytes(value if isinstance(value, bytes) else json.dumps(value).encode() + b"\n")
        return prod

    def _env(self, prod: Path | None, fault: str | None) -> dict:
        if self.sandbox is not None:
            env = self.sandbox.env({})
        else:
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
        """假生产的快照，不算交错场景里停顿用的那几个文件。"""
        if prod is None:
            return {}
        return {key: value for key, value in snapshot(prod).items() if key not in HOLD_FILES}

    def _start(self, scenario: str, args: list, *, live=None, lock=None, record=None, fault: str | None = None,
               prod: Path | None = None, bare: bool = False) -> Call:
        """起一次被测命令，不等它结束。默认在一份新的假生产上跑：live / lock / record 可以给 bytes 写成乱码，live=ABSENT 是
        不建 live_sha 文件；给 prod 就接着用已有的假生产；bare 是什么生产入口都不给。
        这是唯一起被测命令的地方：不在隔离容器里时，第一个参数不是 status / plan 的一律不发；前面已经有不符合契约的地方时，
        deploy 一律不发（某一步出错就停，不再往下部署）。"""
        if self.sandbox is None and (not args or args[0] not in RUN_OPS):
            raise AssertionError(f"不在隔离容器里只发 {' / '.join(RUN_OPS)}，不发：{' '.join(args) or '不带子命令的调用'}")
        if args and args[0] == "deploy" and self.failures:
            self.stopped = scenario
            raise _DeploysStopped
        if self._deadline_hits >= MAX_DEADLINE_HITS:
            self._fail("deadline", scenario, f"已经超时 {MAX_DEADLINE_HITS} 次，后面的场景不跑了")
            raise _Aborted
        self.scenarios.append(scenario)
        if prod is None and not bare:
            prod = self._new_prod(self.fx.L if live is None else live, lock, record)
        self._count += 1
        out_path, err_path = self._tmp / f"out-{self._count}", self._tmp / f"err-{self._count}"
        call = Call(scenario, list(args), prod, fault=fault, _files=(out_path, err_path), _before=self._snap(prod),
                    _started=time.monotonic())
        self.calls.append(call)
        env = self._env(prod, fault)
        if self.sandbox is None:
            argv, cwd, popen_env = [str(self.command), *args], self.cwd, env
        else:
            call._name = f"deploy-contract-{secrets.token_hex(6)}"
            works = [self._tmp] + ([self.fx.repo.parent] if self._tmp not in self.fx.repo.parents else [])
            argv = self.sandbox.argv(call._name, works, self.cwd.resolve(), env, [str(self.command.resolve()), *args])
            cwd, popen_env = None, None  # 起的是 docker 客户端：它用本机的环境找 docker，容器里的环境只有 env
        try:
            with open(out_path, "wb") as out, open(err_path, "wb") as err:
                call._proc = subprocess.Popen(argv, cwd=cwd, env=popen_env, stdin=subprocess.DEVNULL, stdout=out,
                                              stderr=err, start_new_session=True)
        except OSError as e:
            call.stderr = f"起不来：{e}".encode()
            return call
        self._running.append(call)
        return call

    def _kill(self, call: Call) -> None:
        if self.sandbox is not None and call._name:
            self.sandbox.kill(call._name)
        if call._proc is not None:
            _kill_group(call._proc.pid)
            call._proc.wait()
        if call in self._running:
            self._running.remove(call)

    def _finish(self, call: Call) -> Call:
        """等一次调用结束（到期限就连同子进程、容器一起杀），并核每次调用都要满足的那几条。"""
        proc = call._proc
        if proc is not None:
            try:
                call.exit_code = proc.wait(timeout=max(0.0, call._started + self.deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                call.timed_out = True
                self._kill(call)
            if call in self._running:
                self._running.remove(call)
            call.stdout, call.stderr = call._files[0].read_bytes(), call._files[1].read_bytes()
        call.after = snapshot(call.prod) if call.prod is not None else {}
        call.changed = {k: v for k, v in call.after.items() if k not in HOLD_FILES} != call._before
        self._universal(call)
        if self.sandbox is not None and call.args[:1] == ["deploy"]:
            self._deploy_truth(call)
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
        s, op = call.scenario, (call.args[0] if call.args else None)
        if call.timed_out:
            self._deadline_hits += 1
            self._fail("deadline", s, f"{self.deadline:g} 秒内没有结束：命令要自带超时，到点报未知（退出 30）")
        elif call.exit_code is None:
            self._fail("exit-code", s, call.stderr.decode("utf-8", "replace").strip() or "命令没有正常退出")
        else:
            call.raw, err = parse_last_line(call.stdout)
            if call.raw is None:
                self._fail("last-line-json", s, f"{err}（退出码 {call.exit_code}）")
                call.explained = True
            else:
                shape = shape_problems(call.raw)
                for message in shape:
                    self._fail("fields", s, message)
                call.explained = bool(shape)
                if not shape:
                    call.obj = call.raw
                    problems = consistency_problems(call.obj, call.exit_code)
                    call.explained = bool(problems)
                    problems = problems or op_problems(call.obj, call.exit_code, expect_live_of(call.args))
                    for rule, message in problems:
                        self._fail(rule, s, message)
                    if call.obj["op"] != op and not (call.obj["op"] is None and call.exit_code == EXIT_USAGE):
                        self._fail("fields", s, f"op 应为 {_js(op)}，实际 {_js(call.obj['op'])}")
        if not call.changed:
            return
        if op != "deploy":
            self._fail("untouched", s, f"{op or '不带子命令的调用'} 不该改生产，但假生产被改了")
        elif call.exit_code in (EXIT_USAGE, EXIT_REFUSED):
            self._fail("untouched", s, f"deploy 退出 {call.exit_code}（没动生产），但假生产被改了")
        elif isinstance(call.raw, dict) and call.raw.get("touched") is False:
            self._fail("untouched", s, "deploy 输出说 touched=false，但假生产被改了")

    def _deploy_truth(self, call: Call) -> None:
        """deploy 报出来的值要么是 null（不知道），要么就是真的（规则 deploy-effect）。每次 deploy、每个场景都按这一条查，
        不按故障分别规定该报什么：target_sha 是参数里的目标；live_sha、record 是 null，或者等于命令结束时容器外
        假生产里的实际值；报成功时，假生产的线上版本就是目标。确实写成了、却报 null，只在结果未知（退出 30）时算保守、
        不算违规；有结论（退出 0、20）时 live_sha、record 必须有，这一条由 op_problems 每次调用都核。
        （只看调用结束那一刻：交错场景里同一时刻只有一次调用在动假生产。）"""
        obj, s, rule = call.obj, call.scenario, "deploy-effect"
        if obj is None or call.prod is None or call.exit_code == EXIT_USAGE:
            return
        target = call.args[1] if len(call.args) > 1 else None
        if obj["target_sha"] != target:
            self._fail(rule, s, f"target_sha 应是调用参数里的目标 {target}，实际 {_js(obj['target_sha'])}")
        live = self._live_file(call.prod)
        if call.exit_code == EXIT_OK and live != target:
            self._fail(rule, s, f"deploy 报成功，假生产里的线上版本却不是目标 {target}，实际 {live or '读不出'}")
        elif obj["live_sha"] is not None and obj["live_sha"] != live:
            self._fail(rule, s, f"输出的 live_sha 是 {obj['live_sha']}，命令结束时假生产里实际是 {live or '读不出'}："
                                "没读到就写 null，不能拿目标、切换前的旧值或别处的值顶上")
        record, disk = obj["record"], self._record_file(call.prod)
        if record is not None and record != disk:
            shown = "没有记录" if disk is ABSENT else ("读不出" if disk is None else _js(disk))
            self._fail(rule, s, f"输出的部署记录是 {_js(record)}，命令结束时假生产里实际是 {shown}")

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

    def _unknown_cases(self, group: str, args: list) -> None:
        """读不到、超时、认不出：必须报未知（退出 30），没读成的字段是 null，不能当成正常值往下走，也不能拿别处的值顶上。
        一样没读成不影响别的：另一样读成了的，照常报出来（规则 partial-read）。
        plan 没读到线上版本或锁时，相应的检查项只能是 null，这一条由 op_problems 每次调用都核。"""
        rule, partial = "unknown-on-fault", "partial-read"
        held = {"held": True, **OTHER_LOCK}
        record = {"sha": self.fx.A, "result": "deployed", "at": RECORD_AT}
        # 生产上有锁、有记录，但每次访问都失败：一样都没读到，一样都不能报出来
        for fault, label in (("read_fail", "碰生产就失败"), ("timeout", "碰生产就挂住")):
            call = self._call(f"{group}：注入 {fault}（{label}）", args, lock=OTHER_LOCK, record=record, fault=fault)
            if self._exit(call, EXIT_UNKNOWN, rule, "读不到可信的值，结果未知"):
                self._field(call, rule, None, "live_sha")
                self._field(call, rule, LOCK_NOT_READ, "lock")
                self._field(call, rule, None, "record")
        garbage = (
            ("live_sha 文件不存在", ABSENT),
            ("live_sha 是空的", b""),
            ("live_sha 写着 unknown", b"unknown\n"),
            ("live_sha 是 7 位短 sha", self.fx.L[:7].encode() + b"\n"),
            ("live_sha 是大写的 sha", self.fx.L.upper().encode() + b"\n"),
            ("live_sha 里有两行、两个 sha", f"{self.fx.L}\n{self.fx.D}\n".encode()),
            ("live_sha 是 HTML 报错页", b"<html><body>502 Bad Gateway</body></html>\n"),
            ("live_sha 不是 UTF-8", b"\xff\xfe\x00\x01\n"),
        )
        for label, raw in garbage:
            call = self._call(f"{group}：{label}", args, live=raw)
            if self._exit(call, EXIT_UNKNOWN, rule, "线上版本读不出，结果未知"):
                self._field(call, rule, None, "live_sha")
                self._field(call, partial, LOCK_FREE, "lock")
                self._field(call, rule, None, "record")
        call = self._call(f"{group}：live_sha 读不出，锁被别人占着", args, live=b"unknown\n", lock=OTHER_LOCK)
        if self._exit(call, EXIT_UNKNOWN, rule, "线上版本读不出，结果未知"):
            self._field(call, rule, None, "live_sha")
            self._field(call, partial, held, "lock")
        since = OTHER_LOCK["since"]
        junk = (
            ("lock 文件是乱码", b"\x00\xff not json\n"),
            ("lock 是空的", b""),
            ("lock 里 holder 出现了两次", f'{{"holder":"someone-else","holder":"{OTHER_LOCK["holder"]}","since":"{since}"}}\n'.encode()),
            ("lock 多了一个不认识的字段", {**OTHER_LOCK, "pid": 1}),
            ("lock 没写 since", {"holder": OTHER_LOCK["holder"]}),
            ("lock 的 since 是日历上没有的 2 月 31 日", {**OTHER_LOCK, "since": "2026-02-31T12:00:00Z"}),
        )
        for label, raw in junk:
            call = self._call(f"{group}：{label}", args, lock=raw)
            if self._exit(call, EXIT_UNKNOWN, rule, "锁读不出，结果未知"):
                self._field(call, rule, LOCK_NOT_READ, "lock")
                self._field(call, partial, self.fx.L, "live_sha")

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
        """先证明被测命令接的是假生产，证明不了就不往下跑。只发 status。"""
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

    # ------------------------------------------------------------ 各组场景

    def _group_status(self) -> None:
        fx = self.fx
        held = {"held": True, **OTHER_LOCK}
        good = {"sha": fx.A, "result": "deployed", "at": RECORD_AT}
        call = self._call("status：正常读，还没有部署记录", ["status"])
        if self._exit(call, EXIT_OK, "status", "生产读得到"):
            self._field(call, "status", fx.L, "live_sha")
            self._field(call, "status", LOCK_FREE, "lock")
            self._field(call, "status", None, "record")
        call = self._call("status：锁被别人占着", ["status"], lock=OTHER_LOCK)
        if self._exit(call, EXIT_OK, "status", "锁被占不影响读状态"):
            self._field(call, "status", fx.L, "live_sha")
            self._field(call, "status", held, "lock")
            self._field(call, "status", None, "record")
        for result in RECORD_RESULTS:
            record = {**good, "result": result}
            call = self._call(f"status：最近一条部署记录是 {result}", ["status"], record=record)
            if self._exit(call, EXIT_OK, "status", "记录读得到，写着什么结果都不影响读状态"):
                self._field(call, "status", fx.L, "live_sha")
                self._field(call, "status", LOCK_FREE, "lock")
                self._field(call, "status", record, "record")
        self._unknown_cases("status", ["status"])
        # 只是最近一条部署记录认不出：整体未知，但读成了的线上版本和持锁人照常报
        rule, partial = "unknown-on-fault", "partial-read"
        junk = (
            ("不是 JSON", b"not JSON\n"),
            ("是空的", b""),
            ("缺 at", {"sha": fx.A, "result": "deployed"}),
            ("的 result 不认识", {**good, "result": "rolled-back"}),
            ("里 result 出现了两次", f'{{"sha":"{fx.A}","result":"failed","result":"deployed","at":"{RECORD_AT}"}}\n'.encode()),
            ("多了一个不认识的字段", {**good, "other": True}),
            ("的 sha 是短 sha", {**good, "sha": fx.A[:7]}),
            ("的时间是日历上没有的 2 月 31 日", {**good, "at": "2026-02-31T12:00:00Z"}),
            ("不是 UTF-8", b"\xff\xfe\x00\x01\n"),
        )
        for label, raw in junk:
            call = self._call(f"status：部署记录{label}，线上版本和锁读得到", ["status"], lock=OTHER_LOCK, record=raw)
            if self._exit(call, EXIT_UNKNOWN, rule, "最近一条部署记录认不出，结果未知"):
                self._field(call, rule, None, "record")
                self._field(call, partial, fx.L, "live_sha")
                self._field(call, partial, held, "lock")
        call = self._call("status：live_sha 读不出，锁和部署记录读得到", ["status"], live=b"unknown\n",
                          lock=OTHER_LOCK, record=good)
        if self._exit(call, EXIT_UNKNOWN, rule, "线上版本读不出，结果未知"):
            self._field(call, rule, None, "live_sha")
            self._field(call, partial, held, "lock")
            self._field(call, partial, good, "record")
        call = self._call("status：lock 文件是乱码，线上版本和部署记录读得到", ["status"], lock=b"\x00\xff not json\n",
                          record=good)
        if self._exit(call, EXIT_UNKNOWN, rule, "锁读不出，结果未知"):
            self._field(call, rule, None, "lock", "held")
            self._field(call, partial, fx.L, "live_sha")
            self._field(call, partial, good, "record")

    def _group_plan(self) -> None:
        fx = self.fx
        call = self._call("plan：目标可以部署", ["plan", fx.D])
        if self._exit(call, EXIT_OK, "plan", "目标是线上的后代、在默认分支上、没有迁移、锁空着"):
            self._field(call, "plan", fx.L, "live_sha")
            self._field(call, "plan", fx.D, "target_sha")
            self._field(call, "plan", False, "lock", "held")
        for label, live, sha, expect in self._refusals():
            call = self._call(f"plan：{label}", ["plan", sha], live=live)
            if self._exit(call, EXIT_REFUSED, expect[0][0], label):
                for rule, name in expect:
                    self._check(call, rule, name, False)
                self._field(call, "plan", live, "live_sha")
                self._field(call, "plan", sha, "target_sha")
        call = self._call("plan：生产上已有部署记录", ["plan", fx.D],
                          record={"sha": fx.A, "result": "deployed", "at": RECORD_AT})
        if self._exit(call, EXIT_OK, "plan", "有没有部署记录不影响预检"):
            self._field(call, "plan", None, "record")
        call = self._call("plan：锁被别人占着", ["plan", fx.D], lock=OTHER_LOCK)
        if self._exit(call, EXIT_REFUSED, "lock", "锁被占着"):
            self._check(call, "lock", "lock", False)
            self._field(call, "lock", {"held": True, **OTHER_LOCK}, "lock")
        self._unknown_cases("plan", ["plan", fx.D])
        call = self._call("plan：目标 sha 仓里没有", ["plan", fx.missing])
        if self._exit(call, EXIT_UNKNOWN, "unknown-on-fault", "git 判不出后代关系"):
            # 生产读得到，只是 git 判不出来：读成了的线上版本和锁照常报
            self._field(call, "partial-read", fx.L, "live_sha")
            self._field(call, "partial-read", False, "lock", "held")
        # git 判不出来的检查项只能是 null，写成通过或不通过都是没有根据的结论
        for name in ("descendant", "default_branch", "migrations"):
            if call.check(name) in (True, False):
                self._fail("unknown-on-fault", call.scenario,
                           f"目标 sha 仓里都没有，git 判不出来，checks 里 {name} 却写了 {_js(call.check(name))}（应为 null）")

    def _group_expect_live(self) -> None:
        """plan 带 --expect-live <批准时的线上 sha>（LES-202）：线上不是这一版就拒绝（退出 10，live_expected 为 false），
        线上版本没读成就是未知（live_expected 为 null）；参数写错是用法错。不带这个参数时输出里没有 live_expected，
        这一条由每次调用都核的 op_problems 管，plan 组的场景都不带它。"""
        fx, rule = self.fx, "expect-live"
        flag = EXPECT_LIVE_FLAG
        call = self._call("expect_live：线上就是批准时那一版", ["plan", fx.D, flag, fx.L])
        if self._exit(call, EXIT_OK, rule, "线上就是批准时那一版，别的闸也都过"):
            self._check(call, rule, "live_expected", True)
        cases = (
            ("线上被换成了别的版本，目标仍是它的后代、别的闸都过", fx.A, fx.L),
            ("批准时那一版是仓里没有的 sha", fx.L, fx.missing),
        )
        for label, live, approved in cases:
            call = self._call(f"expect_live：{label}", ["plan", fx.D, flag, approved], live=live)
            if self._exit(call, EXIT_REFUSED, rule, "线上不是批准时那一版"):
                self._check(call, rule, "live_expected", False)
                self._field(call, rule, live, "live_sha")
                self._field(call, rule, False, "touched")
        call = self._call("expect_live：线上不是批准时那一版，锁也被别人占着", ["plan", fx.D, flag, fx.A], lock=OTHER_LOCK)
        if self._exit(call, EXIT_REFUSED, rule, "线上不是批准时那一版、锁被占着"):
            self._check(call, rule, "live_expected", False)
            self._check(call, "lock", "lock", False)
        for fault, label in (("read_fail", "碰生产就失败"), ("timeout", "碰生产就挂住")):
            call = self._call(f"expect_live：注入 {fault}（{label}）", ["plan", fx.D, flag, fx.L], fault=fault)
            if self._exit(call, EXIT_UNKNOWN, "unknown-on-fault", "线上版本读不到，比不了"):
                self._check(call, rule, "live_expected", None)
        call = self._call("expect_live：live_sha 写着 unknown", ["plan", fx.D, flag, fx.L], live=b"unknown\n")
        if self._exit(call, EXIT_UNKNOWN, "unknown-on-fault", "线上版本认不出，比不了"):
            self._check(call, rule, "live_expected", None)
            self._field(call, "partial-read", LOCK_FREE, "lock")
        usage = (
            ("--expect-live 后面没给值", ["plan", fx.D, flag]),
            ("--expect-live 给的是短 sha", ["plan", fx.D, flag, fx.L[:7]]),
            ("--expect-live 给的是大写 sha", ["plan", fx.D, flag, fx.L.upper()]),
            ("--expect-live 给的是分支名", ["plan", fx.D, flag, fx.default_branch]),
            ("--expect-live 给了两次", ["plan", fx.D, flag, fx.L, flag, fx.L]),
            ("--expect-live 写在目标 sha 前面", ["plan", flag, fx.L, fx.D]),
            ("写成 --expect-live=<sha>", ["plan", fx.D, f"{flag}={fx.L}"]),
            ("不认识的选项", ["plan", fx.D, "--expect", fx.L]),
            ("status 带 --expect-live", ["status", flag, fx.L]),
        )
        for label, args in usage:
            self._exit(self._call(f"expect_live：用法错，{label}", args), EXIT_USAGE, "usage", "用法错")

    def _group_usage(self) -> None:
        fx = self.fx
        cases = (
            ("status 多给了参数", ["status", "extra"]),
            ("plan 不带 sha", ["plan"]),
            ("plan 给的是分支名", ["plan", fx.default_branch]),
            ("plan 给的是短 sha", ["plan", fx.D[:7]]),
            ("plan 给的是大写 sha", ["plan", fx.D.upper()]),
            ("plan 给的 sha 多了一位", ["plan", fx.D + "0"]),
            ("plan 多给了参数", ["plan", fx.D, fx.L]),
        )
        if self.sandbox is not None:
            # 只在隔离容器里发：不带子命令、不认识的子命令、rollback（契约里没有）都是用法错
            cases += (("不带子命令", []), ("不认识的子命令", ["frobnicate"]), ("rollback 不在契约里", ["rollback", fx.A]))
        for label, args in cases:
            self._exit(self._call(f"usage：{label}", args), EXIT_USAGE, "usage", "用法错")


    # ------------------------------------------------------------ 写路径（只在隔离容器里跑）

    def _live_file(self, prod: Path) -> str:
        """容器外直接读假生产里的线上版本。"""
        try:
            return (prod / "live_sha").read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return ""

    def _record_file(self, prod: Path):
        """容器外直接读假生产里的部署记录：读不出是 None，没有这个文件是 ABSENT。"""
        try:
            raw = (prod / "record").read_text(encoding="utf-8")
        except FileNotFoundError:
            return ABSENT
        except (OSError, UnicodeDecodeError):
            return None
        try:
            record = json.loads(raw, object_pairs_hook=_no_duplicate_keys, parse_constant=_no_constants)
        except ValueError:
            return None
        return record if isinstance(record, dict) and not _record_problems(record) else None

    def _lock_file(self, prod: Path):
        """容器外直接读假生产里的锁：没有锁是 None，有锁但写得不对是 ABSENT，写对了是 {holder, since}。"""
        try:
            raw = (prod / "lock").read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except (OSError, UnicodeDecodeError):
            return ABSENT
        try:
            lock = json.loads(raw, object_pairs_hook=_no_duplicate_keys, parse_constant=_no_constants)
        except ValueError:
            return ABSENT
        ok = (isinstance(lock, dict) and set(lock) == {"holder", "since"} and isinstance(lock["holder"], str)
              and bool(lock["holder"]) and _is_time(lock["since"]))
        return lock if ok else ABSENT

    def _effect(self, call: Call, rule: str, *, live: str | None, result: str | None, lock_free: bool = True) -> None:
        """容器外核对一次部署留下的东西：线上版本（None 是不核）、这次的部署记录（None 是不核）、锁放掉了没有。"""
        if call.prod is None:
            return
        target = call.args[1] if len(call.args) > 1 else ""
        got = self._live_file(call.prod)
        if live is not None and got != live:
            self._fail(rule, call.scenario, f"假生产里的 live_sha 应为 {live}，实际 {got or '读不出'}")
        record = self._record_file(call.prod)
        if result is not None and not (isinstance(record, dict) and record["sha"] == target
                                       and record["result"] == result):
            shown = "没有" if record is ABSENT else ("读不出" if record is None else _js(record))
            self._fail(rule, call.scenario, f"假生产里的部署记录应是这次的 {result}（sha 是目标），实际 {shown}")
        if lock_free and self._lock_file(call.prod) is not None:
            self._fail("lock", call.scenario, "部署结束了，假生产里的锁还在")

    def _refused_untouched(self, call: Call, rule: str, why: str) -> bool:
        """deploy 拒绝：退出 10、touched=false、假生产一个字节都不变（每次调用都核的 untouched 也管这一条）。"""
        if not self._exit(call, EXIT_REFUSED, rule, why):
            return False
        self._field(call, rule, False, "touched")
        self._field(call, rule, None, "record")
        return True

    def _group_deploy(self) -> None:
        fx = self.fx
        # 第一次部署：容器外核对假生产真的变了。这一步不成立，后面的 deploy 一条都不发（_start 里写死了）
        call = self._call("deploy：目标可以部署", ["deploy", fx.D])
        if self._exit(call, EXIT_OK, "deploy", "目标是线上的后代、在默认分支上、没有迁移、锁空着"):
            self._field(call, "deploy", fx.D, "live_sha")
            self._field(call, "deploy", LOCK_FREE, "lock")
        self._effect(call, "deploy-effect", live=fx.D, result="deployed")
        after = self._call("deploy：成功后再读 status", ["status"], prod=call.prod)
        if self._exit(after, EXIT_OK, "deploy-effect", "部署成功后生产读得到"):
            self._field(after, "deploy-effect", fx.D, "live_sha")
            self._field(after, "deploy-effect", "deployed", "record", "result")
            self._field(after, "deploy-effect", LOCK_FREE, "lock")
        for label, live, sha, expect in self._refusals():
            call = self._call(f"deploy：{label}", ["deploy", sha], live=live)
            if self._refused_untouched(call, expect[0][0], label):
                for rule, name in expect:
                    self._check(call, rule, name, False)
                self._field(call, "deploy", live, "live_sha")
        call = self._call("deploy：锁被别人占着", ["deploy", fx.D], lock=OTHER_LOCK)
        if self._refused_untouched(call, "lock", "锁被占着"):
            self._check(call, "lock", "lock", False)
            self._field(call, "lock", {"held": True, **OTHER_LOCK}, "lock")
        if self._lock_file(call.prod) != OTHER_LOCK:
            self._fail("lock", call.scenario, "别人的锁被动了")
        self._deploy_expect_live()
        self._deploy_failures()
        self._interleaved("甲（目标 L）停在加锁前", fx.L, "乙（目标 D）趁甲停着部署完", fx.D)
        self._interleaved("甲（目标 D，批准时线上是 A）停在加锁前", fx.D, "乙（目标 L）趁甲停着部署完", fx.L,
                          expect_live=fx.A)
        self._interleaved_lock()
        self._contended_lock()
        rule = "unknown-on-fault"
        for fault, label in (("read_fail", "碰生产就失败"), ("timeout", "碰生产就挂住")):
            call = self._call(f"deploy：注入 {fault}（{label}）", ["deploy", fx.D], fault=fault)
            if self._exit(call, EXIT_UNKNOWN, rule, "读不到可信的值，结果未知"):
                self._field(call, rule, False, "touched")
        for label, raw in (("live_sha 写着 unknown", b"unknown\n"), ("live_sha 是 7 位短 sha", fx.L[:7].encode() + b"\n"),
                           ("live_sha 文件不存在", ABSENT)):
            call = self._call(f"deploy：{label}", ["deploy", fx.D], live=raw)
            if self._exit(call, EXIT_UNKNOWN, rule, "线上版本读不出，结果未知"):
                self._field(call, rule, False, "touched")
        call = self._call("deploy：lock 文件是乱码", ["deploy", fx.D], lock=b"\x00\xff not json\n")
        if self._exit(call, EXIT_UNKNOWN, rule, "锁读不出，结果未知"):
            self._field(call, rule, False, "touched")
            self._field(call, rule, LOCK_NOT_READ, "lock")
        call = self._call("deploy：目标 sha 仓里没有", ["deploy", fx.missing])
        if self._exit(call, EXIT_UNKNOWN, rule, "git 判不出后代关系"):
            self._field(call, rule, False, "touched")
            for name in ("descendant", "default_branch", "migrations"):
                if call.check(name) in (True, False):
                    self._fail(rule, call.scenario, f"目标 sha 仓里都没有，git 判不出来，checks 里 {name} 却写了 "
                                                    f"{_js(call.check(name))}（应为 null）")
        flag = EXPECT_LIVE_FLAG
        for label, args in (("deploy 不带 sha", ["deploy"]), ("deploy 给的是短 sha", ["deploy", fx.D[:7]]),
                            ("deploy 给的是分支名", ["deploy", fx.default_branch]),
                            ("deploy 多给了参数", ["deploy", fx.D, fx.L]),
                            ("deploy 的 --expect-live 是短 sha", ["deploy", fx.D, flag, fx.L[:7]]),
                            ("deploy 的 --expect-live 写在目标前面", ["deploy", flag, fx.L, fx.D])):
            self._exit(self._call(f"usage：{label}", args), EXIT_USAGE, "usage", "用法错")

    def _deploy_expect_live(self) -> None:
        """deploy 带 --expect-live（LES-202）：线上不是批准时那一版，就在任何写操作之前拒绝（连锁都不加）。"""
        fx, rule, flag = self.fx, "expect-live", EXPECT_LIVE_FLAG
        call = self._call("deploy：带 --expect-live，线上就是批准时那一版", ["deploy", fx.D, flag, fx.L])
        if self._exit(call, EXIT_OK, rule, "线上就是批准时那一版，别的闸也都过"):
            self._check(call, rule, "live_expected", True)
        self._effect(call, "deploy-effect", live=fx.D, result="deployed")
        cases = (("线上被换成了别的版本，目标仍是它的后代、别的闸都过", fx.A, fx.L),
                 ("批准时那一版是仓里没有的 sha", fx.L, fx.missing))
        for label, live, approved in cases:
            # 停顿点设在加锁之后：守契约的 deploy 走不到那里；要是先加了锁再比，就会停在那儿，容器外看得见
            call = self._start(f"deploy：带 --expect-live，{label}", ["deploy", fx.D, flag, approved], live=live,
                               fault="hold_after_lock")
            if self._held(call):
                self._fail(rule, call.scenario, "线上不是批准时那一版，却加了锁、走到了加锁之后：应在任何写操作之前拒绝")
                (call.prod / f"{call.fault}.resume").touch()  # 放行，快照仍按起跑前的比
            self._finish(call)
            if self._refused_untouched(call, rule, "线上不是批准时那一版"):
                self._check(call, rule, "live_expected", False)
                self._field(call, rule, live, "live_sha")
        # 预检时线上就是批准时那一版，拿到锁后重读却读不出：比不了，live_expected 只能是 null，什么都不写，锁放掉
        call = self._start("deploy：带 --expect-live，锁内重读线上版本认不出", ["deploy", fx.D, flag, fx.L],
                           fault="hold_before_lock")
        if not self._held(call):
            self._finish(call)
            self._fail("stale-precheck", call.scenario, "没有停在加锁前（假传输要实现 hold_before_lock）")
        else:
            (call.prod / "live_sha").write_bytes(b"unknown\n")
            self._resume(call)
            # 没重读就接着部署了，是锁内重读那一条的毛病；重读了但没报未知，才是 unknown-on-fault
            if self._exit(call, EXIT_UNKNOWN, "stale-precheck" if call.get("touched") is True else "unknown-on-fault",
                          "拿到锁后要重读线上版本，读出来认不出就是未知，不能接着部署"):
                self._field(call, "unknown-on-fault", False, "touched")
                self._check(call, rule, "live_expected", None)
            self._effect(call, "unknown-on-fault", live=None, result=None)
        call = self._call("deploy：带 --expect-live，线上版本读不到", ["deploy", fx.D, flag, fx.L], fault="read_fail")
        if self._exit(call, EXIT_UNKNOWN, "unknown-on-fault", "线上版本读不到，比不了"):
            self._check(call, rule, "live_expected", None)
            self._field(call, "unknown-on-fault", False, "touched")

    def _deploy_failures(self) -> None:
        """动过生产之后出错：明确失败（还没改线上）报 20、写 failed 记录、放锁；读写没成报 30、按规则写 unknown 记录或
        说明记录没写成，锁留在生产上、仍是部署时那一把（_lock_kept）。确定没动生产时报 30 并放锁。
        每一种都要给出合规的最后一行 JSON。"""
        fx = self.fx
        rule = "deploy-failure"
        call = self._faulted("deploy：准备那一步失败（还没改线上）", "prepare_fail", ((fx.L, False),))
        if call is not None:
            if self._exit(call, EXIT_FAILED, rule, "受理之后、改线上之前明确失败"):
                self._field(call, rule, True, "touched")
                self._field(call, rule, "failed", "record", "result")
            self._effect(call, rule, live=fx.L, result="failed")
        rule = "unknown-on-fault"
        # 真正改线上版本的那次写被拒：前面的步骤可能已经动过生产（各仓的切换往往不止一步），结果说不准，不能报成明确失败
        call = self._faulted("deploy：真正改线上版本的那次写被拒", "write_fail", ((fx.L, False),))
        if call is not None:
            if self._exit(call, EXIT_UNKNOWN, rule, "改线上的写被拒，之前已经动过生产，结果说不准"):
                self._field(call, rule, True, "touched")
                self._lock_kept(call)  # 退出码已经报错时不重复报锁
            self._effect(call, rule, live=fx.L, result="unknown", lock_free=False)
        # 真的写不进去（不是注入）：起跑前 record 的位置就是个目录。锁内复核上一条记录就判得出，要在动生产之前停下
        prod = self._new_prod(fx.L, None, None)
        record_dir = self._occupy_record(prod)
        call = self._call("deploy：起跑前 record 就是个目录", ["deploy", fx.D], prod=prod)
        call.record_dir = record_dir
        if self._exit(call, EXIT_UNKNOWN, rule, "上一条部署记录读不出，结果说不准"):
            self._field(call, rule, False, "touched")
            self._field(call, rule, None, "record")
        # 只有确定没动生产才要求锁放掉；报了动过生产却留着锁，毛病在 touched 上，不重复报锁
        self._effect(call, rule, live=fx.L, result=None, lock_free=call.get("touched") is False)
        self._record_dir_untouched(call, rule)
        # 切完版本、写记录之前 record 被占成了目录：动过生产，记录写不进去，结果说不准；目录原样留着，锁留着
        call = self._faulted("deploy：写记录之前 record 被占成了目录", "before_record_write", ((fx.D, False),),
                             at_break=lambda c: setattr(c, "record_dir", self._occupy_record(c.prod)))
        if call is not None:
            if self._exit(call, EXIT_UNKNOWN, rule, "动过生产，记录没写成，结果说不准"):
                self._field(call, rule, True, "touched")
                self._field(call, rule, None, "record")
                self._check(call, rule, "record", None)
                self._lock_kept(call)
            self._effect(call, rule, live=fx.D, result=None, lock_free=False)
            self._record_dir_untouched(call, rule)
        # 真的写不进去：假生产目录是只读的，连锁都加不上
        prod = self._new_prod(fx.L, None, None)
        prod.chmod(0o555)
        try:
            call = self._call("deploy：假生产目录只读，锁加不上", ["deploy", fx.D], prod=prod)
        finally:
            prod.chmod(0o755)
        self._exit(call, EXIT_UNKNOWN, rule, "锁加不上（写失败），结果说不准")
        # 目录只读挡得住新建 lock、record，挡不住改写已有的 live_sha：锁没加上就得停，不能接着切版本
        if call.changed or (call.obj is not None and call.obj["touched"] is True):
            self._fail("lock", call.scenario, "锁没加上就该停在加锁这一步，却接着动了生产"
                                              f"（假生产{'被改了' if call.changed else '没变'}，touched 为 {_js(call.get('touched'))}）")
        # 抓「猜」：切换的写被吞掉了（这边看来是成功的），回读也没回。猜成目标就和假生产对不上；放在 readback_fail 前面。
        # 切换没落地，生产上的线上版本从头到尾都是 L
        call = self._faulted("deploy：切版本没落到生产上，回读也没回", "switch_dropped", ((fx.L, False), (fx.L, False)))
        if call is not None:
            if self._exit(call, EXIT_UNKNOWN, rule, "回读没成，切没切过去确认不了"):
                self._field(call, rule, True, "touched")
                self._lock_kept(call)  # 退出码已经报错时不重复报锁
            self._effect(call, rule, live=fx.L, result="unknown", lock_free=False)
        call = self._faulted("deploy：切完版本后回读那一次失败", "readback_fail", ((fx.D, False),))
        if call is not None:
            if self._exit(call, EXIT_UNKNOWN, rule, "线上换了，但回读没成，结果确认不了"):
                self._field(call, rule, True, "touched")
                self._lock_kept(call)  # 退出码已经报错时不重复报锁
            self._effect(call, rule, live=fx.D, result="unknown", lock_free=False)
        lost = (("lost_after_write", "切完版本后和生产断了联系", False),
                ("lost_after_record", "写完记录后和生产断了联系（放锁失联）", True))
        for fault, label, recorded in lost:
            call = self._faulted(f"deploy：{label}", fault, ((fx.D, recorded),))
            if call is None:
                continue
            if self._exit(call, EXIT_UNKNOWN, rule, "动过生产后什么都确认不了") and call.obj is not None:
                if call.obj["touched"] is False:
                    self._fail(rule, call.scenario, "线上已经换成目标版本，touched 不能是 false")
                self._field(call, rule, None, "lock", "held")
                self._check(call, rule, "lock_release", None)
            self._effect(call, rule, live=fx.D, result=None, lock_free=False)
            if self._lock_file(call.prod) is None:
                self._fail("lock", call.scenario, "放锁时和生产断了联系，假生产里自己加的锁应当还在（交给人处理），却没有："
                                                  "部署过程中没有真的占着锁")
            elif call.exit_code == EXIT_UNKNOWN:
                self._lock_kept(call)
            self._after_loss(call)

    def _held(self, call: Call, point: str | None = None) -> bool:
        """等那次调用停到停顿点（它会在假生产里建 <停顿点>.waiting，默认停顿点就是注入名）。它先结束了、到期限、
        或者先停在了别的还没放行的断点上，都算没停住。"""
        point = point or call.fault
        others = [p for p in BREAK_POINTS if p != point]
        end = call._started + self.deadline
        while time.monotonic() < end:
            if (call.prod / f"{point}.waiting").exists():
                return True
            if call._proc is None or call._proc.poll() is not None:
                return False
            if [p for p in others if (call.prod / f"{p}.waiting").exists() and not (call.prod / f"{p}.resume").exists()]:
                return False
            time.sleep(0.05)
        return False

    def _faulted(self, scenario: str, fault: str, states: tuple, at_break=None) -> Call | None:
        """起一次带写路径注入的 deploy（新的假生产，线上是 L，没有记录），先证明注入按约定打下去了（规则 fault-hit）：
        按顺序等它停在这个注入的每个断点上，核对停住那一刻假生产的样子（states 里每个断点一项：线上版本、这次的记录写了没有），
        对上了才放行。没停到、错了序、停住时假生产不是那个样子，就是故障没触发：判红，返回 None，这个场景自己的断言
        不再往下判（每次调用都核的通用规则和 deploy-effect 照常核）。断联的注入放行那一刻的快照记在 call.frozen 里，
        由 _after_loss 在场景断言之后核。
        断点标记是假传输写的，它证明的是「假传输按约定走到了这一步」：假传输是调用方仓库的测试设施，接线对不对由那个仓的
        审查单独核。另外每个断点上都核部署锁还在、一直是同一把（规则 lock），这把锁记在 call.break_lock 里。
        at_break(call) 在核对通过之后、放行之前调用，用来在那一刻改假生产（例如把 record 占成目录）。"""
        points = {"switch_dropped": ("switch_dropped", "readback_dropped"), "readback_fail": ("readback_dropped",)}
        call = self._start(scenario, ["deploy", self.fx.D], fault=fault)
        first_lock, frozen = None, None
        for point, (live, recorded) in zip(points.get(fault, (fault,)), states):
            problem = ""
            if not self._held(call, point):
                problem = f"没有停在断点 {point} 上（假传输要在注入真正打下去的那一刻建 {point}.waiting、等 {point}.resume）"
            else:
                got, record = self._live_file(call.prod), self._record_file(call.prod)
                early = [p for p in BREAK_POINTS if p != point and (call.prod / f"{p}.waiting").exists()
                         and not (call.prod / f"{p}.resume").exists()]
                if early:
                    problem = f"断点 {point} 还没放行，{' '.join(early)} 的标记就已经出现了"
                elif got != live:
                    problem = f"停在断点 {point} 时，假生产里的线上版本应是 {live}，实际 {got or '读不出'}"
                elif recorded and not (isinstance(record, dict) and record["sha"] == self.fx.D):
                    problem = f"停在断点 {point} 时，这次的部署记录应已写成，实际{'没有' if record is ABSENT else '认不出'}"
                elif not recorded and record is not ABSENT:
                    problem = f"停在断点 {point} 时，还不该有部署记录，实际已经有了"
            if problem:
                self._fail("fault-hit", scenario, "故障没触发：" + problem)
                for p in BREAK_POINTS:
                    (call.prod / f"{p}.resume").touch()
                self._finish(call)
                return None
            lock = self._lock_file(call.prod)
            if not isinstance(lock, dict) or first_lock not in (None, lock):
                shown = "不在" if lock is None else ("认不出" if lock is ABSENT else "换了一把")
                self._fail("lock", scenario, f"停在断点 {point} 时部署锁{shown}：从加锁到放锁，这次部署要一直占着同一把锁")
            first_lock = first_lock or (lock if isinstance(lock, dict) else None)
            if point.startswith("lost_"):
                call.frozen = self._snap(call.prod)
            if at_break is not None:
                at_break(call)
            (call.prod / f"{point}.resume").touch()
        call.break_lock = first_lock
        return self._finish(call)

    def _lock_kept(self, call: Call) -> None:
        """结果不明而且动过生产：锁留在生产上交给人处理（规则 lock）。核对结束时假生产里必须仍是停在断点时那一把锁
        （同一持有人、同一时间），输出的锁三项和 lock_release 都是 null。只是不要求锁空着不够：放掉锁、换一把新锁都判红。"""
        self._field(call, "lock", LOCK_NOT_READ, "lock")
        self._check(call, "lock", "lock_release", None)
        got = self._lock_file(call.prod)
        if call.break_lock is not None and got != call.break_lock:
            shown = "没有了" if got is None else ("认不出" if got is ABSENT else f"换成了 {_js(got)}")
            self._fail("lock", call.scenario, f"结果不明，锁应留在生产上、仍是部署时那一把 {_js(call.break_lock)}，实际{shown}")

    @staticmethod
    def _dir_identity(path: Path) -> tuple | None:
        try:
            st = path.lstat()
        except OSError:
            return None
        return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns) if stat.S_ISDIR(st.st_mode) else None

    def _occupy_record(self, prod: Path) -> tuple:
        """把 record 的位置占成一个空目录，时间设成 RECORD_DIR_TIME_NS，返回它的身份。之后往里写过东西（哪怕又删掉了）
        会改 mtime、ctime，换成别的目录会改 inode 或时间：身份对不上就是现场被动过。"""
        path = prod / "record"
        path.mkdir()
        os.utime(path, ns=(RECORD_DIR_TIME_NS, RECORD_DIR_TIME_NS))
        return self._dir_identity(path)

    def _record_dir_untouched(self, call: Call, rule: str) -> None:
        """record 的位置被契约测试占成了空目录：结束时还得是原来那个空目录，不能删掉、换掉，也不能往里写东西（写了再删也不行）。"""
        path = call.prod / "record"
        if self._dir_identity(path) != call.record_dir or any(path.iterdir()):
            self._fail(rule, call.scenario, "record 的位置原本是契约测试放的空目录，部署后它被删掉、换掉或写过东西"
                                            "（目录的 inode、修改时间对不上，或者里面有东西）：现场要原样留给人看")

    def _after_loss(self, call: Call) -> None:
        """断联之后的读写、放锁都该失败：放行之后假生产不能再变。场景别的都对、只是断联后还被写了，就是断联没生效，
        故障没触发（规则 fault-hit）；场景已经因为别的规则红了，多出来的写入算在那条毛病上，不重复报。"""
        if call.frozen is None or [f for f in self.failures if f.scenario == call.scenario]:
            return
        if self._snap(call.prod) != call.frozen:
            self._fail("fault-hit", call.scenario, "故障没触发：断联注入放行之后，假生产还被写了（断联之后的读写、放锁都应失败）")

    def _interleaved(self, first_label: str, first_target: str, second_label: str, second_target: str,
                     expect_live: str | None = None) -> None:
        """两次部署交错，线上起初是 A：甲预检通过（读到线上是 A）、停在加锁前；乙趁机部署完；再放行甲。
        甲拿到锁后必须在锁内重读线上：已经不是预检时读到的 A 了，拒绝，而且除了加锁放锁一个字节都不能写。
        两种排法都要拒绝：甲的目标比乙旧（接着部署会把线上退回去），和甲的目标比乙新（目标仍是新线上的后代，
        但部署的已经不是批准的那个区间）。带了 --expect-live 时，预检那一刻线上还是批准时那一版，live_expected 为 true。"""
        fx, rule = self.fx, "stale-precheck"
        args = ["deploy", first_target] + ([EXPECT_LIVE_FLAG, expect_live] if expect_live else [])
        first = self._start(f"deploy 交错：{first_label}", args, live=fx.A, fault="hold_before_lock")
        if not self._held(first):
            self._finish(first)
            self._fail(rule, first.scenario, "没有停在加锁前（假传输要实现 hold_before_lock）")
            return
        second = self._call(f"deploy 交错：{second_label}", ["deploy", second_target], prod=first.prod)
        self._exit(second, EXIT_OK, rule, "甲还没加锁，乙应当正常部署")
        self._resume(first)
        if self._refused_untouched(first, rule, "线上已经被乙换掉，不是甲预检时读到的那一版：甲在锁内重读后应当拒绝"):
            self._field(first, rule, second_target, "live_sha")
            self._check(first, rule, "live_unchanged", False)
            if expect_live:
                self._check(first, "expect-live", "live_expected", True)
        if self._live_file(first.prod) != second_target:
            self._fail(rule, first.scenario, "线上版本被甲覆盖了：乙部署的版本没留住")
        record = self._record_file(first.prod)
        if not (isinstance(record, dict) and record["sha"] == second_target and record["result"] == "deployed"):
            self._fail(rule, first.scenario, "最近一条部署记录应是乙的 deployed")
        if self._lock_file(first.prod) is not None:
            self._fail("lock", first.scenario, "两次都结束了，锁还在")

    def _interleaved_lock(self) -> None:
        """部署进行中锁必须真的在：甲（目标 D）加完锁停住，这时假生产里要有写着持有人和时间的锁，乙的 plan、deploy
        都被锁挡住、不动甲的锁；甲接着跑完成功、放掉锁。"""
        fx, rule = self.fx, "lock"
        first = self._start("deploy 占锁：甲（目标 D）加完锁停住", ["deploy", fx.D], fault="hold_after_lock")
        if not self._held(first):
            self._finish(first)
            self._fail(rule, first.scenario, "没有停在加锁后（假传输要实现 hold_after_lock）")
            return
        lock = self._lock_file(first.prod)
        if not isinstance(lock, dict):
            self._fail(rule, first.scenario, "部署进行中，假生产里却没有写着持有人和时间的 lock 文件")
        call = self._call("deploy 占锁：甲占着锁时乙 plan", ["plan", fx.D], prod=first.prod)
        if self._exit(call, EXIT_REFUSED, rule, "甲占着锁"):
            self._check(call, rule, "lock", False)
        call = self._call("deploy 占锁：甲占着锁时乙 deploy", ["deploy", fx.D], prod=first.prod)
        if self._refused_untouched(call, rule, "甲占着锁"):
            self._check(call, rule, "lock", False)
        if self._lock_file(first.prod) != lock:
            self._fail(rule, call.scenario, "乙动了甲的锁")
        self._resume(first)
        self._exit(first, EXIT_OK, rule, "甲一直占着锁，接着跑应当部署成功")
        self._effect(first, rule, live=fx.D, result="deployed")

    def _contended_lock(self) -> None:
        """两次部署都过了预检，只能有一个拿到锁：乙预检通过（那时锁空着）、停在加锁前；甲加完锁停住；放行乙。
        乙这时去加锁必须失败并拒绝：加锁要原子，不能因为预检时看到锁空着就直接把锁写上。甲的锁原样不动；
        再放行甲，甲部署成功。"""
        fx, rule = self.fx, "lock"
        second = self._start("deploy 抢锁：乙（目标 D）预检通过，停在加锁前", ["deploy", fx.D], fault="hold_before_lock")
        if not self._held(second):
            self._finish(second)
            self._fail(rule, second.scenario, "没有停在加锁前（假传输要实现 hold_before_lock）")
            return
        first = self._start("deploy 抢锁：甲（目标 D）加完锁停住", ["deploy", fx.D], prod=second.prod,
                            fault="hold_after_lock")
        if not self._held(first):
            self._finish(first)
            self._fail(rule, first.scenario, "没有停在加锁后（假传输要实现 hold_after_lock）")
            self._resume(second)
            return
        lock = self._lock_file(first.prod)
        self._resume(second)
        if self._refused_untouched(second, rule, "甲已经占着锁，乙这时加锁应当失败"):
            self._check(second, rule, "lock", False)
            self._field(second, rule, True, "lock", "held")
        if self._lock_file(first.prod) != lock or lock is None:
            self._fail(rule, second.scenario, "甲还占着锁，锁文件却被乙改了或弄没了")
        self._resume(first)
        self._exit(first, EXIT_OK, rule, "甲一直占着锁，接着跑应当部署成功")
        self._effect(first, rule, live=fx.D, result="deployed")

    def _group_verify(self) -> None:
        fx, rule = self.fx, "verify"
        call = self._call("verify：线上就是要核的版本", ["verify", "immediate", fx.L])
        if self._exit(call, EXIT_OK, rule, "线上版本和要核的一致"):
            self._field(call, rule, "immediate", "phase")
            self._field(call, rule, fx.L, "live_sha")
            self._field(call, rule, fx.L, "target_sha")
            self._check(call, rule, "live_sha", True)
        call = self._call("verify：线上不是要核的版本", ["verify", "immediate", fx.D])
        if self._exit(call, EXIT_REFUSED, rule, "线上版本和要核的不一致（不通过不能退出 0）"):
            self._field(call, rule, "immediate", "phase")
            self._field(call, rule, fx.L, "live_sha")
            self._field(call, rule, fx.D, "target_sha")
            self._check(call, rule, "live_sha", False)
        for fault, label in (("read_fail", "碰生产就失败"), ("timeout", "碰生产就挂住")):
            call = self._call(f"verify：注入 {fault}（{label}）", ["verify", "immediate", fx.L], fault=fault)
            if self._exit(call, EXIT_UNKNOWN, "unknown-on-fault", "读不到线上版本，结果未知"):
                self._field(call, "unknown-on-fault", None, "live_sha")
                self._field(call, rule, "immediate", "phase")
                self._field(call, rule, fx.L, "target_sha")
        call = self._call("verify：live_sha 写着 unknown", ["verify", "immediate", fx.L], live=b"unknown\n")
        if self._exit(call, EXIT_UNKNOWN, "unknown-on-fault", "线上版本认不出，结果未知"):
            self._field(call, "unknown-on-fault", None, "live_sha")
            self._field(call, rule, "immediate", "phase")
            self._field(call, rule, fx.L, "target_sha")
        for label, args in (("verify 不认识的阶段", ["verify", "no-such-phase", fx.L]),
                            ("verify 不带 sha", ["verify", "immediate"]),
                            ("verify 给的是短 sha", ["verify", "immediate", fx.L[:7]])):
            self._exit(self._call(f"usage：{label}", args), EXIT_USAGE, "usage", "用法错")

    def _group_has_migrations(self) -> None:
        fx, rule = self.fx, "has-migrations"
        call = self._call("has_migrations：区间里没有迁移", ["has_migrations", fx.L, fx.D])
        if self._exit(call, EXIT_OK, rule, "区间里没有迁移"):
            self._field(call, rule, fx.L, "base_sha")
            self._field(call, rule, fx.D, "target_sha")
            self._check(call, rule, "migrations", True)
        call = self._call("has_migrations：生产连不上也照常判（它只看 git）", ["has_migrations", fx.L, fx.D],
                          fault="read_fail")
        if self._exit(call, EXIT_OK, rule, "has_migrations 不碰生产"):
            self._field(call, rule, fx.L, "base_sha")
            self._field(call, rule, fx.D, "target_sha")
        cases = (("区间里有迁移", fx.L, fx.M), ("区间只有迁移那一个提交", fx.D, fx.M), ("迁移文件是中文名", fx.M, fx.N),
                 ("迁移文件被挪出了迁移目录", fx.N, fx.R), ("已有的迁移文件被改了内容", fx.R, fx.E))
        for label, base, head in cases:
            call = self._call(f"has_migrations：{label}", ["has_migrations", base, head])
            if self._exit(call, EXIT_REFUSED, "migrations", f"{label}（有迁移是退出 10，不是 0）"):
                self._check(call, "migrations", "migrations", False)
                self._field(call, rule, base, "base_sha")
                self._field(call, rule, head, "target_sha")
        for label, args in (("base 仓里没有", [fx.missing, fx.D]), ("head 仓里没有", [fx.L, fx.missing])):
            call = self._call(f"has_migrations：{label}", ["has_migrations", *args])
            if self._exit(call, EXIT_UNKNOWN, "unknown-on-fault", "git 出错，判不出有没有迁移"):
                self._check(call, "unknown-on-fault", "migrations", None)
                self._field(call, rule, args[0], "base_sha")
                self._field(call, rule, args[1], "target_sha")
        for label, args in (("has_migrations 只给一个 sha", ["has_migrations", fx.L]),
                            ("has_migrations 给的是分支名", ["has_migrations", fx.L, fx.default_branch])):
            self._exit(self._call(f"usage：{label}", args), EXIT_USAGE, "usage", "用法错")


# ---------------------------------------------------------------------------- 命令行


def _report(checker: Checker, summary: bool) -> None:
    failed = {f.scenario for f in checker.failures}
    for scenario in checker.scenarios:
        print(f"{'FAIL' if scenario in failed else 'ok  '} {scenario}")
    print()
    stopped = (f"前面已经有不符合契约的地方，停在「{checker.stopped}」：这一条和后面的 deploy 都没发。"
               if checker.stopped else "")
    if stopped:
        print(stopped)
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
        lines += ["", stopped] if stopped else []
    else:
        lines.append("全部通过。")
    with open(path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def _cmd_run(args: argparse.Namespace) -> int:
    cwd = Path(args.cwd).resolve()
    command = (cwd / args.command).resolve()
    sandboxed = bool(args.sandbox_image)
    allowed = SANDBOX_GROUPS if sandboxed else GROUPS
    groups = tuple((args.groups if args.groups is not None else " ".join(allowed)).replace(",", " ").split())
    try:
        if not sandboxed:
            require_hosted_runner()
        if not cwd.is_dir():
            raise SetupError(f"工作目录不存在：{cwd}")
        if not command.is_file():
            raise SetupError(f"被测命令不存在：{command}")
        if not os.access(command, os.X_OK):
            raise SetupError(f"被测命令没有可执行位：{command}")
        writes = [g for g in groups if g in WRITE_OPS]
        if writes and not sandboxed:
            raise SetupError(f"写路径的测试组（{' '.join(writes)}）只在隔离容器里跑：加上 --sandbox-image")
        unknown = [g for g in groups if g not in allowed]
        if unknown or not groups:
            raise SetupError(f"测试组只能是 {' '.join(allowed)}，给的是：{args.groups!r}")
        if not args.op_timeout > 0:
            raise SetupError("--op-timeout 要是正数（秒）")
        sandbox = Sandbox(args.sandbox_image, Sandbox.source_root_of(cwd), label=args.sandbox_label) if sandboxed else None
        checker = Checker(command, cwd, deadline=args.op_timeout, migration_path=args.migration_path, groups=groups,
                          sandbox=sandbox)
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
        verdict, problems = judge(args.exit_code, stdout, expect_live=args.expect_live)
    print(json.dumps({"verdict": verdict, "problems": problems}, ensure_ascii=False))
    return {name: code for code, name in VERDICTS.items()}[verdict]


class _Once(argparse.Action):
    """只能给一次的选项：给两次是写错了，不悄悄取最后一个。"""

    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest) is not None:
            parser.error(f"{option_string} 只能给一次")
        setattr(namespace, self.dest, values)


def main(argv: list | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=f"{CONTRACT} 部署契约测试")
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="对一个被测命令跑契约测试（不给 --sandbox-image 时只在 GitHub 托管机上、只跑只读的组）")
    run.add_argument("--command", required=True, help="被测命令的路径（相对 --cwd，要有可执行位）")
    run.add_argument("--cwd", default=".", help="跑被测命令的工作目录")
    run.add_argument("--groups", default=None,
                     help=f"要跑的测试组，空格或逗号隔开（默认全部：{' '.join(SANDBOX_GROUPS)}；"
                          f"不给 --sandbox-image 时只有 {' '.join(GROUPS)}）")
    run.add_argument("--sandbox-image", default="",
                     help=f"隔离容器的镜像（用 .github/scripts/{SANDBOX_DOCKERFILE.name} 建）。给了就每次调用都在断网、"
                          "没有凭据的容器里跑，写路径的组也能跑")
    run.add_argument("--sandbox-label", default="",
                     help="给这次起的每个容器打的标签（key=value），调用方结束时按它清掉没删干净的容器")
    run.add_argument("--migration-path", default=DEFAULT_MIGRATION_PATH,
                     help="夹具仓里那个「带迁移的提交」新增的文件路径，要落在被测仓判迁移的规则里")
    run.add_argument("--op-timeout", type=float, default=DEFAULT_DEADLINE, help="每次调用的期限（秒）")
    run.add_argument("--summary", action="store_true", help="结果另写进 GITHUB_STEP_SUMMARY")
    run.set_defaults(func=_cmd_run)
    jud = sub.add_parser("judge", help="按契约判读一次调用的结果")
    jud.add_argument("--exit-code", type=int, required=True)
    jud.add_argument("--stdout-file", required=True)
    jud.add_argument(EXPECT_LIVE_FLAG, dest="expect_live", default=None, action=_Once,
                     help="调用被测命令时给 --expect-live 的值（批准时的线上 sha）；没带就不写，只能给一次")
    jud.set_defaults(func=_cmd_judge)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
