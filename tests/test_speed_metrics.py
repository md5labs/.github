"""scripts/speed_metrics.py（各 Captain 每日汇总开头三个数）的测试。只用标准库：python3 -m unittest discover -s tests（在仓根）。

全离线：gh 换成按路径查 tests/speed_metrics_fixtures/github.json 的假 subprocess.run，Capy API 换成查 capy.json 的假 urlopen，
两边都记下每次调用，用来断言只发 GET。样例数据全是编造的（仓名 md5labs/example）。
--now 固定在 2026-12-18T02:00:00Z（北京时间 12-18 10:00），7 天窗口从 2026-12-11T02:00:00Z 起；
「昨日」是北京时间 12-17 整天，即 2026-12-16T16:00:00Z 到 2026-12-17T16:00:00Z。"""

from __future__ import annotations

import copy
import importlib.util
import io
import json
import subprocess
import sys
import unittest
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "speed_metrics.py"
FIXTURES = ROOT / "tests" / "speed_metrics_fixtures"
NOW = "2026-12-18T02:00:00Z"
REPO = "md5labs/example"
CAPY_BASE = "https://api.capy.ai/api/v1"


def load_script():
    spec = importlib.util.spec_from_file_location("speed_metrics", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["speed_metrics"] = mod
    spec.loader.exec_module(mod)
    return mod


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class Harness:
    """装好假 gh 和假 Capy HTTP 层，跑一次 main，记下所有调用。"""

    def __init__(self, github=None, capy=None):
        self.github = github if github is not None else json.loads((FIXTURES / "github.json").read_text())
        self.capy = capy if capy is not None else json.loads((FIXTURES / "capy.json").read_text())
        self.gh_calls: list[list[str]] = []
        self.http_calls: list[tuple[str, str, bytes | None, dict]] = []

    def fake_run(self, argv, **kwargs):
        self.gh_calls.append(list(argv))
        if list(argv[:2]) != ["gh", "api"] or len(argv) != 3 or argv[2] not in self.github:
            return subprocess.CompletedProcess(argv, 1, "", f"fake gh: 没有样例 {argv!r}\n")
        return subprocess.CompletedProcess(argv, 0, json.dumps(self.github[argv[2]]), "")

    def fake_urlopen(self, req, timeout=None):
        self.http_calls.append((req.get_method(), req.full_url, req.data, dict(req.header_items())))
        key = req.full_url[len(CAPY_BASE):]
        if not req.full_url.startswith(CAPY_BASE) or key not in self.capy:
            raise AssertionError(f"fake urlopen: 没有样例 {req.full_url}")
        return FakeResponse(json.dumps(self.capy[key]).encode())

    def run(self, *args, key: str | None = "test-key", attrs: dict | None = None):
        mod = load_script()
        for name, value in (attrs or {}).items():
            setattr(mod, name, value)
        env = {"PATH": "/usr/bin:/bin"}
        if key is not None:
            env["CAPY_API_KEY"] = key
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(mod.subprocess, "run", self.fake_run), \
                mock.patch.object(mod.urllib.request, "urlopen", self.fake_urlopen), \
                mock.patch.dict(mod.os.environ, env, clear=True), redirect_stdout(out), redirect_stderr(err):
            code = mod.main(["--repo", REPO, "--now", NOW, *args])
        self.code = code
        self.out = out.getvalue()
        self.err = err.getvalue()
        return self

    def json(self):
        return json.loads(self.out)


def by_number(samples):
    return {s["number"]: s for s in samples}


def github_fixture():
    return json.loads((FIXTURES / "github.json").read_text())


def runs_key(gh):
    return next(k for k in gh if "/actions/runs?" in k)


def check_runs_key(sha):
    return f"repos/{REPO}/commits/{sha}/check-runs?check_name=gate&filter=all&per_page=100&page=1"


def samples_by_run(h):
    return {s["run_id"]: s for s in h.json()["ci_to_gate"]["samples"]}


class ReadyToMergeTest(unittest.TestCase):
    def test_median_and_start_points(self):
        h = Harness().run("--json", "--exclude-pr", "13")
        self.assertEqual(h.code, 0)
        m = h.json()["ready_to_merge"]
        self.assertEqual(m["n"], 5)
        self.assertEqual(m["median_hours"], 2.0)
        s = by_number(m["samples"])
        self.assertEqual(sorted(s), [10, 11, 12, 16, 18])
        # 没有 ready 事件：起点是创建时间
        self.assertEqual(s[10]["start_source"], "created")
        self.assertEqual(s[10]["start"], "2026-12-15T00:00:00Z")
        self.assertEqual(s[10]["hours"], 1.0)
        # 多次 draft↔ready：取合并前最后一次 ready_for_review
        self.assertEqual(s[11]["start_source"], "ready_for_review")
        self.assertEqual(s[11]["start"], "2026-12-14T05:00:00Z")
        self.assertEqual(s[11]["hours"], 2.0)
        # 早于仓级事件覆盖范围的 PR 用自己的 timeline 补
        self.assertEqual(s[18]["start"], "2026-12-01T00:00:00Z")
        self.assertEqual(s[18]["hours"], 288.0)

    def test_window_and_base_branch(self):
        m = Harness().run("--json").json()["ready_to_merge"]
        numbers = {s["number"] for s in m["samples"]}
        self.assertNotIn(14, numbers, "窗口外合并的不算")
        self.assertNotIn(15, numbers, "合进非默认分支的不算")
        self.assertNotIn(19, numbers, "关掉没合并的不算")
        self.assertNotIn(17, numbers, "还开着的不算")

    def test_exclude_pr(self):
        without = Harness().run("--json").json()["ready_to_merge"]
        self.assertEqual(without["n"], 6)
        self.assertEqual(without["median_hours"], 3.0)
        self.assertEqual(by_number(without["samples"])[13]["hours"], 95.0)
        excluded = Harness().run("--json", "--exclude-pr", "13, 999").json()["ready_to_merge"]
        self.assertEqual(excluded["n"], 5)
        self.assertEqual(excluded["excluded_prs"], [13])
        self.assertNotIn(13, by_number(excluded["samples"]))

    def test_dependabot_and_upstream_sync_counted_and_reported(self):
        m = Harness().run("--json", "--exclude-pr", "13").json()["ready_to_merge"]
        self.assertEqual(m["by_kind"], {"normal": 3, "dependabot": 1, "upstream_sync": 1})
        s = by_number(m["samples"])
        self.assertEqual(s[12]["kind"], "dependabot")
        self.assertEqual(s[16]["kind"], "upstream_sync")

    def test_no_merged_prs(self):
        gh = json.loads((FIXTURES / "github.json").read_text())
        pulls_key = next(k for k in gh if "/pulls?" in k)
        for p in gh[pulls_key]:
            p["merged_at"] = None
        h = Harness(github=gh).run("--json")
        m = h.json()["ready_to_merge"]
        self.assertEqual((m["n"], m["median_hours"]), (0, None))


class CiToGateTest(unittest.TestCase):
    def test_percentiles(self):
        c = Harness().run("--json").json()["ci_to_gate"]
        self.assertEqual(c["n"], 5)
        # 样本 10 / 20 / 40 / 50 / 60 分钟，最近秩法：p50 取第 3 个，p90 取第 5 个
        self.assertEqual(sorted(s["minutes"] for s in c["samples"]), [10.0, 20.0, 40.0, 50.0, 60.0])
        self.assertEqual(c["p50_minutes"], 40.0)
        self.assertEqual(c["p90_minutes"], 60.0)

    def test_exclusions(self):
        c = Harness().run("--json").json()["ci_to_gate"]
        runs = {s["run_id"] for s in c["samples"]}
        self.assertEqual(runs, {2, 4, 7, 9, 10})
        skipped = c["skipped"]
        self.assertEqual(sorted(skipped["draft"]), [1, 3], "PR 当时是 draft 的 run 剔掉（含 draft↔ready 来回切）")
        self.assertEqual(skipped["run_cancelled"], [5])
        self.assertEqual(skipped["gate_cancelled"], [6])
        self.assertEqual(skipped["gate_pending"], [13])
        self.assertEqual(skipped["run_incomplete"], [14, 15], "--now 时还没跑完的 run 不算")
        self.assertEqual(skipped["no_gate"], [8])

    def test_run_at_exact_ready_time_counts_as_ready(self):
        c = Harness().run("--json").json()["ci_to_gate"]
        s = {x["run_id"]: x for x in c["samples"]}
        self.assertEqual(s[4]["pr"], 11)
        self.assertEqual(s[4]["minutes"], 50.0)
        self.assertEqual(s[4]["gate_conclusion"], "failure", "gate 判红也算出了结果")
        self.assertEqual(s[4]["run_attempt"], 1)
        self.assertEqual(s[9]["run_attempt"], 2)

    def test_rerun_first_attempt_counts_even_if_latest_attempt_cancelled(self):
        gh = github_fixture()
        next(r for r in gh[runs_key(gh)]["workflow_runs"] if r["id"] == 9)["conclusion"] = "cancelled"
        s = samples_by_run(Harness(github=gh).run("--json"))
        self.assertEqual(s[9]["minutes"], 60.0)

    def test_rerun_first_attempt_cancelled_is_skipped(self):
        gh = github_fixture()
        gh[f"repos/{REPO}/actions/runs/9/attempts/1"]["conclusion"] = "cancelled"
        c = Harness(github=gh).run("--json").json()["ci_to_gate"]
        self.assertEqual(c["skipped"]["run_cancelled"], [5, 9])

    def test_unfinished_run_not_counted_even_if_gate_done(self):
        h = Harness().run("--json")
        c = h.json()["ci_to_gate"]
        # run 14 的 gate 01:58 已出结果，但 --now（02:00）时 run 还在跑：口径是跑完的 CI
        self.assertNotIn(14, {s["run_id"] for s in c["samples"]})
        self.assertIn(14, c["skipped"]["run_incomplete"])
        self.assertNotIn(check_runs_key("sha14"), [a[2] for a in h.gh_calls], "没跑完的 run 不用查 gate")

    def test_rerun_first_attempt_unfinished_not_counted(self):
        gh = github_fixture()
        gh[f"repos/{REPO}/actions/runs/9/attempts/1"].update({"status": "in_progress", "conclusion": None})
        c = Harness(github=gh).run("--json").json()["ci_to_gate"]
        self.assertEqual(c["skipped"]["run_incomplete"], [9, 14, 15])
        self.assertNotIn(9, {s["run_id"] for s in c["samples"]})

    def test_rerun_first_attempt_jobs_are_paged(self):
        gh = github_fixture()
        key = f"repos/{REPO}/actions/runs/9/attempts/1/jobs?per_page=100&page=1"
        gate = [j for j in gh[key]["jobs"] if j["name"] == "gate"]
        filler = [{"name": f"shard {i}", "status": "completed", "conclusion": "success",
                   "started_at": "2026-12-12T01:10:00Z", "completed_at": "2026-12-12T01:20:00Z"} for i in range(100)]
        gh[key] = {"total_count": 101, "jobs": filler}
        gh[key.removesuffix("page=1") + "page=2"] = {"total_count": 101, "jobs": gate}
        s = samples_by_run(Harness(github=gh).run("--json"))
        self.assertEqual(s[9]["minutes"], 60.0, "gate 排在第 101 个 job 也要读到")

    def test_rerun_uses_first_attempt_gate(self):
        h = Harness().run("--json")
        s = {x["run_id"]: x for x in h.json()["ci_to_gate"]["samples"]}
        # run 9 重跑过：第 1 次 attempt 的 gate 02:00 判红，重跑后 02:30 变绿；口径是推送到第一次 gate 出结果
        self.assertEqual(s[9]["gate_completed_at"], "2026-12-12T02:00:00Z")
        self.assertEqual(s[9]["gate_conclusion"], "failure")
        self.assertEqual(s[9]["minutes"], 60.0)
        paths = [a[2] for a in h.gh_calls]
        self.assertIn("repos/md5labs/example/actions/runs/9/attempts/1/jobs?per_page=100&page=1", paths)
        self.assertFalse(any("/runs/9/jobs" in p or "/commits/sha9/" in p for p in paths), "重跑过的 run 不看最新 attempt")
        self.assertFalse(any("/runs/2/attempts/" in p for p in paths), "没重跑过的 run 不拉 attempts")

    def test_runs_query_split_when_over_1000(self):
        gh = github_fixture()
        runs = gh.pop(runs_key(gh))["workflow_runs"]
        base = f"repos/{REPO}/actions/runs?event=pull_request&created="
        # 父区间第一页只有一条没跑完的 run，有效样本全在两个子区间里
        gh[base + "2026-12-11T02:00:00Z..2026-12-18T02:00:00Z&per_page=100&page=1"] = {"total_count": 1500, "workflow_runs": runs[:1]}
        left = [r for r in runs if r["created_at"] <= "2026-12-14T14:00:00Z"]
        right = [r for r in runs if r["created_at"] > "2026-12-14T14:00:00Z"]
        gh[base + "2026-12-11T02:00:00Z..2026-12-14T14:00:00Z&per_page=100&page=1"] = {"total_count": len(left), "workflow_runs": left}
        gh[base + "2026-12-14T14:00:01Z..2026-12-18T02:00:00Z&per_page=100&page=1"] = {"total_count": len(right), "workflow_runs": right}
        h = Harness(github=gh).run("--json")
        self.assertEqual(h.code, 0)
        paths = [a[2] for a in h.gh_calls]
        self.assertIn(base + "2026-12-11T02:00:00Z..2026-12-14T14:00:00Z&per_page=100&page=1", paths)
        self.assertIn(base + "2026-12-14T14:00:01Z..2026-12-18T02:00:00Z&per_page=100&page=1", paths)
        c = h.json()["ci_to_gate"]
        self.assertEqual((c["n"], c["p50_minutes"], c["p90_minutes"]), (5, 40.0, 60.0))

    def test_cancelled_run_and_draft_run_skip_gate_lookup(self):
        h = Harness().run("--json")
        paths = [a[2] for a in h.gh_calls]
        for run_id in (1, 3, 5, 11):
            self.assertFalse(any(f"/commits/sha{run_id}/" in p or f"/runs/{run_id}/" in p for p in paths), run_id)

    def test_runs_on_same_commit_share_one_check_runs_call(self):
        h = Harness().run("--json")
        paths = [a[2] for a in h.gh_calls]
        self.assertEqual(paths.count(check_runs_key("sha7")), 1)
        c = h.json()["ci_to_gate"]
        self.assertIn(7, {s["run_id"] for s in c["samples"]})
        self.assertEqual(c["skipped"]["no_gate"], [8], "同一提交上 security 那个 run 的 check suite 里没有 gate")

    def test_latest_run_without_gate_does_not_hide_older_runs(self):
        gh = github_fixture()
        # 同一个 workflow（100）里最新的几个 run（15、14、13）都没有 gate；更早的 run 有 gate，照算
        for sha in ("sha13", "sha14", "sha15"):
            gh[check_runs_key(sha)]["check_runs"] = []
        c = Harness(github=gh).run("--json").json()["ci_to_gate"]
        self.assertEqual(c["skipped"]["no_gate"], [8, 13])
        self.assertEqual(c["n"], 5)

    def test_run_finished_after_now_not_counted(self):
        c = Harness().run("--json").json()["ci_to_gate"]
        self.assertIn(15, c["skipped"]["run_incomplete"], "run 15 在 --now 之后才跑完、gate 才出结果，不算")
        gh = github_fixture()
        next(r for r in gh[runs_key(gh)]["workflow_runs"] if r["id"] == 15)["updated_at"] = "2026-12-18T01:59:30Z"
        gh[check_runs_key("sha15")]["check_runs"][0].update({"started_at": "2026-12-18T01:58:30Z", "completed_at": "2026-12-18T01:59:00Z"})
        c = Harness(github=gh).run("--json").json()["ci_to_gate"]
        self.assertEqual(c["n"], 6, "在 now 之前跑完的照算")
        self.assertEqual({s["run_id"]: s["minutes"] for s in c["samples"]}[15], 59.0)

    def test_small_sample_still_reported(self):
        gh = github_fixture()
        key = runs_key(gh)
        gh[key]["workflow_runs"] = [r for r in gh[key]["workflow_runs"] if r["id"] == 2]
        c = Harness(github=gh).run("--json").json()["ci_to_gate"]
        self.assertEqual((c["n"], c["p50_minutes"], c["p90_minutes"]), (1, 20.0, 20.0))

    def test_percentile_nearest_rank(self):
        mod = load_script()
        self.assertEqual(mod.percentile([10, 20, 30, 40], 50), 20)
        self.assertEqual(mod.percentile([10, 20, 30, 40], 90), 40)
        self.assertEqual(mod.percentile(list(range(1, 11)), 90), 9)
        self.assertIsNone(mod.percentile([], 50))


class IssueCountsTest(unittest.TestCase):
    def test_beijing_day_boundaries(self):
        h = Harness().run("--json", "--label", "example")
        i = h.json()["issues"]
        self.assertEqual(i["day"], "2026-12-17")
        self.assertEqual(i["opened"], 3)
        self.assertEqual(i["closed"], 3)
        self.assertEqual(sorted(i["opened_codes"]), ["EX-1", "EX-3", "EX-6"])
        # EX-8 昨天 Done、今天又重开，照算；EX-9 昨天只是 Done→Canceled，不算新关单；
        # EX-7 时间线里子单 EX-10 的关单不算 EX-7 的；EX-5 北京时间今天 00:00 才关，不算
        self.assertEqual(sorted(i["closed_codes"]), ["EX-4", "EX-6", "EX-8"])

    def test_issues_closed_before_yesterday_skip_timeline(self):
        capy = json.loads((FIXTURES / "capy.json").read_text())
        key = next(k for k in capy if k.startswith("/issues?"))
        capy[key]["items"].insert(0, {**capy[key]["items"][0], "code": "EX-11", "state": {"id": "ist_Done", "name": "Done", "type": "closed"},
                                      "closedAt": "2026-12-01T00:00:00.000Z"})
        h = Harness(capy=capy).run("--json", "--label", "example")
        self.assertEqual(h.json()["issues"]["closed"], 3)
        self.assertFalse(any("EX-11" in url for _, url, _, _ in h.http_calls))

    def test_issue_paging_cap_is_unavailable_not_a_wrong_number(self):
        capy = json.loads((FIXTURES / "capy.json").read_text())
        key = next(k for k in capy if k.startswith("/issues?"))
        page = capy[key]
        page["items"] = [i for i in page["items"] if i["updatedAt"] >= "2026-12-17"]
        capy[key + "&cursor=c2"] = page
        h = Harness(capy=capy).run("--json", "--label", "example", attrs={"CAPY_MAX_PAGES": 2})
        self.assertEqual(h.code, 0)
        i = h.json()["issues"]
        self.assertEqual(i["available"], False)
        self.assertIn("上限", i["reason"])

    def test_stops_paging_once_older_than_day(self):
        h = Harness().run("--json", "--label", "example")
        self.assertFalse(any("cursor=" in url for _, url, _, _ in h.http_calls), "第一页已早于昨日，不该翻页")

    def test_missing_key_is_unavailable_and_exit_zero(self):
        h = Harness().run("--label", "example", key=None)
        self.assertEqual(h.code, 0)
        self.assertEqual(h.http_calls, [])
        self.assertIn("昨日开单 / 关单 不可用", h.out)
        self.assertIn("ready→合并中位数", h.out)
        h = Harness().run("--json", "--label", "example", key=None)
        self.assertEqual(h.code, 0)
        self.assertEqual(h.json()["issues"]["available"], False)
        self.assertEqual(h.json()["ready_to_merge"]["n"], 6)

    def test_unknown_label_is_unavailable(self):
        h = Harness().run("--json", "--label", "nope")
        self.assertEqual(h.code, 0)
        self.assertEqual(h.json()["issues"]["available"], False)
        self.assertIn("nope", h.json()["issues"]["reason"])

    def test_no_label_skips_issue_counts(self):
        h = Harness().run()
        self.assertEqual(h.http_calls, [])
        self.assertNotIn("开单", h.out)


class OutputAndSafetyTest(unittest.TestCase):
    def test_default_line(self):
        h = Harness().run("--label", "example", "--exclude-pr", "13")
        self.assertEqual(h.code, 0)
        self.assertEqual(
            h.out,
            "近 7 天：ready→合并中位数 2.0h（n=5）· CI 推送→gate p50 40m / p90 60m（n=5）· 昨日开单 3 / 关单 3\n",
        )

    def test_empty_metrics_line(self):
        gh = json.loads((FIXTURES / "github.json").read_text())
        for k, v in gh.items():
            if "/pulls?" in k:
                gh[k] = []
            if "/actions/runs?" in k:
                v["workflow_runs"] = []
        h = Harness(github=gh).run()
        self.assertEqual(h.out, "近 7 天：ready→合并中位数 —（n=0）· CI 推送→gate p50 — / p90 —（n=0）\n")

    def test_only_get_requests(self):
        h = Harness().run("--json", "--label", "example")
        self.assertTrue(h.gh_calls)
        for argv in h.gh_calls:
            self.assertEqual(argv[:2], ["gh", "api"])
            self.assertEqual(len(argv), 3, f"gh api 只带路径，不带 -X / -f / -F 等参数：{argv}")
            self.assertFalse(argv[2].startswith("-"))
            self.assertNotIn(" ", argv[2])
        self.assertTrue(h.http_calls)
        for method, url, data, headers in h.http_calls:
            self.assertEqual(method, "GET")
            self.assertIsNone(data)
            self.assertTrue(url.startswith(CAPY_BASE + "/"))
            self.assertEqual(headers.get("Authorization"), "Bearer test-key")

    def test_gh_call_budget_and_timeline_cache(self):
        h = Harness().run("--json", "--exclude-pr", "13")
        timeline = [a for a in h.gh_calls if "/timeline" in a[2]]
        self.assertEqual(timeline, [["gh", "api", "repos/md5labs/example/issues/18/timeline?per_page=100&page=1"]],
                         "只有早于事件覆盖范围的 PR 才单独拉 timeline，且只拉一次")
        self.assertEqual(h.json()["gh_calls"], len(h.gh_calls))
        self.assertLessEqual(len(h.gh_calls), 15)

    def test_paging_cap_exits_nonzero_instead_of_partial_numbers(self):
        gh = github_fixture()
        pr = next(p for k, v in gh.items() if "/pulls?" in k for p in v if p["number"] == 17)
        full = [{**pr, "number": 1000 + i, "head": {"ref": f"busy-{i}"}} for i in range(100)]
        gh[f"repos/{REPO}/pulls?state=all&sort=updated&direction=desc&per_page=100&page=1"] = full
        gh[f"repos/{REPO}/pulls?state=all&sort=updated&direction=desc&per_page=100&page=2"] = full
        h = Harness(github=gh).run("--json", attrs={"MAX_PAGES": 2})
        self.assertNotEqual(h.code, 0)
        self.assertEqual(h.out, "")
        self.assertIn("上限", h.err)

    def test_key_never_printed(self):
        h = Harness().run("--json", "--label", "example", key="sekrit-value")
        self.assertNotIn("sekrit-value", h.out)

    def test_gh_failure_exits_nonzero(self):
        h = Harness(github={}).run()
        self.assertNotEqual(h.code, 0)
        self.assertEqual(h.out, "")
        self.assertIn("gh api repos/md5labs/example", h.err)

    def test_window_days_param(self):
        gh = github_fixture()
        key = runs_key(gh)
        gh[key.replace("2026-12-11T02", "2026-12-15T02")] = gh.pop(key)
        h = Harness(github=gh).run("--json", "--days", "3")
        d = h.json()
        self.assertEqual(d["window"]["days"], 3)
        self.assertEqual(d["window"]["start"], "2026-12-15T02:00:00Z")
        self.assertEqual(sorted(s["number"] for s in d["ready_to_merge"]["samples"]), [12, 13])

    def test_requires_repo(self):
        mod = load_script()
        with self.assertRaises(SystemExit), redirect_stdout(io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
            mod.main(["--now", NOW])


if __name__ == "__main__":
    unittest.main()
