#!/usr/bin/env python3
"""各 Captain 每日汇总开头的三个数（组织规则「写代码与 CI」里的「速度」一条，12-18 定）。只读，只用标准库加 gh api。

用法（在仓根）：
  keybox run CAPY_API_KEY -- python3 scripts/speed_metrics.py --repo md5labs/<仓> --label <Capy 仓库标签>
  参数：--days 7  --exclude-pr 12,34（要等用户的高风险 PR）  --json  --now 2026-12-18T02:00:00Z（测试用）

口径：
  1. ready→合并：窗口内合并进默认分支的 PR，起点是合并前最后一次 ready_for_review 事件，没有就用 PR 创建时间，
     终点 merged_at，取中位数（偶数个取中间两个的平均）。Dependabot 和上游同步照算，JSON 里分开计数。
  2. CI 推送→gate：窗口内创建、带名叫 gate 的 job 的 pull_request run，起点 run 的 created_at，终点 gate 的
     completed_at（含排队；重跑过的 run 取第 1 次 attempt，即推送到第一次 gate 出结果）。剔掉：run（重跑过的看第 1 次
     attempt）结论 cancelled 或在 now 之前没跑完、run 创建时 PR 是 draft、gate 结论 cancelled、gate 没出结果
     （没完成、skipped 或晚于 now）。
     逐 run 判定。取 p50 / p90（最近秩法，见 percentile）。
  3. 昨日开单 / 关单：北京时间前一天 00:00–24:00，带 --label 标签的 Capy issue 新建数，和那天从非关闭状态进入
     Done / Canceled 的单数（按 issue 时间线，之后重开的照算）。没有 CAPY_API_KEY 时这一项是「不可用」，其余照常，退出码 0。

只读：gh 只用「gh api <路径>」（默认 GET，不带 -X / -f / -F），Capy API 只发 GET。
分页读到上限还没完、或 Actions 查询一秒内超过 1000 条时报错退出 1，不输出残缺的数；Capy 那一项翻页到上限时标「不可用」。
PR 的 draft / ready 历史从仓级 issues/events 一次分页拉到窗口再往前一个窗口；更早创建的 PR 才单独拉 timeline。
gh 调用数：1（仓）+ PR 列表页 + run 列表页 + 事件页 + 早于事件覆盖的 PR 各 1 + 每个要算的提交 1（check-runs）
+ 每个重跑过的 run 2（attempts/1 和它的 jobs）。样本多的仓一次一百多次调用。"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import statistics
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

CAPY_API = "https://api.capy.ai/api/v1"
CST = timezone(timedelta(hours=8))
PER_PAGE = 100
MAX_PAGES = 100
CAPY_MAX_PAGES = 50
RUNS_QUERY_CAP = 1000
DRAFT_EVENTS = ("ready_for_review", "convert_to_draft")
UPSTREAM_BRANCH = re.compile(r"(?i)(^|/)(upstream|upstream-sync|sync-upstream)([-/_.]|$)")
UPSTREAM_TITLE = re.compile(r"(?i)^\s*(\w+(\([^)]*\))?:\s*)?(merge|sync)\b.*\bupstream\b")


class GhError(Exception):
    pass


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def fmt_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def percentile(values, p):
    """最近秩法（nearest-rank）：升序排好，取第 ceil(p/100 × n) 个（从 1 数）；没有样本返回 None。
    样本少也照算（n=1 时 p50 = p90 = 那一个），所以输出一定带 n。"""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(1, math.ceil(p / 100 * len(ordered))) - 1]


class GitHub:
    def __init__(self, repo: str):
        self.repo = repo
        self.calls = 0

    def get(self, path: str):
        self.calls += 1
        proc = subprocess.run(["gh", "api", path], capture_output=True, text=True, timeout=120)
        if proc.returncode != 0:
            raise GhError(f"gh api {path} 失败：{(proc.stderr or '').strip()[:300]}")
        return json.loads(proc.stdout)

    def pages(self, path: str, key: str | None = None, strict: bool = True):
        """逐页读到不满一页为止。翻到 MAX_PAGES 还满页：strict 时报错（宁可不出数也不出残缺的数），
        否则就停在那里（只用于调用方自己能处理「没读完」的地方）。"""
        sep = "&" if "?" in path else "?"
        for page in range(1, MAX_PAGES + 1):
            data = self.get(f"{path}{sep}per_page={PER_PAGE}&page={page}")
            items = data[key] if key else data
            yield from items
            if len(items) < PER_PAGE:
                return
        if strict:
            raise GhError(f"gh api {path} 翻到 {MAX_PAGES} 页上限还没读完，数会不完整，不输出")


def pr_kind(pr) -> str:
    if (pr.get("user") or {}).get("login") == "dependabot[bot]":
        return "dependabot"
    if UPSTREAM_BRANCH.search(pr["head"]["ref"]) or UPSTREAM_TITLE.search(pr.get("title") or ""):
        return "upstream_sync"
    return "normal"


class Repo:
    """仓的 PR 列表和 draft / ready 历史，两个 GitHub 口径共用。"""

    def __init__(self, gh: GitHub, start: datetime, now: datetime, horizon: datetime):
        self.gh = gh
        base = f"repos/{gh.repo}"
        self.default_branch = gh.get(base)["default_branch"]
        self.pulls = {}
        for pr in gh.pages(f"{base}/pulls?state=all&sort=updated&direction=desc"):
            if parse_time(pr["updated_at"]) < start:
                break
            self.pulls[pr["number"]] = pr
        self.events: dict[int, list] = {}
        self.covered_since = now
        for ev in gh.pages(f"{base}/issues/events", strict=False):
            at = parse_time(ev["created_at"])
            self.covered_since = min(self.covered_since, at)
            if at < horizon:
                break
            if ev.get("event") in DRAFT_EVENTS and ev.get("issue"):
                self.events.setdefault(ev["issue"]["number"], []).append((at, ev["event"]))
        self.timelines: dict[int, list] = {}

    def pr(self, number: int):
        if number not in self.pulls:
            self.pulls[number] = self.gh.get(f"repos/{self.gh.repo}/pulls/{number}")
        return self.pulls[number]

    def draft_history(self, pr) -> list:
        """这个 PR 全部的 (时间, ready_for_review|convert_to_draft)，按时间升序。"""
        n = pr["number"]
        if parse_time(pr["created_at"]) >= self.covered_since:
            return sorted(self.events.get(n, []))
        if n not in self.timelines:
            self.timelines[n] = sorted(
                (parse_time(e["created_at"]), e["event"])
                for e in self.gh.pages(f"repos/{self.gh.repo}/issues/{n}/timeline")
                if e.get("event") in DRAFT_EVENTS and e.get("created_at")
            )
        return self.timelines[n]

    def last_ready(self, pr, at: datetime):
        ready = [t for t, kind in self.draft_history(pr) if kind == "ready_for_review" and t <= at]
        return max(ready) if ready else None

    def is_draft_at(self, pr, at: datetime) -> bool:
        history = self.draft_history(pr)
        before = [kind for t, kind in history if t <= at]
        if before:
            return before[-1] == "convert_to_draft"
        if history:
            return history[0][1] == "ready_for_review"
        return bool(pr.get("draft"))

    def pr_for_run(self, run):
        for ref in run.get("pull_requests") or []:
            return self.pr(ref["number"])
        created = parse_time(run["created_at"])
        candidates = [
            pr for pr in self.pulls.values()
            if pr["head"]["ref"] == run.get("head_branch")
            and parse_time(pr["created_at"]) <= created
            and (not pr.get("closed_at") or created <= parse_time(pr["closed_at"]))
        ]
        return max(candidates, key=lambda pr: pr["created_at"]) if candidates else None


def ready_to_merge(repo: Repo, start: datetime, now: datetime, exclude: set[int]):
    samples, excluded = [], []
    for pr in repo.pulls.values():
        if not pr.get("merged_at") or pr["base"]["ref"] != repo.default_branch:
            continue
        merged = parse_time(pr["merged_at"])
        if not start <= merged <= now:
            continue
        if pr["number"] in exclude:
            excluded.append(pr["number"])
            continue
        ready = repo.last_ready(pr, merged)
        begin = ready or parse_time(pr["created_at"])
        samples.append({
            "number": pr["number"],
            "kind": pr_kind(pr),
            "start": fmt_time(begin),
            "start_source": "ready_for_review" if ready else "created",
            "merged_at": fmt_time(merged),
            "hours": round((merged - begin).total_seconds() / 3600, 2),
        })
    samples.sort(key=lambda s: s["merged_at"])
    hours = [s["hours"] for s in samples]
    by_kind = {k: sum(1 for s in samples if s["kind"] == k) for k in ("normal", "dependabot", "upstream_sync")}
    return {
        "n": len(samples),
        "median_hours": round(statistics.median(hours), 2) if hours else None,
        "by_kind": by_kind,
        "excluded_prs": sorted(excluded),
        "samples": samples,
    }


def fetch_runs(gh: GitHub, start: datetime, end: datetime) -> list:
    """窗口内的 pull_request run（不带 status 过滤，没跑完的按 gate 没出结果处理）。
    带 created 过滤的查询 GitHub 只给前 1000 条：第一页的 total_count 超过就把时间段对半拆开再查。"""
    runs, ranges = {}, [(start, end)]
    while ranges:
        a, b = ranges.pop()
        created = urllib.parse.quote(f"{fmt_time(a)}..{fmt_time(b)}", safe=":")
        path = f"repos/{gh.repo}/actions/runs?event=pull_request&created={created}"
        first = gh.get(f"{path}&per_page={PER_PAGE}&page=1")
        if first["total_count"] > RUNS_QUERY_CAP:
            if b - a <= timedelta(seconds=1):
                raise GhError(f"gh api {path} 一秒内的 run 超过 {RUNS_QUERY_CAP} 条，没法拆开查")
            mid = (a + (b - a) / 2).replace(microsecond=0)
            ranges += [(a, mid), (mid + timedelta(seconds=1), b)]
            continue
        items, page = first["workflow_runs"], 1
        while True:
            for r in items:
                runs[r["id"]] = r
            if len(items) < PER_PAGE:
                break
            page += 1
            if page > MAX_PAGES:
                raise GhError(f"gh api {path} 翻到 {MAX_PAGES} 页上限还没读完，数会不完整，不输出")
            items = gh.get(f"{path}&per_page={PER_PAGE}&page={page}")["workflow_runs"]
    return [r for r in runs.values() if start <= parse_time(r["created_at"]) <= end]


def attempt_verdict(attempt, now: datetime):
    """第 1 次 attempt 要在 now 之前跑完、且没被取消；不符合时返回剔除类别。"""
    if attempt.get("conclusion") == "cancelled":
        return "run_cancelled"
    if attempt.get("status") != "completed" or parse_time(attempt["updated_at"]) > now:
        return "run_incomplete"
    return None


def ci_to_gate(repo: Repo, start: datetime, now: datetime):
    """逐 run 判定，不按 workflow 推断。没重跑过的 run：按提交拉一次名叫 gate 的 check run（同一提交上的
    几个 run 共用这一次调用），用 check_suite_id 对到这个 run。重跑过的 run：口径是推送到第一次 gate 出结果，
    取消与否和 gate 都看第 1 次 attempt（attempts/1 和 attempts/1/jobs）。口径是跑完的 CI：第 1 次 attempt 要在 now
    之前跑完（status completed、updated_at 不晚于 now），耗时仍只算到 gate 完成；gate 完成时间晚于 now 的算没出结果。"""
    gh = repo.gh
    runs = sorted(fetch_runs(gh, start, now), key=lambda r: r["created_at"], reverse=True)
    skipped = {k: [] for k in ("run_cancelled", "run_incomplete", "no_pr", "draft", "no_gate", "gate_cancelled", "gate_pending")}
    gate_checks: dict[str, list] = {}
    samples = []
    for run in runs:
        created = parse_time(run["created_at"])
        rerun = run.get("run_attempt", 1) > 1
        if not rerun:
            verdict = attempt_verdict(run, now)
            if verdict:
                skipped[verdict].append(run["id"])
                continue
        pr = repo.pr_for_run(run)
        if pr is None:
            skipped["no_pr"].append(run["id"])
            continue
        if repo.is_draft_at(pr, created):
            skipped["draft"].append(run["id"])
            continue
        if rerun:
            base = f"repos/{gh.repo}/actions/runs/{run['id']}/attempts/1"
            verdict = attempt_verdict(gh.get(base), now)
            if verdict:
                skipped[verdict].append(run["id"])
                continue
            gates = [j for j in gh.pages(f"{base}/jobs", "jobs") if j.get("name") == "gate"]
        else:
            sha = run["head_sha"]
            if sha not in gate_checks:
                gate_checks[sha] = list(gh.pages(
                    f"repos/{gh.repo}/commits/{sha}/check-runs?check_name=gate&filter=all", "check_runs"))
            gates = [c for c in gate_checks[sha]
                     if c.get("name") == "gate" and (c.get("check_suite") or {}).get("id") == run.get("check_suite_id")]
        if not gates:
            skipped["no_gate"].append(run["id"])
            continue
        if any(g.get("conclusion") == "cancelled" for g in gates):
            skipped["gate_cancelled"].append(run["id"])
            continue
        if any(not g.get("completed_at") or g.get("conclusion") in (None, "skipped")
               or parse_time(g["completed_at"]) > now for g in gates):
            skipped["gate_pending"].append(run["id"])
            continue
        last = max(gates, key=lambda g: g["completed_at"])
        done = parse_time(last["completed_at"])
        samples.append({
            "run_id": run["id"],
            "pr": pr["number"],
            "workflow": run.get("name"),
            "run_attempt": run.get("run_attempt", 1),
            "created_at": fmt_time(created),
            "gate_completed_at": fmt_time(done),
            "gate_conclusion": last.get("conclusion"),
            "minutes": round((done - created).total_seconds() / 60, 1),
        })
    minutes = [s["minutes"] for s in samples]
    return {
        "n": len(samples),
        "p50_minutes": percentile(minutes, 50),
        "p90_minutes": percentile(minutes, 90),
        "skipped": {k: sorted(v) for k, v in skipped.items()},
        "samples": samples,
    }


class CapyLimit(Exception):
    pass


def capy_get(path: str, params, key: str):
    url = CAPY_API + path + ("?" + urllib.parse.urlencode(params) if params else "")
    req = urllib.request.Request(url, method="GET", headers={
        "Authorization": f"Bearer {key}", "Accept": "application/json", "User-Agent": "md5labs-speed-metrics"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def capy_pages(path: str, params, key: str, stop=None):
    """按 cursor 翻页；stop(page) 为真就提前停。翻到 CAPY_MAX_PAGES 还没完就报 CapyLimit。"""
    cursor = None
    for _ in range(CAPY_MAX_PAGES):
        page = capy_get(path, params + ([("cursor", cursor)] if cursor else []), key)
        yield from page["items"]
        cursor = page.get("cursor")
        if not cursor or not page["items"] or (stop and stop(page)):
            return
    raise CapyLimit(f"{path} 翻到 {CAPY_MAX_PAGES} 页上限还没读完")


def issue_counts(label: str, now: datetime):
    """开单：createdAt 落在北京时间昨天。关单：昨天有「非关闭状态 → 关闭状态（Done / Canceled）」的
    state_changed 事件，按单去重；之后又重开的照算，Done ↔ Canceled 互换不算新关单，子单的事件不算本单。
    只给可能有这种事件的单拉时间线：昨天起更新过、昨天结束前创建、且不是在昨天之前就关掉的。"""
    today = now.astimezone(CST).replace(hour=0, minute=0, second=0, microsecond=0)
    day_start, day_end = today - timedelta(days=1), today
    result = {"label": label, "day": day_start.date().isoformat(), "available": False}
    key = os.environ.get("CAPY_API_KEY")
    if not key:
        return {**result, "reason": "没有 CAPY_API_KEY"}
    try:
        label_id = next((l["id"] for l in capy_pages("/issue-labels", [], key) if l["name"].lower() == label.lower()), None)
        if label_id is None:
            return {**result, "reason": f"Capy 没有标签 {label}"}
        closed_states = {s["name"] for s in capy_get("/issue-states", [], key)["items"] if s.get("type") == "closed"}
        params = [("labelIds", label_id), ("status", "all"), ("order", "updated"), ("direction", "desc"), ("limit", "200")]
        stop = lambda page: parse_time(page["items"][-1]["updatedAt"]) < day_start  # noqa: E731
        opened, closed = [], []
        for issue in list(capy_pages("/issues", params, key, stop)):
            created = parse_time(issue["createdAt"])
            if day_start <= created < day_end:
                opened.append(issue["code"])
            if parse_time(issue["updatedAt"]) < day_start or created >= day_end:
                continue
            if issue["state"].get("type") == "closed" and issue.get("closedAt") and parse_time(issue["closedAt"]) < day_start:
                continue
            events = capy_get(f"/issues/{urllib.parse.quote(issue['code'])}/timeline", [], key)["items"]
            if any(e.get("issueCode") is None and e.get("kind") in ("state_changed", "status_changed")
                   and e.get("to") in closed_states and e.get("from") not in closed_states
                   and day_start <= parse_time(e["createdAt"]) < day_end for e in events):
                closed.append(issue["code"])
    except CapyLimit as exc:
        return {**result, "reason": f"{exc}，数不完整"}
    except urllib.error.HTTPError as exc:
        return {**result, "reason": f"Capy API HTTP {exc.code}"}
    except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError) as exc:
        return {**result, "reason": f"Capy API 出错：{type(exc).__name__}"}
    return {**result, "available": True, "opened": len(opened), "closed": len(closed),
            "opened_codes": sorted(opened), "closed_codes": sorted(closed)}


def fmt_hours(hours) -> str:
    return "—" if hours is None else f"{hours:.1f}h"


def fmt_minutes(minutes) -> str:
    return "—" if minutes is None else f"{round(minutes)}m"


def summary_line(days: int, merge, ci, issues) -> str:
    parts = [
        f"ready→合并中位数 {fmt_hours(merge['median_hours'])}（n={merge['n']}）",
        f"CI 推送→gate p50 {fmt_minutes(ci['p50_minutes'])} / p90 {fmt_minutes(ci['p90_minutes'])}（n={ci['n']}）",
    ]
    if issues is not None:
        if issues["available"]:
            parts.append(f"昨日开单 {issues['opened']} / 关单 {issues['closed']}")
        else:
            parts.append(f"昨日开单 / 关单 不可用（{issues['reason']}）")
    return f"近 {days} 天：" + "· ".join(parts)


def pr_numbers(value: str) -> set[int]:
    try:
        return {int(x) for x in value.replace("#", "").split(",") if x.strip()}
    except ValueError:
        raise argparse.ArgumentTypeError(f"--exclude-pr 要写成 12,34：{value!r}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="算速度指标（只读）：ready→合并中位数、CI 推送→gate p50/p90、昨日开单/关单")
    parser.add_argument("--repo", required=True, help="md5labs/<仓>")
    parser.add_argument("--label", help="Capy 仓库标签；不给就不算开单 / 关单")
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--exclude-pr", type=pr_numbers, default=set(), help="不算进 ready→合并的 PR 号，逗号分隔")
    parser.add_argument("--json", action="store_true", help="输出 JSON（含每条样本）")
    parser.add_argument("--now", type=parse_time, default=None, help="固定当前时间（ISO 8601，测试用）")
    args = parser.parse_args(argv)
    if args.days < 1:
        parser.error("--days 至少 1")
    now = args.now or datetime.now(timezone.utc)
    start = now - timedelta(days=args.days)
    gh = GitHub(args.repo)
    try:
        repo = Repo(gh, start, now, start - timedelta(days=args.days))
        merge = ready_to_merge(repo, start, now, args.exclude_pr)
        ci = ci_to_gate(repo, start, now)
    except (GhError, subprocess.TimeoutExpired, ValueError, KeyError) as exc:
        print(f"speed_metrics: {exc}", file=sys.stderr)
        return 1
    issues = issue_counts(args.label, now) if args.label else None
    line = summary_line(args.days, merge, ci, issues)
    if args.json:
        print(json.dumps({
            "repo": args.repo,
            "window": {"days": args.days, "start": fmt_time(start), "end": fmt_time(now)},
            "line": line,
            "ready_to_merge": merge,
            "ci_to_gate": ci,
            "issues": issues,
            "gh_calls": gh.calls,
        }, ensure_ascii=False, indent=2))
    else:
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
