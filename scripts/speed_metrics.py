#!/usr/bin/env python3
"""各 Captain 每日汇总开头的三个数（组织规则「写代码与 CI」里的「速度」一条，12-18 定）。只读，只用标准库加 gh api。

用法（在仓根）：
  keybox run CAPY_API_KEY -- python3 scripts/speed_metrics.py --repo md5labs/<仓> --label <Capy 仓库标签>
  参数：--days 7  --exclude-pr 12,34（要等用户的高风险 PR）  --json  --now 2026-12-18T02:00:00Z（测试用）

口径：
  1. ready→合并：窗口内合并进默认分支的 PR，起点是合并前最后一次 ready_for_review 事件，没有就用 PR 创建时间，
     终点 merged_at，取中位数（偶数个取中间两个的平均）。Dependabot 和上游同步照算，JSON 里分开计数。
  2. CI 推送→gate：窗口内创建、已跑完、带名叫 gate 的 job 的 pull_request run，起点 run 的 created_at，
     终点 gate 的 completed_at（含排队；重跑的 run 取最新一次尝试的 gate）。剔掉：run 结论 cancelled、
     run 创建时 PR 是 draft、gate 结论 cancelled、gate 没出结果（没完成或 skipped）。取 p50 / p90（最近秩法，见 percentile）。
  3. 昨日开单 / 关单：北京时间前一天 00:00–24:00，带 --label 标签的 Capy issue 新建数，和 closedAt 落在那天、
     现在仍是关闭状态（Done / Canceled）的数。没有 CAPY_API_KEY 时这一项是「不可用」，其余照常，退出码 0。

只读：gh 只用「gh api <路径>」（默认 GET，不带 -X / -f / -F），Capy API 只发 GET。
PR 的 draft / ready 历史从仓级 issues/events 一次分页拉到窗口再往前一个窗口；更早创建的 PR 才单独拉 timeline。
gh 调用数：1（仓）+ PR 列表页 + run 列表页 + 事件页 + 早于事件覆盖的 PR 各 1 + 每个要算的 run 各 1（jobs），
不带 gate 的 workflow 只探最新一个 run。REST 没有跨 run 批量取 job 的接口，样本多的仓一次一百多次调用。"""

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
MAX_PAGES = 30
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

    def pages(self, path: str, key: str | None = None):
        sep = "&" if "?" in path else "?"
        for page in range(1, MAX_PAGES + 1):
            data = self.get(f"{path}{sep}per_page={PER_PAGE}&page={page}")
            items = data[key] if key else data
            yield from items
            if len(items) < PER_PAGE:
                return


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
        for ev in gh.pages(f"{base}/issues/events"):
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


def ci_to_gate(repo: Repo, start: datetime, now: datetime):
    gh = repo.gh
    created_q = urllib.parse.quote(">=" + fmt_time(start), safe=":")
    runs = [
        r for r in gh.pages(f"repos/{gh.repo}/actions/runs?event=pull_request&status=completed&created={created_q}",
                            "workflow_runs")
        if start <= parse_time(r["created_at"]) <= now
    ]
    runs.sort(key=lambda r: r["created_at"], reverse=True)
    skipped = {k: [] for k in ("run_cancelled", "no_pr", "draft", "no_gate", "gate_cancelled", "gate_pending")}
    gate_workflows, no_gate_workflows = set(), set()
    samples = []
    for run in runs:
        created = parse_time(run["created_at"])
        if run.get("conclusion") == "cancelled":
            skipped["run_cancelled"].append(run["id"])
            continue
        pr = repo.pr_for_run(run)
        if pr is None:
            skipped["no_pr"].append(run["id"])
            continue
        if repo.is_draft_at(pr, created):
            skipped["draft"].append(run["id"])
            continue
        workflow = run.get("workflow_id")
        if workflow in no_gate_workflows:
            skipped["no_gate"].append(run["id"])
            continue
        jobs = gh.get(f"repos/{gh.repo}/actions/runs/{run['id']}/jobs?filter=latest&per_page={PER_PAGE}")["jobs"]
        gates = [j for j in jobs if j.get("name") == "gate"]
        if not gates:
            if workflow not in gate_workflows:
                no_gate_workflows.add(workflow)
            skipped["no_gate"].append(run["id"])
            continue
        gate_workflows.add(workflow)
        if any(g.get("conclusion") == "cancelled" for g in gates):
            skipped["gate_cancelled"].append(run["id"])
            continue
        if any(not g.get("completed_at") or g.get("conclusion") in (None, "skipped") for g in gates):
            skipped["gate_pending"].append(run["id"])
            continue
        done = max(parse_time(g["completed_at"]) for g in gates)
        samples.append({
            "run_id": run["id"],
            "pr": pr["number"],
            "workflow": run.get("name"),
            "run_attempt": run.get("run_attempt", 1),
            "created_at": fmt_time(created),
            "gate_completed_at": fmt_time(done),
            "gate_conclusion": gates[-1].get("conclusion"),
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


def capy_get(path: str, params, key: str):
    url = CAPY_API + path + ("?" + urllib.parse.urlencode(params) if params else "")
    req = urllib.request.Request(url, method="GET", headers={
        "Authorization": f"Bearer {key}", "Accept": "application/json", "User-Agent": "md5labs-speed-metrics"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def issue_counts(label: str, now: datetime):
    today = now.astimezone(CST).replace(hour=0, minute=0, second=0, microsecond=0)
    day_start, day_end = today - timedelta(days=1), today
    result = {"label": label, "day": day_start.date().isoformat(), "available": False}
    key = os.environ.get("CAPY_API_KEY")
    if not key:
        return {**result, "reason": "没有 CAPY_API_KEY"}
    try:
        label_id, params = None, []
        while label_id is None:
            page = capy_get("/issue-labels", params, key)
            label_id = next((l["id"] for l in page["items"] if l["name"].lower() == label.lower()), None)
            if label_id is None and not page.get("cursor"):
                return {**result, "reason": f"Capy 没有标签 {label}"}
            params = [("cursor", page.get("cursor"))]
        opened, closed = [], []
        base = [("labelIds", label_id), ("status", "all"), ("order", "updated"), ("direction", "desc"), ("limit", "200")]
        params = base
        for _ in range(MAX_PAGES):
            page = capy_get("/issues", params, key)
            for issue in page["items"]:
                if day_start <= parse_time(issue["createdAt"]) < day_end:
                    opened.append(issue["code"])
                if (issue["state"].get("type") == "closed" and issue.get("closedAt")
                        and day_start <= parse_time(issue["closedAt"]) < day_end):
                    closed.append(issue["code"])
            items = page["items"]
            if not page.get("cursor") or not items or parse_time(items[-1]["updatedAt"]) < day_start:
                break
            params = base + [("cursor", page["cursor"])]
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
