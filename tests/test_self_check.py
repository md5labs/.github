"""self-check.yml 和本仓工作流清单的一致性测试。只用标准库：python3 -m unittest discover -s tests（在仓根）。

本仓每个可复用工作流（on: workflow_call）都要在 self-check 里自测调用一次，README 的工作流表正好列出它们；
删掉的工作流不能在 self-check 或 README 里留下引用。各仓必过检查认的「security / security」靠 self-check 的 job id
security 加 security.yml 的 job 名 security 拼出来，这里一并守着。本仓的另一个必过检查 gate 是 self-check 里的汇总 job：
它 needs 其余全部 job，判定脚本在这里按各种 needs 结果组合真的跑一遍。"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
SELF_CHECK = WORKFLOWS / "self-check.yml"


def reusable_workflows() -> list[str]:
    return sorted(p.name for p in WORKFLOWS.glob("*.yml") if re.search(r"(?m)^  workflow_call:", p.read_text()))


def self_check_uses() -> list[str]:
    return re.findall(r"(?m)^    uses: \./\.github/workflows/(\S+)$", SELF_CHECK.read_text())


class SelfCheckTest(unittest.TestCase):
    def test_self_check_only_calls_workflows_that_exist(self):
        uses = self_check_uses()
        self.assertTrue(uses)
        for name in uses:
            with self.subTest(name):
                self.assertTrue((WORKFLOWS / name).is_file(), f"self-check 调用的 {name} 不存在")

    def test_every_reusable_workflow_is_self_checked_once(self):
        uses = self_check_uses()
        self.assertEqual(len(uses), len(set(uses)), "self-check 里同一个工作流只调一次")
        self.assertEqual(sorted(uses), reusable_workflows(), "可复用工作流和 self-check 调用的要一一对上")

    def test_readme_lists_exactly_the_reusable_workflows(self):
        listed = re.findall(r"(?m)^\| `\.github/workflows/([^`]+)` \|", (ROOT / "README.md").read_text())
        self.assertEqual(sorted(listed), reusable_workflows())

    def test_security_check_name_stays_security_slash_security(self):
        job = re.search(r"(?ms)^  security:\n(.*?)(?=^  \S|\Z)", SELF_CHECK.read_text())
        self.assertIsNotNone(job, "self-check 里 job id 要是 security")
        self.assertIn("    uses: ./.github/workflows/security.yml\n", job.group(1))
        self.assertRegex((WORKFLOWS / "security.yml").read_text(), r"(?m)^  security:\n    name: security$")

    def test_self_check_runs_this_test(self):
        self.assertIn("test_self_check", SELF_CHECK.read_text())


def jobs() -> dict[str, str]:
    body = SELF_CHECK.read_text().split("\njobs:\n", 1)[1]
    return dict(re.findall(r"(?ms)^  ([A-Za-z0-9_-]+):\n(.*?)(?=^  \S|\Z)", body))


def gate_needs() -> list[str]:
    found = re.search(r"(?m)^    needs: \[([^\]]*)\]$", jobs()["gate"])
    return [n.strip() for n in found.group(1).split(",")] if found else []


def gate_script() -> str:
    found = re.search(r"(?ms)python3 - <<'PY'\n(.*?)^ *PY$", jobs()["gate"])
    return textwrap.dedent(found.group(1))


HEAVY = {"deploy-contract", "deploy-contract-tests"}
HEAVY_IF = "    if: github.event_name == 'schedule' || (github.event_name == 'pull_request' && github.event.pull_request.draft != true)\n"


class GateWiringTest(unittest.TestCase):
    def test_gate_needs_every_other_job_and_always_runs(self):
        self.assertIn("gate", jobs(), "self-check 里要有 job id 为 gate 的汇总 job（检查名 gate）")
        gate = jobs()["gate"]
        self.assertNotRegex(gate, r"(?m)^    name:", "检查名就是 job id gate，不另起名")
        self.assertIn("    if: always()\n", gate)
        self.assertEqual(sorted(gate_needs()), sorted(j for j in jobs() if j != "gate"))

    def test_runs_on_reads_repo_variables(self):
        text = SELF_CHECK.read_text()
        self.assertNotRegex(text, r"(?m)runs-on: *['\"]*ubuntu-latest", "不写死 ubuntu-latest")
        runs_on = {name: re.search(r"(?m)^    runs-on: (.*)$", body) for name, body in jobs().items()}
        expect = {
            "gate": "${{ fromJSON(vars.CI_CONTROL_RUNS_ON || '\"ubuntu-latest\"') }}",
            "self-check-tests": "${{ fromJSON(vars.CI_LIGHT_RUNS_ON || '\"ubuntu-latest\"') }}",
            "deploy-contract-tests": "${{ fromJSON(vars.CI_HEAVY_RUNS_ON || vars.CI_RUNS_ON || '\"ubuntu-latest\"') }}",
        }
        for name, want in expect.items():
            with self.subTest(name):
                self.assertEqual(runs_on[name] and runs_on[name].group(1), want)
        self.assertIn("      runs-on: ${{ vars.SECURITY_RUNS_ON || '\"ubuntu-latest\"' }}\n", jobs()["security"])

    def test_heavy_jobs_run_only_on_ready_pr_and_schedule(self):
        for name, body in jobs().items():
            with self.subTest(name):
                self.assertEqual(HEAVY_IF in body, name in HEAVY)
                self.assertEqual(bool(re.search(r"(?m)^    if:", body)), name in HEAVY | {"gate"})
        text = SELF_CHECK.read_text()
        types = re.search(r"(?m)^    types: \[([^\]]*)\]$", text).group(1)
        for t in ("ready_for_review", "converted_to_draft"):
            self.assertIn(t, types)

    def test_triggers_push_main_and_weekly_schedule(self):
        on = re.search(r"(?ms)^on:\n(.*?)(?=^\S)", SELF_CHECK.read_text()).group(1)
        self.assertEqual(re.findall(r"(?m)^  ([a-z_]+):", on), ["pull_request", "push", "schedule"])
        self.assertIn("  push:\n    branches: [main]\n", on)
        self.assertIn('    - cron: "47 18 * * 0"\n', on)

    def test_contract_tests_use_the_image_id_built_in_this_job(self):
        """deploy-contract-tests 可能落到共用 docker 的自托管 runner：测试要用本次构建出的镜像 ID，不用会被别的 run 重打的标签。"""
        body = jobs()["deploy-contract-tests"]
        build = re.search(r"(?ms)^      - name: 建隔离容器的镜像\n        run: \|\n(.*?)(?=^      - |\Z)", body)
        self.assertIsNotNone(build, "建镜像的一步要写成 run: | 块")
        self.assertNotRegex(body, r"DEPLOY_CONTRACT_SANDBOX_IMAGE: ", "测试步骤不能另外写死镜像")
        self.assertNotRegex(build.group(1), r"\s-t\s|--tag", "不打共享标签")
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir, github_env = Path(tmp) / "bin", Path(tmp) / "github_env"
            bin_dir.mkdir()
            fake = bin_dir / "docker"
            fake.write_text('#!/bin/sh\ncat > /dev/null\necho "$*" > "$FAKE_DOCKER_ARGS"\necho sha256:0123abcd\n')
            fake.chmod(0o755)
            env = {"PATH": f"{bin_dir}:{os.environ.get('PATH', '')}", "GITHUB_ENV": str(github_env),
                   "FAKE_DOCKER_ARGS": str(Path(tmp) / "args")}
            p = subprocess.run(["bash", "-e", "-c", textwrap.dedent(build.group(1))], cwd=ROOT, env=env,
                               capture_output=True, text=True, check=False)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertEqual((Path(tmp) / "args").read_text().split()[:2], ["build", "-q"])
            self.assertEqual(github_env.read_text(), "DEPLOY_CONTRACT_SANDBOX_IMAGE=sha256:0123abcd\n")
            fake.write_text("#!/bin/sh\ncat > /dev/null\n")
            p = subprocess.run(["bash", "-e", "-c", textwrap.dedent(build.group(1))], cwd=ROOT, env=env,
                               capture_output=True, text=True, check=False)
            self.assertNotEqual(p.returncode, 0, "docker build 没给出镜像 ID 时要停")

    def test_concurrency_group_has_event_name(self):
        text = SELF_CHECK.read_text()
        self.assertIn("  group: ${{ github.workflow }}-${{ github.event_name }}-${{ github.event.pull_request.number || github.run_id }}\n", text)
        self.assertIn("  cancel-in-progress: ${{ github.event_name == 'pull_request' }}\n", text)


class GateVerdictTest(unittest.TestCase):
    """把 gate 的判定脚本拿出来，喂各种 needs 结果组合跑一遍。"""

    def gate(self, results: dict, event: str = "pull_request", draft: bool = False) -> tuple[int, str]:
        needs = {name: {"result": r, "outputs": {}} if r is not None else {"outputs": {}} for name, r in results.items()}
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / "summary.md"
            env = {"PATH": os.environ.get("PATH", ""), "NEEDS": json.dumps(needs), "EVENT": event,
                   "DRAFT": "true" if draft else "false", "GITHUB_STEP_SUMMARY": str(summary)}
            p = subprocess.run([sys.executable, "-I", "-c", gate_script()], env=env, capture_output=True, text=True,
                               check=False)
            self.assertEqual(summary.read_text() if summary.exists() else "", p.stdout, p.stderr)
            return p.returncode, p.stdout

    def all_(self, result: str = "success") -> dict:
        return dict.fromkeys(gate_needs(), result)

    def test_ready_all_success_is_green(self):
        code, out = self.gate(self.all_())
        self.assertEqual(code, 0, out)
        self.assertIn("模式：ready", out)
        self.assertNotIn("判红", out)

    def test_ready_any_non_success_is_red(self):
        for name in gate_needs():
            for result in ("failure", "cancelled", "skipped", "", None):
                with self.subTest(name=name, result=result):
                    code, out = self.gate({**self.all_(), name: result})
                    self.assertEqual(code, 1, out)
                    self.assertRegex(out, rf"(?m)^\| {re.escape(name)} \| 失败")

    def test_missing_job_is_red(self):
        for name in gate_needs():
            with self.subTest(name):
                results = self.all_()
                del results[name]
                code, out = self.gate(results)
                self.assertEqual(code, 1, out)
                self.assertIn(f"| {name} | 失败（缺这个 job） |", out)

    def test_unregistered_job_is_red(self):
        code, out = self.gate({**self.all_(), "new-job": "success"})
        self.assertEqual(code, 1, out)
        self.assertIn("| new-job | 失败（没在 gate 里登记", out)

    def test_draft_is_red_even_when_light_checks_pass(self):
        results = {name: "skipped" if name in HEAVY else "success" for name in gate_needs()}
        code, out = self.gate(results, draft=True)
        self.assertEqual(code, 1, out)
        self.assertIn("模式：draft", out)
        for name in HEAVY:
            self.assertIn(f"| {name} | 不适用（draft 只跑轻检查） |", out)
        self.assertIn("判红原因：draft", out)
        code, out = self.gate(self.all_(), draft=True)
        self.assertEqual(code, 1, "draft 上重检查也跑了，照样判红")

    def test_draft_light_check_failure_is_listed(self):
        for name in set(gate_needs()) - HEAVY:
            with self.subTest(name):
                results = {n: "skipped" if n in HEAVY else "success" for n in gate_needs()}
                code, out = self.gate({**results, name: "skipped"}, draft=True)
                self.assertEqual(code, 1, out)
                self.assertIn(f"| {name} | 失败（该跑却跳过了） |", out)

    def test_push_runs_only_light_checks_and_is_green(self):
        light_only = {name: "skipped" if name in HEAVY else "success" for name in gate_needs()}
        code, out = self.gate(light_only, event="push")
        self.assertEqual(code, 0, out)
        self.assertIn("模式：push", out)
        for name in HEAVY:
            self.assertIn(f"| {name} | 不适用（推送 main 只跑 security 和快的自检） |", out)
        for name in set(gate_needs()) - HEAVY:
            for result in ("failure", "cancelled", "skipped", None):
                with self.subTest(name=name, result=result):
                    code, out = self.gate({**light_only, name: result}, event="push")
                    self.assertEqual(code, 1, out)
        for name in HEAVY:
            with self.subTest(name):
                code, out = self.gate({**light_only, name: "failure"}, event="push")
                self.assertEqual(code, 1, "跑了就得通过")

    def test_schedule_runs_everything(self):
        code, out = self.gate(self.all_(), event="schedule")
        self.assertEqual(code, 0, out)
        self.assertIn("模式：schedule", out)
        for name in gate_needs():
            for result in ("failure", "cancelled", "skipped", None):
                with self.subTest(name=name, result=result):
                    code, out = self.gate({**self.all_(), name: result}, event="schedule")
                    self.assertEqual(code, 1, out)

    def test_unknown_event_is_red(self):
        for event in ("workflow_dispatch", "pull_request_target", ""):
            with self.subTest(event):
                code, out = self.gate(self.all_(), event=event)
                self.assertEqual(code, 1, out)
                self.assertIn("认不出", out)


if __name__ == "__main__":
    unittest.main()
