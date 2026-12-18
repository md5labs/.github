#!/usr/bin/env python3
"""deploy/v1 部署契约的契约测试（deploy-contract.yml 的判断逻辑）。契约全文见 docs/deploy-v1.md。只用标准库。

  run    给一个被测命令的路径，在假生产目录和夹具 git 仓上把它的只读子命令（status、plan）跑一遍，逐条核契约。
         退出码：0 全部符合；1 有不符合的；2 用法或准备出错（不在托管机上、命令不存在、测试组写错等）。
  judge  调用方判读：给一次调用的退出码和 stdout，判成 ok / refused / failed / unknown / usage。认不出的一律 unknown。
         五个子命令的输出都判，纯解析，不执行任何东西。

run 只发 status 和 plan：被测命令的 deploy、verify、has_migrations 一次都不执行（执行被测命令的只有一处，那里写死了这一条）。
写路径的契约测试另做，放在断网、无凭据的容器里跑（LES-157）。此外还有三层防护：
  1. 只在 GitHub 托管机上跑（用完即弃、没有生产凭据）。不是托管机就拒跑，一条命令都不发。
  2. 先握手：什么生产入口都不给时 status 必须拒绝运行（主机和凭据没有写死）；再让 status 读回假生产里一次性的随机 sha
     和随机的锁持有人（它读的确实是假生产）。握手不过就停，后面的命令一条都不发。
  3. 跑被测命令时 HOME 换成空的临时目录，环境变量只留 PATH、语言、TMPDIR 和下面四个。
夹具仓每次运行随机造：所有 sha、默认分支名都只存在于这一次的夹具仓里，任何真实仓库里都没有。

被测命令通过环境变量拿到假生产和夹具仓（接口见 docs/deploy-v1.md「契约测试」一节）：
  DEPLOY_CONTRACT_PROD        假生产目录。live_sha 文件是线上版本，lock 文件存在就是锁被占着，record 文件是最近一条部署记录。
  DEPLOY_CONTRACT_REPO        夹具 git 仓（origin 是本地 bare 仓；默认分支名每次随机，看 origin/HEAD，不叫 main）。
  DEPLOY_CONTRACT_FAULT       出错注入：read_fail、timeout。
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
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

CONTRACT = "deploy/v1"
OPS = ("status", "plan", "deploy", "verify", "has_migrations")
RUN_OPS = ("status", "plan")  # 契约测试只发这两个只读子命令；judge 五个都判
GROUPS = RUN_OPS + ("usage", "expect_live")
EXPECT_LIVE_FLAG = "--expect-live"  # plan、deploy 可带：批准时的线上 sha（LES-202）
EXPECT_LIVE_OPS = ("plan", "deploy")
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
    obj: dict | None = None  # 形状合规的输出；读不出来或形状不对时是 None
    raw: dict | None = None  # 最后一行解析出来的原样
    explained: bool = False  # 退出码的问题已经由每次调用都核的那几条报过了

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
    """把被测命令的只读子命令（status、plan）在假生产上跑一遍。run() 之后 failures 是不符合契约的地方，
    scenarios 是跑过的场景名，calls 是每次调用的结果。

    只发 RUN_OPS 里的子命令：deploy、verify、has_migrations 一次都不执行，执行被测命令的只有 _call 一处，那里写死了这一条。
    不在 GitHub 托管机上时 run() 直接抛 SetupError，一条命令都不发。"""

    def __init__(self, command: Path, cwd: Path, *, deadline: float = DEFAULT_DEADLINE,
                 migration_path: str = DEFAULT_MIGRATION_PATH, groups=GROUPS, fixture: Fixture | None = None) -> None:
        self.command = Path(command)
        self.cwd = Path(cwd)
        self.deadline = float(deadline)
        self.migration_path = migration_path
        self.groups = tuple(groups)
        self._fixture = fixture
        self.fx = fixture
        self.failures: list = []
        self.scenarios: list = []
        self.calls: list = []
        self._deadline_hits = 0
        self._count = 0

    def run(self) -> list:
        require_hosted_runner()
        if not self.groups or [g for g in self.groups if g not in GROUPS]:
            raise SetupError(f"测试组只能是 {' '.join(GROUPS)}，给的是：{' '.join(self.groups)!r}")
        self.failures, self.scenarios, self.calls = [], [], []
        self._deadline_hits, self._count = 0, 0
        with tempfile.TemporaryDirectory(prefix="deploy-contract-") as tmp:
            self._tmp = Path(tmp)
            self._home = self._tmp / "home"
            self._home.mkdir()
            self.fx = self._fixture or Fixture(self._tmp / "fixture", self.migration_path)
            try:
                self._handshake()
                for group in GROUPS:
                    if group in self.groups:
                        getattr(self, "_group_" + group)()
            except _Aborted:
                pass
        return self.failures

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

    def _call(self, scenario: str, args: list, *, live=None, lock=None, record=None, fault: str | None = None,
              bare: bool = False) -> Call:
        """在一份新的假生产上跑一次被测命令，等它结束（到期限就连同子进程一起杀），并核每次调用都要满足的那几条。
        live / lock / record 可以给 bytes 写成乱码，live=ABSENT 是不建 live_sha 文件；bare 是什么生产入口都不给。
        这是唯一起被测命令的地方：第一个参数不是 status / plan 的，一律不发。"""
        if not args or args[0] not in RUN_OPS:
            raise AssertionError(f"契约测试只发 {' / '.join(RUN_OPS)}，不发：{' '.join(args) or '不带子命令的调用'}")
        if self._deadline_hits >= MAX_DEADLINE_HITS:
            self._fail("deadline", scenario, f"已经超时 {MAX_DEADLINE_HITS} 次，后面的场景不跑了")
            raise _Aborted
        self.scenarios.append(scenario)
        prod = None if bare else self._new_prod(self.fx.L if live is None else live, lock, record)
        before = {} if prod is None else snapshot(prod)
        self._count += 1
        out_path, err_path = self._tmp / f"out-{self._count}", self._tmp / f"err-{self._count}"
        call = Call(scenario, list(args), prod)
        self.calls.append(call)
        try:
            with open(out_path, "wb") as out, open(err_path, "wb") as err:
                proc = subprocess.Popen([str(self.command), *args], cwd=self.cwd, env=self._env(prod, fault),
                                        stdin=subprocess.DEVNULL, stdout=out, stderr=err, start_new_session=True)
        except OSError as e:
            call.stderr = f"起不来：{e}".encode()
        else:
            try:
                call.exit_code = proc.wait(timeout=self.deadline)
            except subprocess.TimeoutExpired:
                call.timed_out = True
                _kill_group(proc.pid)
                proc.wait()
            call.stdout, call.stderr = out_path.read_bytes(), err_path.read_bytes()
        call.changed = prod is not None and snapshot(prod) != before
        self._universal(call)
        return call

    def _universal(self, call: Call) -> None:
        s, op = call.scenario, call.args[0]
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
                    problems = problems or op_problems(call.obj, call.exit_code, expect_live_of(call.args))
                    for rule, message in problems:
                        self._fail(rule, s, message)
                    if call.obj["op"] != op and not (call.obj["op"] is None and call.exit_code == EXIT_USAGE):
                        self._fail("fields", s, f"op 应为 {_js(op)}，实际 {_js(call.obj['op'])}")
        if call.changed:
            self._fail("untouched", s, f"{op} 是只读的，但假生产被改了")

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
        for label, args in cases:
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
    jud.add_argument(EXPECT_LIVE_FLAG, dest="expect_live", default=None, action=_Once,
                     help="调用被测命令时给 --expect-live 的值（批准时的线上 sha）；没带就不写，只能给一次")
    jud.set_defaults(func=_cmd_judge)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
