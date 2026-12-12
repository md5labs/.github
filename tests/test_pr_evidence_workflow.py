"""共享工作流的静态断言；不启动容器或运行调用方命令。"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / ".github/workflows/pr-evidence.yml").read_text(encoding="utf-8")
SCRIPTS = ROOT / ".github/scripts"
SANDBOX = (SCRIPTS / "spec_sandbox.sh").read_text(encoding="utf-8")


class WorkflowTest(unittest.TestCase):
    def test_ac1_sandbox_boundary(self):
        self.assertIn("runs-on: ubuntu-24.04", WORKFLOW)
        self.assertEqual(WORKFLOW.count("persist-credentials: false"), 2)
        self.assertIn("--user 10001:10001 --cap-drop ALL", SANDBOX)
        self.assertIn("--security-opt no-new-privileges", SANDBOX)
        self.assertIn('--mount "type=bind,src=$GITHUB_WORKSPACE/source,dst=/source,readonly"', SANDBOX)
        self.assertEqual(set(re.findall(r"dst=(/[^,]+),readonly", SANDBOX)), {
            "/source", "/opt/go", "/opt/node", "/usr/local/bin/uv", "/usr/local/bin/uvx",
        })
        for value in ("--privileged", "/var/run/docker.sock", "--network host", "--env-file"):
            self.assertNotIn(value, SANDBOX)
        self.assertIn('exec bash -f -c "$SPEC_COMMAND"', SANDBOX)

    def test_ac2_trusted_verdict(self):
        self.assertIn("ref: ${{ job.workflow_sha }}", WORKFLOW)
        self.assertNotIn("inputs.tool-ref", WORKFLOW)
        self.assertIn('exit_code=$(docker wait "$sandbox")', SANDBOX)
        self.assertIn('if [[ "$exit_code" != 0 ]]; then', SANDBOX)
        self.assertIn('docker cp "$sandbox:/junit/." - |', SANDBOX)
        self.assertIn('--ids "$RUNNER_TEMP/spec-ids.txt" --junit-tar', SANDBOX)

    def test_ac3_ephemeral_db_and_parse_only(self):
        self.assertIn("\n  check:\n    name: check\n", WORKFLOW)
        self.assertIn("if: steps.parse.outputs.has_spec == 'true'\n        shell: bash", WORKFLOW)
        self.assertIn('docker network create', SANDBOX)
        self.assertIn('--network "$network" --network-alias postgres', SANDBOX)
        self.assertIn('docker network rm "$network"', SANDBOX)
        self.assertNotIn("--publish", SANDBOX)
        self.assertNotIn("volume prune", SANDBOX)
