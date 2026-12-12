#!/usr/bin/env python3
"""PR 描述证据检查（md5labs 各仓共用，由 .github/workflows/pr-evidence.yml 调用）。

两个子命令：
  parse   从环境变量 PR_BODY 读 PR 描述，核「## 目标」和「## 验收清单」的格式：
          每条有编号、证据类型（spec / vm-run / prod-check / manual）、证据或未验原因；
          spec 条目的测试名写进 --ids-out（一行一个），给下一步去跑。
  verify  从 --junit-dir 或 --junit-tar 读 JUnit XML，核 --ids 里每个测试名都有通过的报告
          （失败、报错、跳过都不算；一条都没跑到也不算）。

只用标准库：调用方各仓的运行环境不同，不给它们加依赖。格式说明见同仓 .github/pull_request_template.md。
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import tarfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

KINDS = ("spec", "vm-run", "prod-check", "manual")
MIN_ITEMS, MAX_ITEMS, SUGGESTED_MIN = 1, 7, 3

_COMMENT = re.compile(r"<!--.*?-->", re.S)
_HEADING = re.compile(r"^##\s+(.+?)\s*$")
_ITEM = re.compile(r"^\s{0,3}(\d+)[.、)]\s+(.*\S)\s*$")
_KIND = re.compile(r"^\[([A-Za-z-]+)\]\s*(.*)$")
_SUB = re.compile(r"^\s*[-*]\s*(证据|未验原因)\s*[:：]\s*(.*?)\s*$")
_PLACEHOLDER = re.compile(r"<[^<>]*>")
_LINK = re.compile(r"https?://\S+")
# 测试名：文件路径 + 「::」 + 用例名（pytest 节点名的写法；Go 写成 包路径::TestX）。只许这些字符，
# 因为下一步会把它们不加引号地交给 shell 当参数（调用方关了通配符展开）。
_SPEC_ID = re.compile(r"[A-Za-z0-9_./-]+(?:::[A-Za-z0-9_.\[\]/-]+)+")
_SAFE_ID = re.compile(r"^[A-Za-z0-9_./\[\]:-]+$")
_STRIP = " \t" + chr(96)  # 去掉首尾空白和反引号


@dataclass
class Item:
    number: int
    kind: str
    behavior: str
    evidence: str = ""
    unverified: str = ""
    spec_ids: list[str] = field(default_factory=list)


@dataclass
class ParseResult:
    goal: str
    items: list[Item]
    errors: list[str]
    warnings: list[str]

    @property
    def spec_ids(self) -> list[str]:
        seen: list[str] = []
        for it in self.items:
            for i in it.spec_ids:
                if i not in seen:
                    seen.append(i)
        return seen


def _sections(body: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    current = None
    for line in body.splitlines():
        m = _HEADING.match(line)
        if m:
            current = m.group(1)
            out.setdefault(current, [])
            continue
        if current is not None:
            out[current].append(line)
    return out


def _clean(text: str) -> str:
    """去掉模板里的占位（<…>）后剩下的字；只剩占位等于没填。"""
    return _PLACEHOLDER.sub("", text).strip(_STRIP)


def parse_body(body: str | None) -> ParseResult:
    errors: list[str] = []
    warnings: list[str] = []
    body = _COMMENT.sub("", (body or "").replace("\r\n", "\n"))
    sec = _sections(body)

    goal_lines = [ln.strip() for ln in sec.get("目标", []) if ln.strip()]
    goal = _clean(" ".join(goal_lines))
    if "目标" not in sec:
        errors.append("PR 描述里没有「## 目标」一节（照 PR 模板写）。")
    elif not goal:
        errors.append("「## 目标」一节是空的：写一句做完以后用户能看到什么不同。")

    if "验收清单" not in sec:
        errors.append("PR 描述里没有「## 验收清单」一节（照 PR 模板写）。")
        return ParseResult(goal, [], errors, warnings)

    items: list[Item] = []
    cur: Item | None = None
    for line in sec["验收清单"]:
        m = _ITEM.match(line)
        if m:
            num, rest = int(m.group(1)), m.group(2)
            km = _KIND.match(rest)
            if not km or km.group(1) not in KINDS:
                errors.append(
                    f"第 {num} 条没写证据类型，或类型不认识：要以 [spec] / [vm-run] / [prod-check] / [manual] 开头。"
                )
                cur = Item(num, "?", rest)
            else:
                cur = Item(num, km.group(1), km.group(2).strip())
                if not _clean(cur.behavior):
                    errors.append(f"第 {num} 条没写用户能看到的行为。")
            items.append(cur)
            continue
        s = _SUB.match(line)
        if s and cur is not None:
            if s.group(1) == "证据":
                cur.evidence = (cur.evidence + " " + s.group(2)).strip()
            else:
                cur.unverified = (cur.unverified + " " + s.group(2)).strip()

    if not items:
        errors.append("「## 验收清单」里一条都没有（格式：1. [spec] 用户能看到的行为，下一行「- 证据：…」）。")
    for want, it in enumerate(items, start=1):
        if it.number != want:
            errors.append(f"编号要从 1 连续往下排：第 {want} 条写成了 {it.number}。")
            break
    if len(items) > MAX_ITEMS:
        errors.append(f"验收清单有 {len(items)} 条，最多 {MAX_ITEMS} 条：拆成几个 PR，或把同一行为的几条并起来。")
    elif MIN_ITEMS <= len(items) < SUGGESTED_MIN:
        warnings.append(f"验收清单只有 {len(items)} 条（建议 3–7 条）；小修可以少，但每条都要有证据。")

    for it in items:
        if it.kind == "?":
            continue
        ev = _clean(it.evidence)
        why = _clean(it.unverified)
        n = it.number
        if it.kind == "spec":
            it.spec_ids = [i for i in _SPEC_ID.findall(ev) if _SAFE_ID.match(i)]
            if why and not it.spec_ids:
                errors.append(f"第 {n} 条是 [spec]，不能用「未验原因」代替：写不成用例就改成别的证据类型并说明。")
            elif not it.spec_ids:
                errors.append(
                    f"第 {n} 条是 [spec]，证据里要写测试名（文件路径::用例名，"
                    "如 tests/billing/test_wallet.py::test_ac1_topup_credits_once）。"
                )
        elif it.kind == "vm-run":
            if not _LINK.search(ev) and not why:
                errors.append(f"第 {n} 条是 [vm-run]，证据要贴录屏或运行记录的链接；没验要写「未验原因」。")
        elif not ev and not why:
            label = "上线后怎么核（核什么、看哪里）" if it.kind == "prod-check" else "谁、在哪、怎么验的"
            errors.append(f"第 {n} 条是 [{it.kind}]，证据要写{label}；没验要写「未验原因」。")

    return ParseResult(goal, items, errors, warnings)


# ---------- verify ----------


@dataclass
class Case:
    classname: str
    name: str
    file: str
    outcome: str  # passed / failed / error / skipped


def _read_cases(source: Path | BinaryIO) -> list[Case]:
    try:
        root = ET.parse(source).getroot()
    except ET.ParseError as e:
        raise SystemExit(f"读不了 JUnit XML：{e}") from e
    cases = []
    for tc in root.iter("testcase"):
        outcome = "passed"
        for tag in ("failure", "error", "skipped"):
            if tc.find(tag) is not None:
                outcome = {"failure": "failed"}.get(tag, tag)
                break
        cases.append(Case(tc.get("classname", ""), tc.get("name", ""), tc.get("file", ""), outcome))
    return cases


def load_cases(junit_dir: Path) -> list[Case]:
    return [case for path in sorted(junit_dir.rglob("*.xml")) for case in _read_cases(path)]


def load_archive_cases(stream: BinaryIO) -> list[Case]:
    limit = 32 * 1024 * 1024
    data = stream.read(limit + 1)
    if len(data) > limit:
        raise SystemExit("JUnit 报告归档超过 32 MiB。")
    cases: list[Case] = []
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
            for entry in archive:
                if not entry.name.endswith(".xml"):
                    continue
                if entry.type not in (tarfile.REGTYPE, tarfile.AREGTYPE) or entry.issparse():
                    raise SystemExit("JUnit XML 必须是归档内的普通文件。")
                with archive.extractfile(entry) as report:
                    cases.extend(_read_cases(report))
    except (tarfile.TarError, OSError) as e:
        raise SystemExit("读不了 JUnit 报告归档。") from e
    return cases


def _id_matches(spec_id: str, case: Case) -> bool:
    parts = spec_id.split("::")
    path, rest = parts[0], parts[1:]
    leaf = rest[-1] if rest else ""
    middle = rest[:-1]
    if path.endswith(".py"):
        # pytest：tests/a/test_x.py::TestC::test_m 在 JUnit 里是 classname=tests.a.test_x.TestC、name=test_m
        expected = ".".join([path[:-3].replace("/", "."), *middle])
        cls_ok = case.classname == expected
    else:
        # 其它（如 Go 用 gotestsum 出的 JUnit：classname 是包路径）：包路径结尾对得上即可
        p = path.removeprefix("./")
        cls_ok = case.classname == p or case.classname.endswith("/" + p) or (bool(case.file) and case.file.endswith(p))
    if not cls_ok:
        return False
    # 参数化（test_x[a]）、子测试（TestX/sub）都算在同一个用例名下
    return case.name == leaf or case.name.startswith(leaf + "[") or case.name.startswith(leaf + "/")


@dataclass
class VerifyResult:
    errors: list[str]
    rows: list[tuple[str, int, int]]  # 测试名、通过数、共跑数


def verify(spec_ids: list[str], cases: list[Case]) -> VerifyResult:
    errors: list[str] = []
    rows = []
    for sid in spec_ids:
        hit = [c for c in cases if _id_matches(sid, c)]
        passed = sum(c.outcome == "passed" for c in hit)
        rows.append((sid, passed, len(hit)))
        if not hit:
            errors.append(f"{sid}：这次没跑到（名字写错、文件没提交，或调用方的 spec-command 没收这个测试）。")
            continue
        bad = [f"{c.name}={c.outcome}" for c in hit if c.outcome != "passed"]
        if bad:
            errors.append(f"{sid}：没全过（{', '.join(bad)}）。跳过也不算过。")
    return VerifyResult(errors, rows)


# ---------- CLI ----------


def _summary(lines: list[str]) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")


def _report(errors: list[str], warnings: list[str]) -> None:
    for level, messages in (("warning", warnings), ("error", errors)):
        for message in messages:
            escaped = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
            print(f"::{level}::{escaped}")


def cmd_parse(args: argparse.Namespace) -> int:
    res = parse_body(os.environ.get("PR_BODY", ""))
    lines = ["## 验收清单检查", "", f"目标：{res.goal or '（没写）'}", "", "| # | 类型 | 行为 | 证据 |", "|---|---|---|---|"]
    for it in res.items:
        ev = it.evidence or (f"未验：{it.unverified}" if it.unverified else "（无）")
        lines.append(f"| {it.number} | {it.kind} | {it.behavior} | {ev} |")
    lines += [""] + [f"- 错误：{e}" for e in res.errors] + [f"- 提示：{w}" for w in res.warnings]
    _summary(lines)
    _report(res.errors, res.warnings)
    ids = res.spec_ids
    if args.ids_out:
        Path(args.ids_out).write_text("".join(i + "\n" for i in ids), encoding="utf-8")
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as f:
            f.write(f"has_spec={'true' if ids else 'false'}\n")
    if args.json:
        print(json.dumps({"goal": res.goal, "spec_ids": ids, "errors": res.errors}, ensure_ascii=False))
    print(f"共 {len(res.items)} 条，spec 测试 {len(ids)} 个，错误 {len(res.errors)} 个。")
    return 1 if res.errors else 0


def cmd_verify(args: argparse.Namespace) -> int:
    ids = [ln.strip() for ln in Path(args.ids).read_text(encoding="utf-8").splitlines() if ln.strip()]
    cases = load_archive_cases(sys.stdin.buffer) if args.junit_tar else load_cases(Path(args.junit_dir))
    res = verify(ids, cases)
    lines = ["## spec 测试核对", "", "| 测试名 | 通过 / 跑了 |", "|---|---|"]
    lines += [f"| {sid} | {p} / {n} |" for sid, p, n in res.rows]
    lines += [""] + [f"- 错误：{e}" for e in res.errors]
    _summary(lines)
    _report(res.errors, [])
    print(f"spec 测试 {len(ids)} 个，JUnit 里共 {len(cases)} 个用例，错误 {len(res.errors)} 个。")
    return 1 if res.errors else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("parse")
    p.add_argument("--ids-out")
    p.add_argument("--github-output")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_parse)
    v = sub.add_parser("verify")
    v.add_argument("--ids", required=True)
    junit = v.add_mutually_exclusive_group(required=True)
    junit.add_argument("--junit-dir")
    junit.add_argument("--junit-tar", action="store_true", help="从标准输入读容器导出的 tar")
    v.set_defaults(func=cmd_verify)
    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
