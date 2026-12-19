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
import hashlib
import io
import sys
import tarfile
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
            "security-checks-tests": "${{ fromJSON(vars.SECURITY_RUNS_ON || '\"ubuntu-latest\"') }}",
        }
        for name, want in expect.items():
            with self.subTest(name):
                self.assertEqual(runs_on[name] and runs_on[name].group(1), want)
        self.assertIn("      runs-on: ${{ vars.SECURITY_RUNS_ON || '\"ubuntu-latest\"' }}\n", jobs()["security"])

    def test_draft_skips_only_heavy_jobs_and_reruns_on_ready(self):
        for name, body in jobs().items():
            with self.subTest(name):
                skips = "    if: github.event.pull_request.draft != true\n" in body
                self.assertEqual(skips, name in HEAVY)
        types = re.search(r"(?m)^    types: \[([^\]]*)\]$", SELF_CHECK.read_text()).group(1)
        for t in ("ready_for_review", "converted_to_draft"):
            self.assertIn(t, types)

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
        self.assertIn("  group: ${{ github.workflow }}-${{ github.event_name }}-", text)
        self.assertIn("  cancel-in-progress: ${{ github.event_name == 'pull_request' }}\n", text)


SCANNER_PINS = ("GITLEAKS_VERSION", "GITLEAKS_SHA256", "ZIZMOR_VERSION", "ZIZMOR_SHA256")


def security_pins() -> dict[str, str]:
    text = (WORKFLOWS / "security.yml").read_text()
    return {key: re.search(rf"(?m)^  {key}: (\S+)$", text).group(1) for key in SCANNER_PINS}


def fake_release(name: str, version_output: str) -> bytes:
    """假发布包：tar.gz 里只有一个可执行文件 name，运行时打印 version_output。"""
    data = f"#!/bin/sh\necho '{version_output}'\n".encode()
    info = tarfile.TarInfo(name)
    info.size, info.mode = len(data), 0o755
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class SecurityChecksTestsJobTest(unittest.TestCase):
    """security-checks-tests 在 PR 上跑 tests/test_security_checks.py；真调 gitleaks、zizmor 的用例要真跑：
    扫描器按 security.yml 钉的版本和 SHA-256 装，校验不过就停；测试带 SECURITY_TEST_REQUIRE_SCANNERS=1，没装上就红。"""

    def body(self) -> str:
        self.assertIn("security-checks-tests", jobs(), "self-check 里要有 security-checks-tests")
        return jobs()["security-checks-tests"]

    def install_block(self) -> str:
        found = re.search(r"(?ms)^      - name: 装 gitleaks 和 zizmor[^\n]*\n        run: \|\n(.*?)(?=^      - |\Z)", self.body())
        self.assertIsNotNone(found, "装扫描器的一步要写成 run: | 块")
        return textwrap.dedent(found.group(1))

    def test_runs_security_tests_after_installing_scanners(self):
        body = self.body()
        run = "python3 -m unittest discover -s tests -p 'test_security_checks.py'"
        self.assertIn(run, body)
        self.assertIn('          SECURITY_TEST_REQUIRE_SCANNERS: "1"\n', body)
        self.assertLess(body.index("装 gitleaks 和 zizmor"), body.index(run))
        self.assertNotIn("continue-on-error", body)

    def test_scanner_pins_come_only_from_security_yml(self):
        text = SELF_CHECK.read_text()
        for key, value in security_pins().items():
            with self.subTest(key):
                self.assertNotIn(value, text, "self-check 不另钉扫描器版本或 SHA-256，读 security.yml 的")

    def run_install(self, pins: dict[str, str], assets: dict[str, bytes]) -> tuple[subprocess.CompletedProcess, str, list[str]]:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / ".github" / "workflows").mkdir(parents=True)
            (tmp / ".github" / "workflows" / "security.yml").write_text(
                "env:\n" + "".join(f"  {k}: {v}\n" for k, v in pins.items()))
            dl, bin_dir, runner_temp = tmp / "dl", tmp / "bin", tmp / "runner"
            for d in (dl, bin_dir, runner_temp):
                d.mkdir()
            for name, data in assets.items():
                (dl / name).write_bytes(data)
            curl = bin_dir / "curl"
            curl.write_text('#!/bin/sh\nout=""; url=""\nwhile [ $# -gt 0 ]; do case "$1" in -o) out="$2"; shift 2;; '
                            '--retry|--retry-delay) shift 2;; -*) shift;; *) url="$1"; shift;; esac; done\n'
                            'echo "$url" >> "$FAKE_CURL_LOG"\ncp "$FAKE_DL/$(basename "$url")" "$out" 2>/dev/null || exit 22\n')
            curl.chmod(0o755)
            log, github_path = tmp / "curl.log", tmp / "github_path"
            env = {"PATH": f"{bin_dir}:{os.environ.get('PATH', '')}", "RUNNER_TEMP": str(runner_temp),
                   "GITHUB_PATH": str(github_path), "FAKE_DL": str(dl), "FAKE_CURL_LOG": str(log)}
            p = subprocess.run(["bash", "-e", "-c", self.install_block()], cwd=tmp, env=env, capture_output=True,
                               text=True, check=False)
            added = github_path.read_text() if github_path.exists() else ""
            tools = sorted(f.name for f in Path(added.strip()).iterdir()) if added.strip() else []
            return p, added, tools

    def release(self, gitleaks_out: str = "8.0.0", zizmor_out: str = "zizmor 1.0.0") -> tuple[dict, dict]:
        g, z = fake_release("gitleaks", gitleaks_out), fake_release("zizmor", zizmor_out)
        pins = {"GITLEAKS_VERSION": "8.0.0", "GITLEAKS_SHA256": hashlib.sha256(g).hexdigest(),
                "ZIZMOR_VERSION": "1.0.0", "ZIZMOR_SHA256": hashlib.sha256(z).hexdigest()}
        return pins, {"gitleaks_8.0.0_linux_x64.tar.gz": g, "zizmor-x86_64-unknown-linux-gnu.tar.gz": z}

    def test_install_puts_pinned_scanners_on_path(self):
        pins, assets = self.release()
        p, added, tools = self.run_install(pins, assets)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(len(added.splitlines()), 1, added)
        self.assertEqual(tools, ["gitleaks", "zizmor"], "PATH 里加的目录只放两个扫描器，压缩包删掉")

    def test_install_stops_on_checksum_mismatch(self):
        for key in ("GITLEAKS_SHA256", "ZIZMOR_SHA256"):
            with self.subTest(key):
                pins, assets = self.release()
                p, added, _ = self.run_install({**pins, key: "0" * 64}, assets)
                self.assertNotEqual(p.returncode, 0, p.stdout)
                self.assertIn("SHA-256", p.stdout + p.stderr)
                self.assertEqual(added, "", "校验不过不能加进 PATH")

    def test_install_stops_on_missing_or_malformed_pin(self):
        pins, assets = self.release()
        for key in SCANNER_PINS:
            for broken in (None, "latest"):
                with self.subTest(key=key, value=broken):
                    changed = {k: v for k, v in pins.items() if k != key}
                    if broken:
                        changed[key] = broken
                    p, added, _ = self.run_install(changed, assets)
                    self.assertNotEqual(p.returncode, 0, p.stdout)
                    self.assertIn(key, p.stdout + p.stderr)
                    self.assertEqual(added, "")

    def test_install_stops_when_binary_reports_another_version(self):
        for kwargs in ({"gitleaks_out": "8.9.9"}, {"zizmor_out": "zizmor 1.9.9"}):
            with self.subTest(**kwargs):
                p, added, _ = self.run_install(*self.release(**kwargs))
                self.assertNotEqual(p.returncode, 0, p.stdout)
                self.assertEqual(added, "")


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

    def test_unknown_event_is_red(self):
        for event in ("push", "workflow_dispatch", ""):
            with self.subTest(event):
                code, out = self.gate(self.all_(), event=event)
                self.assertEqual(code, 1, out)
                self.assertIn("认不出", out)


if __name__ == "__main__":
    unittest.main()
