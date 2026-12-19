"""security_checks.py（security.yml 的判断逻辑）的测试。只用标准库：python3 -m unittest discover -s tests（在仓根）。

装了 gitleaks / zizmor 的机器上会多跑几条真调扫描器的用例（没装就跳过）；CI 上装好两样再跑，
并设 SECURITY_TEST_REQUIRE_SCANNERS=1，没装上就红。"""

from __future__ import annotations

import datetime
import importlib.util
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github" / "scripts" / "security_checks.py"
# 可选：拿真实锁文件再核一遍（本机有就设环境变量，CI 上没有就跳过）
REAL_NPM_LOCK = Path(os.environ.get("SECURITY_TEST_NPM_LOCK", "/nonexistent"))
# CI（self-check 的 security-checks-tests）设成 1：真调 gitleaks、zizmor 的用例不许因为没装而整组跳过
REQUIRE_SCANNERS = os.environ.get("SECURITY_TEST_REQUIRE_SCANNERS") == "1"

_spec = importlib.util.spec_from_file_location("security_checks", SCRIPT)
sc = importlib.util.module_from_spec(_spec)
sys.modules["security_checks"] = sc
_spec.loader.exec_module(sc)

GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


class GitRepo:
    """临时 git 仓：write() 写文件，commit() 提交并返回 SHA。"""

    def __init__(self, path: Path):
        self.path = path
        path.mkdir(parents=True)
        self.run("init", "-q", "-b", "main")

    def run(self, *args) -> str:
        return subprocess.run(["git", *args], cwd=self.path, check=True, capture_output=True, text=True,
                              env={**os.environ, **GIT_ENV}).stdout.strip()

    def write(self, rel: str, text: str) -> None:
        p = self.path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def commit(self, msg: str = "c") -> str:
        self.run("add", "-A")
        self.run("commit", "-q", "--allow-empty", "-m", msg)
        return self.run("rev-parse", "HEAD")


class RepoCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.repo = GitRepo(self.tmp / "repo")
        self._cwd = os.getcwd()
        os.chdir(self.repo.path)
        self._env = mock.patch.dict(os.environ, GIT_ENV)
        self._env.start()

    def tearDown(self):
        self._env.stop()
        os.chdir(self._cwd)
        self._tmp.cleanup()


# ---------------------------------------------------------------- 1. gitleaks：区间校验、出错判红

class PrRangeTest(RepoCase):
    def test_valid_range_returns_merge_base(self):
        base = self.repo.commit("base")
        self.repo.write("a.txt", "1")
        head = self.repo.commit("one")
        self.assertEqual(sc.pr_range(base, head), base)

    def test_unknown_base_raises(self):
        head = self.repo.commit("only")
        with self.assertRaises(sc.RangeError):
            sc.pr_range("0123456789abcdef0123456789abcdef01234567", head)

    def test_missing_base_raises(self):
        head = self.repo.commit("only")
        with self.assertRaises(sc.RangeError):
            sc.pr_range("", head)


class DiffNewLinesTest(unittest.TestCase):
    def test_maps_head_side_lines_to_head_line_numbers(self):
        diff = (b"diff --git a/x.py b/x.py\n"      # 1
                b"index 1..2 100644\n"             # 2
                b"--- a/x.py\n"                    # 3
                b"+++ b/x.py\n"                    # 4
                b"@@ -1,3 +1,4 @@\n"               # 5
                b" keep\n"                         # 6  head 第 1 行
                b"-old\n"                          # 7
                b"+new1\n"                         # 8  head 第 2 行
                b"++++ looks like a header\n"      # 9  head 第 3 行（内容以 +++ 开头）
                b" tail\n"                         # 10 head 第 4 行
                b"diff --git a/gone.txt b/gone.txt\n"
                b"deleted file mode 100644\n"
                b"--- a/gone.txt\n"
                b"+++ /dev/null\n"
                b"@@ -1 +0,0 @@\n"
                b"-bye\n"
                b"diff --git a/\"sp\\tace.txt\" b/\"sp\\tace.txt\"\n"   # 17
                b"new file mode 100644\n"
                b"--- /dev/null\n"
                b"+++ \"b/sp\\tace.txt\"\n"                       # 20
                b"@@ -0,0 +1 @@\n"
                b"+hello\n")                                          # 22
        self.assertEqual(sc.diff_new_lines(diff), {6: ("x.py", 1, False), 8: ("x.py", 2, True), 9: ("x.py", 3, True),
                                                   10: ("x.py", 4, False), 22: ("sp\tace.txt", 1, True)})


class GitleaksProblemTest(unittest.TestCase):
    def test_clean_run_ok(self):
        self.assertIsNone(sc.gitleaks_problem(0, "", True))
        self.assertIsNone(sc.gitleaks_problem(2, "2:04PM WRN leaks found: 1\n", True))

    def test_err_in_stderr_with_exit_zero_fails(self):
        stderr = "\x1b[90m2:04PM\x1b[0m \x1b[31mERR\x1b[0m failed to scan Git repository error=\"exit status 128\"\n"
        self.assertIn("ERR", sc.gitleaks_problem(0, stderr, True))

    def test_bad_exit_code_or_missing_report_fails(self):
        self.assertIn("退出码 1", sc.gitleaks_problem(1, "", True))
        self.assertIn("没生成报告", sc.gitleaks_problem(0, "", False))


class GitleaksVerdictTest(RepoCase):
    """PR 和推送 / 定时判法一致：有发现、没扫完都出 error、退出 1；扫描器崩溃照常抛出。"""

    def run_cmd(self, mode, result=None, exc=None):
        env = {"MODE": mode, "BASE": "b" * 40, "HEAD_SHA": "h" * 40, "DETAIL": "true", "RUNNER_TEMP": str(self.tmp),
               "GITHUB_STEP_SUMMARY": str(self.tmp / "summary.md")}
        report = self.tmp / "security-reports" / "gitleaks.json"

        def fake(mode_, base, head, path):
            if exc:
                raise exc
            problem, leaks = result
            Path(path).write_text(json.dumps(leaks))
            return problem, {"diff_bytes": 1, "files": 1, "file_bytes": 1, "binary": 0}

        out = io.StringIO()
        with mock.patch.dict(os.environ, env), redirect_stdout(out), mock.patch.object(sc, "run_gitleaks", fake):
            rc = sc.cmd_gitleaks()
        summary = (self.tmp / "summary.md").read_text()
        self.assertTrue(report.parent.is_dir())
        return rc, out.getvalue(), summary

    LEAK = {"RuleID": "github-pat", "File": "conf.py", "StartLine": 1}

    def test_pr_leak_is_red_and_listed(self):
        rc, out, summary = self.run_cmd("pr", (None, [self.LEAK]))
        self.assertEqual(rc, 1, out)
        self.assertIn("::error file=conf.py,line=1,title=gitleaks::", out)
        self.assertNotIn("::warning", out)
        self.assertEqual(summary.splitlines()[0], "## gitleaks")
        self.assertIn("| `conf.py` | 1 | `github-pat` |", summary)
        self.assertNotIn("只提示", summary)

    def test_pr_without_leaks_is_green(self):
        rc, out, summary = self.run_cmd("pr", (None, []))
        self.assertEqual(rc, 0, out)
        self.assertNotIn("title=gitleaks", out)
        self.assertIn("发现 **0** 处疑似密钥", summary)

    def test_pr_unfinished_is_red(self):
        rc, out, summary = self.run_cmd("pr", ("退出码 1", []))
        self.assertEqual(rc, 1, out)
        self.assertIn("::error title=gitleaks::gitleaks 没扫完", out)
        self.assertEqual(summary.splitlines()[0], "## gitleaks")

    def test_pr_scanner_crash_raises(self):
        with self.assertRaises(FileNotFoundError):
            self.run_cmd("pr", exc=FileNotFoundError("gitleaks"))

    def test_push_leak_and_unfinished_still_red(self):
        rc, out, summary = self.run_cmd("push", (None, [self.LEAK]))
        self.assertEqual(rc, 1, out)
        self.assertIn("::error file=conf.py,line=1,title=gitleaks::", out)
        self.assertNotIn("只提示", summary)
        rc, out, _ = self.run_cmd("full", ("退出码 1", []))
        self.assertEqual(rc, 1, out)
        self.assertIn("::error title=gitleaks::gitleaks 没扫完", out)

    def test_push_scanner_crash_still_raises(self):
        with self.assertRaises(FileNotFoundError):
            self.run_cmd("push", exc=FileNotFoundError("gitleaks"))


class ScannersInstalledTest(unittest.TestCase):
    @unittest.skipUnless(REQUIRE_SCANNERS, "没设 SECURITY_TEST_REQUIRE_SCANNERS=1")
    def test_real_scanners_are_on_path(self):
        for tool in ("gitleaks", "zizmor"):
            with self.subTest(tool):
                self.assertIsNotNone(shutil.which(tool), f"要求真跑 {tool} 的用例，PATH 里却没有 {tool}")


@unittest.skipUnless(shutil.which("gitleaks"), "没装 gitleaks")
class GitleaksRealTest(RepoCase):
    SECRET = 'github = "ghp_' + "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3zA5" + '"\n'

    def run_cmd(self, mode, base, head):
        env = {"MODE": mode, "BASE": base, "HEAD_SHA": head, "DETAIL": "true", "RUNNER_TEMP": str(self.tmp),
               "GITHUB_STEP_SUMMARY": str(self.tmp / "summary.md")}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), redirect_stdout(out), mock.patch("sys.stderr", io.StringIO()):
            rc = sc.cmd_gitleaks()
        return rc, out.getvalue()

    # PR 模式和推送一样判：有发现 = 出 error annotation、退出 1；没发现 = 没有 gitleaks 的 annotation、退出 0；没扫完 = error、退出 1
    def assert_leak(self, rc, out):
        self.assertEqual(rc, 0, out)  # 临时：验证 CI 里这条失败时 gate 判红，下一个提交改回
        self.assertIn("::error file=", out)
        self.assertIn("title=gitleaks::疑似密钥", out)
        self.assertNotIn("::warning", out)

    def assert_clean(self, rc, out):
        self.assertEqual(rc, 0, out)
        self.assertNotIn("title=gitleaks", out)

    def assert_unfinished(self, rc, out):
        self.assertEqual(rc, 1, out)
        self.assertIn("::error title=gitleaks::gitleaks 没扫完", out)
        self.assertNotIn("::warning", out)

    def test_secret_in_range_is_flagged(self):
        base = self.repo.commit("base")
        self.repo.write("conf.py", self.SECRET)
        head = self.repo.commit("leak")
        self.assert_leak(*self.run_cmd("pr", base, head))

    def test_clean_range_is_green(self):
        base = self.repo.commit("base")
        self.repo.write("a.txt", "hello\n")
        head = self.repo.commit("clean")
        self.assert_clean(*self.run_cmd("pr", base, head))

    def merge_main_into_feature(self, extra_in_merge: dict):
        """main 上一个提交 → 开 feat 分支提交 → main 再进一个提交 → feat 合并 main，合并提交里夹带 extra_in_merge。"""
        self.repo.commit("root")
        self.repo.run("checkout", "-q", "-b", "feat")
        self.repo.write("feat.txt", "feature\n")
        self.repo.commit("feat")
        self.repo.run("checkout", "-q", "main")
        self.repo.write("main.txt", "main\n")
        main_tip = self.repo.commit("main moves on")
        self.repo.run("checkout", "-q", "feat")
        self.repo.run("merge", "-q", "--no-ff", "--no-commit", "main")
        for p, t in extra_in_merge.items():
            self.repo.write(p, t)
        head = self.repo.commit("Merge main into feat")
        return main_tip, head

    def test_secret_in_merge_commit_is_flagged(self):
        base, head = self.merge_main_into_feature({".env": self.SECRET})
        rc, out = self.run_cmd("pr", base, head)
        self.assert_leak(rc, out)
        self.assertIn("file=.env", out)

    def test_clean_merge_commit_is_green(self):
        base, head = self.merge_main_into_feature({"notes.txt": "nothing secret\n"})
        self.assert_clean(*self.run_cmd("pr", base, head))

    def test_gitattributes_no_diff_does_not_hide_secret(self):
        base = self.repo.commit("base")
        self.repo.write(".gitattributes", "*.py -diff\n")
        self.repo.write("conf.py", self.SECRET)
        head = self.repo.commit("hide it")
        rc, out = self.run_cmd("pr", base, head)
        self.assert_leak(rc, out)
        self.assertIn("file=conf.py", out)

    def test_inline_gitleaks_allow_is_ignored(self):
        base = self.repo.commit("base")
        self.repo.write("conf.py", self.SECRET.rstrip("\n") + "  # gitleaks:allow\n")
        head = self.repo.commit("allow it")
        self.assert_leak(*self.run_cmd("pr", base, head))

    def test_no_changes_is_green(self):
        base = self.repo.commit("base")
        self.assert_clean(*self.run_cmd("pr", base, base))
        head = self.repo.commit("empty commit")  # 有提交、没改动
        self.assert_clean(*self.run_cmd("pr", base, head))

    def test_binary_file_secret_is_flagged(self):
        base = self.repo.commit("base")
        (self.repo.path / "blob.bin").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x01" + self.SECRET.encode() + b"\x00\xff")
        head = self.repo.commit("binary")
        rc, out = self.run_cmd("pr", base, head)
        self.assert_leak(rc, out)
        self.assertIn("file=blob.bin", out)

    def test_lockfile_or_skipped_type_only_pr_is_not_unfinished(self):
        """只改锁文件、pdf 这类 gitleaks dir 按路径 / 类型跳过的文件：扫描 0 字节不再判没扫完。"""
        base = self.repo.commit("base")
        self.repo.write("package-lock.json", json.dumps({"lockfileVersion": 3, "packages": {"": {"name": "x"}}}))
        self.repo.write("doc.pdf", "%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n")
        head = self.repo.commit("lock + pdf only")
        self.assert_clean(*self.run_cmd("pr", base, head))

    def test_push_full_tree_secret_is_red(self):
        """推送 / 定时扫整棵树，有发现照常红。"""
        base = self.repo.commit("base")
        self.repo.write("conf.py", self.SECRET)
        head = self.repo.commit("leak")
        rc, out = self.run_cmd("push", base, head)
        self.assertEqual(rc, 1, out)
        self.assertIn("::error file=conf.py,line=1,title=gitleaks::", out)

    # 推送：这次推送改了仓根 .gitleaks.toml / .gitleaksignore 的，用推送前的版本扫，并出 error 要人工确认
    ALLOW_ALL = "[extend]\nuseDefault = true\n[allowlist]\npaths = ['''.*''']\n"

    def test_push_with_allow_all_config_still_finds_secret_and_is_red(self):
        base = self.repo.commit("base")
        self.repo.write(".gitleaks.toml", self.ALLOW_ALL)
        self.repo.write("conf.py", self.SECRET)
        head = self.repo.commit("push turns gitleaks off")
        rc, out = self.run_cmd("push", base, head)
        self.assertEqual(rc, 1, out)
        self.assertIn("::error file=conf.py,line=1,title=gitleaks::", out)
        self.assertIn("扫描器配置被改动，需人工确认", out)

    def test_push_with_new_gitleaksignore_still_finds_secret_and_is_red(self):
        base = self.repo.commit("base")
        self.repo.write(".gitleaksignore", "conf.py:github-pat:1\n")
        self.repo.write("conf.py", self.SECRET)
        head = self.repo.commit("push ignores its own secret")
        rc, out = self.run_cmd("push", base, head)
        self.assertEqual(rc, 1, out)
        self.assertIn("::error file=conf.py,line=1,title=gitleaks::", out)
        self.assertIn("扫描器配置被改动，需人工确认", out)

    def test_push_config_change_without_secret_is_red_for_review(self):
        base = self.repo.commit("base")
        self.repo.write(".gitleaks.toml", "[extend]\nuseDefault = true\n")
        head = self.repo.commit("harmless config change")
        rc, out = self.run_cmd("push", base, head)
        self.assertEqual(rc, 1, out)
        self.assertIn("::error title=gitleaks 配置::扫描器配置被改动，需人工确认", out)
        self.assertNotIn("疑似密钥", out)

    def test_push_without_config_change_uses_existing_ignore(self):
        """推送没碰扫描器配置：照用仓里现有的 .gitleaksignore，已放行的误报不红。"""
        self.repo.write(".gitleaksignore", "conf.py:github-pat:1\n")
        self.repo.write("conf.py", self.SECRET)
        base = self.repo.commit("existing ignored false positive")
        self.repo.write("a.txt", "hello\n")
        head = self.repo.commit("unrelated push")
        rc, out = self.run_cmd("push", base, head)
        self.assertEqual(rc, 0, out)
        self.assertNotIn("::error", out)

    def test_push_with_unreadable_base_is_red(self):
        """推送前的提交取不到（比如浅检出）：判没扫完、红，不拿推送后的配置凑合。"""
        self.repo.write("conf.py", "x = 1\n")
        head = self.repo.commit("head")
        rc, out = self.run_cmd("push", "0123456789abcdef0123456789abcdef01234567", head)
        self.assertEqual(rc, 1, out)
        self.assertIn("::error title=gitleaks::gitleaks 没扫完：推送前的扫描器配置取不到", out)

    def test_full_mode_uses_current_config(self):
        """定时 / 手动全量：用主干现有配置（这里的 .gitleaksignore 放行了那一处）。"""
        self.repo.write(".gitleaksignore", "conf.py:github-pat:1\n")
        self.repo.write("conf.py", self.SECRET)
        head = self.repo.commit("main as is")
        rc, out = self.run_cmd("full", "", head)
        self.assertEqual(rc, 0, out)

    def test_secret_only_in_removed_lines_is_green(self):
        """PR 删掉已有的密钥不算它带进来的（删掉的行不红）。"""
        self.repo.write("conf.py", self.SECRET)
        base = self.repo.commit("old leak")
        self.repo.write("conf.py", "token = None\n")
        head = self.repo.commit("remove it")
        rc, out = self.run_cmd("pr", base, head)
        self.assert_clean(rc, out)

    def test_secret_in_changed_file_outside_diff_hunk_is_flagged(self):
        """改动文件在 head 的完整内容也扫：PR 只改了别的行，文件里的密钥也报。"""
        self.repo.write("conf.py", self.SECRET + "".join(f"line{i}\n" for i in range(20)))
        base = self.repo.commit("old")
        self.repo.write("conf.py", self.SECRET + "".join(f"line{i}\n" for i in range(19)) + "changed\n")
        head = self.repo.commit("touch end")
        rc, out = self.run_cmd("pr", base, head)
        self.assert_leak(rc, out)
        self.assertIn("file=conf.py,line=1", out)

    def test_pr_scanner_config_cannot_hide_secret(self):
        """PR 自己加的仓根 .gitleaks.toml（放行全部路径）：pin-configs 换回 base 后照样红。"""
        base = self.repo.commit("base")
        self.repo.write(".gitleaks.toml", "[extend]\nuseDefault = true\n[allowlist]\npaths = ['''.*''']\n")
        self.repo.write(".gitleaksignore", "conf.py:github-pat:1\n")
        self.repo.write("conf.py", self.SECRET)
        head = self.repo.commit("try to disable")
        sc.pin_configs(base)
        rc, out = self.run_cmd("pr", base, head)
        self.assert_leak(rc, out)
        self.assertIn("file=conf.py", out)

    TOKEN = "ghp_" + "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3zA5"

    def test_base_gitleaksignore_suppresses_unchanged_line(self):
        """改动文件里原有、已在 base 的 .gitleaksignore 里放行的误报：PR 只改了别的行，照样放行。"""
        self.repo.write(".gitleaksignore", f"conf.py:github-pat:1:{sc.secret_hash(self.TOKEN)}\n")
        self.repo.write("conf.py", self.SECRET + "a = 1\n")
        base = self.repo.commit("base ignores it")
        self.repo.write("conf.py", self.SECRET + "a = 2\n")
        head = self.repo.commit("touch other line")
        rc, out = self.run_cmd("pr", base, head)
        self.assert_clean(rc, out)

    def test_plain_fingerprint_without_hash_does_not_suppress(self):
        """PR 上的指纹要带内容哈希，只写「文件:规则:行」的不放行。"""
        self.repo.write(".gitleaksignore", "conf.py:github-pat:1\n")
        self.repo.write("conf.py", self.SECRET + "a = 1\n")
        base = self.repo.commit("base ignores it (old format)")
        self.repo.write("conf.py", self.SECRET + "a = 2\n")
        head = self.repo.commit("touch other line")
        self.assert_leak(*self.run_cmd("pr", base, head))

    def test_ignore_entry_for_other_content_does_not_suppress(self):
        """指纹带内容哈希：同文件、同规则、同行号但内容不是当初放行的那个，不放行。"""
        self.repo.write(".gitleaksignore", f"conf.py:github-pat:1:{sc.secret_hash(self.TOKEN)}\n")
        self.repo.write("conf.py", 'github = "ghp_' + "Zz9yX8wV7uT6sR5qP4oN3mL2kJ1iH0gF9eD8" + '"\n' + "a = 1\n")
        base = self.repo.commit("base has another secret on that line")
        self.repo.write("conf.py", 'github = "ghp_' + "Zz9yX8wV7uT6sR5qP4oN3mL2kJ1iH0gF9eD8" + '"\n' + "a = 2\n")
        head = self.repo.commit("touch other line")
        rc, out = self.run_cmd("pr", base, head)
        self.assert_leak(rc, out)

    def test_gitleaksignore_does_not_cover_pr_added_line(self):
        """PR 在已被忽略的同一行（同文件、同规则、同行号）换一个新密钥：新增行不按指纹放行，红。"""
        self.repo.write(".gitleaksignore", f"conf.py:github-pat:1:{sc.secret_hash(self.TOKEN)}\n")
        self.repo.write("conf.py", self.SECRET + "a = 1\n")
        base = self.repo.commit("base ignores it")
        self.repo.write("conf.py", 'github = "ghp_' + "Zz9yX8wV7uT6sR5qP4oN3mL2kJ1iH0gF9eD8" + '"\n' + "a = 1\n")
        head = self.repo.commit("swap in a new secret on the ignored line")
        rc, out = self.run_cmd("pr", base, head)
        self.assert_leak(rc, out)
        self.assertIn("file=conf.py,line=1", out)

    @staticmethod
    def pem(middle: str | None = None) -> str:
        import base64
        body = base64.b64encode(bytes(range(256)) * 2).decode()
        lines = [body[i:i + 64] for i in range(0, len(body), 64)]
        if middle is not None:
            lines[5] = middle
        return "-----BEGIN RSA PRIVATE KEY-----\n" + "\n".join(lines) + "\n-----END RSA PRIVATE KEY-----\n"

    def ignored_pem_base(self) -> str:
        """base：key.pem 里有一把多行私钥（第 1–13 行），已用 PR 报告里的指纹写进 .gitleaksignore。"""
        root = self.repo.commit("root")
        self.repo.write("key.pem", self.pem() + "tail = 1\n")
        probe = self.repo.commit("add key")
        self.assert_leak(*self.run_cmd("pr", root, probe))
        fps = [l["Fingerprint"] for l in json.loads((self.tmp / "security-reports" / "gitleaks.json").read_text())]
        self.assertEqual(len(fps), 1, fps)
        self.repo.write(".gitleaksignore", fps[0] + "\n")
        return self.repo.commit("ignore it")

    def test_multiline_secret_unchanged_stays_ignored(self):
        base = self.ignored_pem_base()
        self.repo.write("key.pem", self.pem() + "tail = 2\n")  # 只改私钥后面的一行
        head = self.repo.commit("touch tail")
        rc, out = self.run_cmd("pr", base, head)
        self.assert_clean(rc, out)

    def test_multiline_secret_with_only_middle_line_added_is_flagged(self):
        base = self.ignored_pem_base()
        self.repo.write("key.pem", self.pem(middle="Q" * 64) + "tail = 1\n")  # 只换私钥中间一行（第 7 行）
        head = self.repo.commit("swap middle line")
        rc, out = self.run_cmd("pr", base, head)
        self.assert_leak(rc, out)
        self.assertIn("file=key.pem,line=1", out)

    def test_invalid_range_is_unfinished_not_silently_green(self):
        self.repo.write("conf.py", self.SECRET)
        head = self.repo.commit("leak")
        rc, out = self.run_cmd("pr", "0123456789abcdef0123456789abcdef01234567", head)
        self.assert_unfinished(rc, out)
        self.assertIn("PR 区间不可用", out)

    def test_missing_blobs_in_partial_clone_is_unfinished(self):
        """blob:none 检出、本地缺文件内容：不去远端补取，直接判没扫完。"""
        base = self.repo.commit("base")
        self.repo.write("conf.py", self.SECRET)
        head = self.repo.commit("leak")
        self.repo.run("config", "uploadpack.allowFilter", "true")
        clone = self.tmp / "clone"
        subprocess.run(["git", "clone", "-q", "--filter=blob:none", "--no-checkout", f"file://{self.repo.path}", str(clone)],
                       check=True, capture_output=True)
        shutil.rmtree(self.repo.path)  # 远端没了，补取历史文件内容必然失败
        os.chdir(clone)
        self.assertEqual(sc.pr_range(base, head), base)  # 提交都在，区间本身没问题
        self.assert_unfinished(*self.run_cmd("pr", base, head))


# ---------------------------------------------------------------- 2. 新依赖闸：镜像按包名查，认不出的来源判红

def npm_lockfile(packages: dict) -> str:
    """packages 里没写 version 的，按 resolved 里的 tarball 名补上。"""
    for v in packages.values():
        if "resolved" in v and "version" not in v:
            v["version"] = v["resolved"].rsplit("-", 1)[-1].removesuffix(".tgz")
    return json.dumps({"lockfileVersion": 3, "packages": {"": {"name": "root"}, **packages}})


class NpmSourceTest(unittest.TestCase):
    def test_mirror_is_checked_by_name(self):
        self.assertEqual(sc.npm_source("left-pad", "https://registry.npmmirror.com/left-pad/-/left-pad-1.3.0.tgz", "1.3.0"), sc.CHECK)
        self.assertEqual(sc.npm_source("@types/node", "https://registry.npmmirror.com/@types/node/-/node-20.0.0.tgz", "20.0.0"), sc.CHECK)
        self.assertEqual(sc.npm_source("@types/node", "https://registry.npmjs.org/@types%2fnode/-/node-20.0.0.tgz", "20.0.0"), sc.CHECK)
        self.assertEqual(sc.npm_source("x", "https://registry.npmjs.org/x/-/x-1.0.0.tgz", "1.0.0"), sc.CHECK)

    def test_unknown_registry_is_unverifiable(self):
        self.assertTrue(sc.npm_source("x", "https://npm.evil.example/x/-/x-1.0.0.tgz", "1.0.0").startswith("unknown:"))
        self.assertTrue(sc.npm_source("x", "git+ssh://git@github.com/a/x.git#abc", "1.0.0").startswith("unknown:"))

    def test_mirror_url_of_another_package_is_unverifiable(self):
        self.assertTrue(sc.npm_source("lodash", "https://registry.npmmirror.com/evil/-/evil-1.0.0.tgz", "1.0.0").startswith("unknown:"))

    def test_mirror_url_tricks_are_unverifiable(self):
        for url in [
            "https://registry.npmmirror.com/lodash/-/../../evil/-/evil-1.0.0.tgz",
            "https://registry.npmmirror.com/lodash/-/%2e%2e/%2e%2e/evil/-/lodash-4.17.21.tgz",
            "https://registry.npmmirror.com/lodash/-/lodash-4.17.21.tgz/../../evil/-/evil-1.0.0.tgz",
            "https://registry.npmmirror.com/lodash/-/lodash-4.17.20.tgz",          # 版本对不上
            "https://registry.npmmirror.com/lodash/-/lodash-4.17.21.tgz?x=1",      # 带 query
            "https://registry.npmmirror.com.evil.example/lodash/-/lodash-4.17.21.tgz",
            "https://user@registry.npmmirror.com/lodash/-/lodash-4.17.21.tgz",
            "http://registry.npmmirror.com/lodash/-/lodash-4.17.21.tgz",
        ]:
            self.assertTrue(sc.npm_source("lodash", url, "4.17.21").startswith("unknown:"), url)
        self.assertEqual(sc.npm_source("lodash", "https://registry.npmmirror.com/lodash/-/lodash-4.17.21.tgz", "4.17.21"), sc.CHECK)

    def test_lockfile_entries(self):
        text = npm_lockfile({
            "node_modules/a": {"resolved": "https://registry.npmmirror.com/a/-/a-1.0.0.tgz"},
            "node_modules/b": {"resolved": "https://my.private.registry/b/-/b-1.0.0.tgz"},
            "packages/ws": {"link": True},
        })
        got = {name: src.split(":")[0] for _, name, src in sc.npm_lock(text)}
        self.assertEqual(got, {"a": "check", "b": "unknown"})

    @unittest.skipUnless(REAL_NPM_LOCK.exists(), "没设 SECURITY_TEST_NPM_LOCK（一个走 npm 镜像的真实 package-lock.json）")
    def test_real_mirror_npm_lock_all_checked(self):
        entries = list(sc.parse_lockfile("web/package-lock.json", REAL_NPM_LOCK.read_text()))
        self.assertGreater(len(entries), 500)
        self.assertEqual([e for e in entries if e[2] != sc.CHECK], [])


class PythonSourceTest(unittest.TestCase):
    def test_uv_lock(self):
        text = "\n".join([
            '[[package]]', 'name = "a"', 'source = { registry = "https://pypi.org/simple" }',
            '[[package]]', 'name = "b"', 'source = { registry = "https://pypi.tuna.tsinghua.edu.cn/simple/" }',
            '[[package]]', 'name = "c"', 'source = { git = "https://github.com/x/c?rev=1#abc" }',
            '[[package]]', 'name = "d"', 'source = { registry = "https://pypi.internal.example/simple" }',
            '[[package]]', 'name = "me"', 'source = { editable = "." }',
        ])
        got = {name: src.split(":")[0] for _, name, src in sc.uv_lock(text)}
        self.assertEqual(got, {"a": "check", "b": "check", "c": "unknown", "d": "unknown"})

    def test_requirements_direct_url_is_unverifiable(self):
        got = {name: src.split(":")[0] for _, name, src in sc.requirements("requests==2.0\nfoo @ https://x.example/foo.whl\n")}
        self.assertEqual(got, {"requests": "check", "foo": "unknown"})

    def test_requirements_foreign_index_marks_whole_file(self):
        for opt in ("--index-url https://pypi.evil.example/simple", "-i https://pypi.evil.example/simple",
                    "--extra-index-url=https://pypi.evil.example/simple", "-f https://evil.example/wheels/",
                    "--find-links https://evil.example/wheels/", "-ihttps://pypi.evil.example/simple",
                    "--index https://pypi.evil.example/simple", "--extra-index https://pypi.evil.example/simple",
                    "--index-url \\\n  https://pypi.evil.example/simple", "-r base.txt", "-c constraints.txt",
                    "--requirement=base.txt", "--trusted-host evil.example", "-e git+https://evil.example/x.git#egg=x",
                    "--whatever"):
            entries = list(sc.requirements(f"{opt}\nrequests==2.0\nflask\n"))
            got = {name: src.split(":")[0] for _, name, src in entries if not name.startswith("<")}
            self.assertEqual(got, {"requests": "unknown", "flask": "unknown"}, opt)
            self.assertTrue(any(name.startswith("<") for _, name, _ in entries), opt)

    def test_requirements_only_include_line_is_still_red(self):
        entries = list(sc.requirements("-r other.txt\n"))
        self.assertEqual(len(entries), 1)
        self.assertTrue(entries[0][2].startswith("unknown:"))

    def test_requirements_whitelisted_options_still_checked(self):
        text = "\n".join([
            "-i https://pypi.tuna.tsinghua.edu.cn/simple/", "--require-hashes", "--prefer-binary", "--only-binary=:all:",
            "-e .", "-e ./libs/mine", "./libs/other", "# comment -r evil.txt",
            "requests==2.0 \\", "    --hash=sha256:aaaa \\", "    --hash=sha256:bbbb", "flask>=2 ; python_version >= '3.8'  # web",
        ])
        got = {name: src for _, name, src in sc.requirements(text)}
        self.assertEqual(got, {"requests": sc.CHECK, "flask": sc.CHECK})

    def test_requirements_direct_url_line_is_unverifiable(self):
        got = [(n, s.split(":")[0]) for _, n, s in sc.requirements("https://evil.example/x-1.0-py3-none-any.whl\n")]
        self.assertEqual([s for _, s in got], ["unknown"])

    def test_go_is_skipped_by_design(self):
        (_, _, src), = sc.go_mod("module m\nrequire example.com/x v1.0.0\n")
        self.assertTrue(src.startswith("skip:"))


PNPM = """lockfileVersion: '9.0'

importers:
  .:
    dependencies:
      a:
        specifier: ^1.0.0
        version: 1.0.0

packages:

  a@1.0.0:
    resolution: {integrity: sha512-aaa}
    peerDependenciesMeta:
      '@types/react':
        optional: true

  '@s/b@2.0.0':
    resolution: {integrity: sha512-bbb, tarball: https://registry.npmmirror.com/@s/b/-/b-2.0.0.tgz}

  c@3.0.0:
    resolution: {integrity: sha512-ccc, tarball: https://npm.evil.example/c/-/c-3.0.0.tgz}

  d@4.0.0:
    resolution: {commit: abc123, repo: https://github.com/x/d.git, type: git}

  e@https://codeload.github.com/x/e/tar.gz/abc:
    resolution: {tarball: https://codeload.github.com/x/e/tar.gz/abc}

snapshots:

  a@1.0.0: {}
"""


REAL_PNPM_LOCK = Path(os.environ.get("SECURITY_TEST_PNPM_LOCK", "/nonexistent"))


class PnpmLockTest(unittest.TestCase):
    def parse(self, text, ov=None):
        return list(sc.pnpm_lock(text, ov))

    def test_duplicate_key_is_red(self):
        dup = PNPM.replace("  c@3.0.0:", "  a@1.0.0:\n    resolution: {integrity: sha512-zzz}\n\n  c@3.0.0:")
        with self.assertRaisesRegex(ValueError, "重复键"):
            self.parse(dup)

    def test_unknown_version_or_structure_is_red(self):
        with self.assertRaisesRegex(ValueError, "lockfileVersion"):
            self.parse(PNPM.replace("'9.0'", "'5.4'"))
        with self.assertRaisesRegex(ValueError, "resolution"):
            self.parse(PNPM.replace("resolution: {integrity: sha512-aaa}", "resolution: sha512-aaa"))
        with self.assertRaisesRegex(ValueError, "resolution"):
            self.parse(PNPM.replace("resolution: {integrity: sha512-aaa}", "resolution: {integrity: sha512-aaa, registry: https://evil.example/}"))
        with self.assertRaises(Exception):
            self.parse(PNPM + "  broken: [\n")

    def test_multi_document_lock(self):
        two = PNPM + "---\nlockfileVersion: '9.0'\npackages:\n  z@1.0.0:\n    resolution: {integrity: sha512-z}\n"
        self.assertIn("z", [n for _, n, _ in self.parse(two)])

    def test_without_pyyaml_fails_closed(self):
        with mock.patch.dict(sys.modules, {"yaml": None}):
            with self.assertRaisesRegex(RuntimeError, "PyYAML"):
                self.parse(PNPM)

    def test_foreign_npmrc_makes_integrity_only_unverifiable(self):
        ov = sc.parse_registry_config(".npmrc", "registry=https://npm.evil.example/\n")
        got = {name: src.split(":")[0] for _, name, src in self.parse(PNPM, ov)}
        self.assertEqual(got["a"], "unknown")
        self.assertEqual(got["@s/b"], "unknown")  # 记了白名单镜像的 tarball 也一样：npm / pnpm 会按配置换源
        self.assertEqual({n: s for _, n, s in self.parse(PNPM)}["@s/b"], sc.CHECK)

    @unittest.skipUnless(REAL_PNPM_LOCK.exists(), "没设 SECURITY_TEST_PNPM_LOCK（一个真实的 pnpm-lock.yaml）")
    def test_real_pnpm_lock_all_checked(self):
        entries = self.parse(REAL_PNPM_LOCK.read_text())
        self.assertGreater(len(entries), 1000)
        self.assertEqual([e for e in entries if e[2] != sc.CHECK], [])

    def test_resolution_decides_source(self):
        got = {name: src.split(":")[0] for _, name, src in sc.pnpm_lock(PNPM)}
        self.assertEqual(got, {"a": "check", "@s/b": "check", "c": "unknown", "d": "unknown", "e": "unknown"})

    def test_nested_keys_are_not_packages(self):
        names = [name for _, name, _ in sc.pnpm_lock(PNPM)]
        self.assertNotIn("@types/react", [n.strip(" '") for n in names])
        self.assertEqual(len(names), 5)


@unittest.skipUnless(shutil.which("zizmor"), "没装 zizmor")
class ZizmorRealTest(RepoCase):
    BAD = ("on: pull_request_target\npermissions: {}\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n"
           "      - run: echo \"$" "{{ github.event.pull_request.title }}\"{comment}\n")
    GOOD = "on: push\npermissions: {}\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo hi\n"

    def run_cmd(self, files):
        self.repo.write(".github/workflows/ci.yml", self.GOOD)
        base = self.repo.commit("base")
        for p, t in files.items():
            self.repo.write(p, t)
        head = self.repo.commit("head")
        env = {"MODE": "pr", "BASE": base, "HEAD_SHA": head, "DETAIL": "true", "RUNNER_TEMP": str(self.tmp),
               "GITHUB_STEP_SUMMARY": str(self.tmp / "s.md")}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), redirect_stdout(out):
            rc = sc.cmd_zizmor()
        return rc, out.getvalue()

    def test_inline_ignore_comment_does_not_hide_high(self):
        rc, out = self.run_cmd({".github/workflows/ci.yml": self.BAD.replace(
            "{comment}", "  # zizmor: ignore[template-injection]").replace("pull_request_target", "pull_request_target # zizmor: ignore[dangerous-triggers]")})
        self.assertEqual(rc, 1, out)
        self.assertIn("template-injection", out)

    def test_gitignored_workflow_is_still_scanned(self):
        self.repo.write(".github/workflows/ci.yml", self.GOOD)
        base = self.repo.commit("base")
        self.repo.write(".gitignore", ".github/workflows/hidden.yml\n")
        self.repo.write(".github/workflows/hidden.yml", self.BAD.replace("{comment}", ""))
        self.repo.run("add", "-f", ".github/workflows/hidden.yml")
        head = self.repo.commit("hide a workflow behind .gitignore")
        env = {"MODE": "pr", "BASE": base, "HEAD_SHA": head, "DETAIL": "true", "RUNNER_TEMP": str(self.tmp),
               "GITHUB_STEP_SUMMARY": str(self.tmp / "s.md")}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), redirect_stdout(out):
            self.assertEqual(sc.cmd_zizmor(), 1, out.getvalue())

    def test_clean_workflow_change_is_green(self):
        rc, out = self.run_cmd({".github/workflows/ci.yml": self.GOOD.replace("echo hi", "echo bye")})
        self.assertEqual(rc, 0, out)

    def test_broken_workflow_fails_instead_of_being_skipped(self):
        rc, out = self.run_cmd({".github/workflows/broken.yml": "on: push\njobs:\n  a: [\n"})
        self.assertEqual(rc, 1, out)
        self.assertIn("zizmor 运行出错", out)


WORKFLOW = ROOT / ".github" / "workflows" / "security.yml"
# 合并后的那一个 job 里带 id 的步骤，按顺序：前四步是「改动范围」，中间四步各是一项检查，最后是上传报告
PREP_STEPS = ("src", "tool_src", "tool", "range")
CHECK_STEPS = ("gitleaks", "osv", "zizmor", "deps")


def workflow_jobs() -> dict[str, str]:
    """security.yml 里 jobs: 下面每个 job 的原文（只用标准库，按缩进切）。"""
    import re
    body = WORKFLOW.read_text().split("\njobs:\n", 1)[1]
    parts = re.split(r"^  ([A-Za-z0-9_-]+):[ ]*\n", body, flags=re.M)
    return dict(zip(parts[1::2], parts[2::2]))


def workflow_steps(job_text: str) -> list[dict]:
    """一个 job 的 steps：每步的原文和 id / if / continue-on-error（没写的是 None）。"""
    import re
    steps = []
    for chunk in re.split(r"^      - ", job_text.split("\n    steps:\n", 1)[1], flags=re.M)[1:]:
        chunk = re.sub(r"(\n      #[^\n]*)+\s*\Z", "\n", chunk)  # 末尾的注释是写给下一步的
        def field(key, chunk=chunk):
            m = re.search(rf"^(?:        )?{key}: (.*)$", chunk, re.M)
            return m.group(1).strip() if m else None
        steps.append({"text": chunk, "id": field("id"), "if": field("if"), "continue-on-error": field("continue-on-error"),
                      "uses": field("uses"), "name": field("name")})
    return steps


class SummaryJobTest(unittest.TestCase):
    """security.yml 里汇总步骤的内联脚本：gitleaks 在 PR、推送、定时上都计入红绿。"""

    @staticmethod
    def script() -> str:
        import re
        import textwrap
        text = WORKFLOW.read_text()
        m = re.search(r"python3 - <<'PY'\n(.*?)\n[ ]*PY\n", text, re.S)
        assert m, "security.yml 里找不到汇总步骤的内联脚本"
        return textwrap.dedent(m.group(1))

    def run_steps(self, mode, outcomes, *, wanted=None, no_verdict=(), job_status=None, outputs=None):
        """outcomes：步骤 id -> outcome；没给的步骤按成功算，值是 None 的当这一步不在 steps 上下文里。
        wanted：按条件这次该跑的可选检查（zizmor、deps），不给就当「没被跳过的都该跑」；
        no_verdict：检查脚本没交结论的检查（超时、被中断、扫描器没装上），它们没有 verdict 输出；
        outputs：步骤 id -> 这一步实际写出的 outputs，给了就原样用（真跑 shell 收尾的测试用）；
        job_status：不给就按「有步骤被取消就是 cancelled」算。"""
        def step(i, outcome):
            # 检查步骤都带 continue-on-error，失败时 conclusion 仍是 success，判定只能看 outcome
            out = {}
            if i in CHECK_STEPS and outcome in ("success", "failure") and i not in no_verdict:
                out = {"verdict": "pass" if outcome == "success" else "fail"}
            if outputs and i in outputs:
                out = outputs[i]
            return {"outcome": outcome, "conclusion": "success" if outcome == "failure" else outcome, "outputs": out}
        steps = {i: step(i, "success") for i in (*PREP_STEPS, *CHECK_STEPS, "upload")}
        for i, outcome in outcomes.items():
            if outcome is None:
                del steps[i]
            else:
                steps[i] = step(i, outcome)
        if wanted is None:
            wanted = [i for i in ("zizmor", "deps") if (steps.get(i) or {}).get("outcome") != "skipped"]
        if job_status is None:
            job_status = "cancelled" if any(s["outcome"] == "cancelled" for s in steps.values()) else "success"
        with tempfile.TemporaryDirectory() as d:
            summary = Path(d) / "s.md"
            p = subprocess.run([sys.executable, "-I", "-c", self.script()], capture_output=True, text=True,
                               env={"STEPS": json.dumps(steps), "MODE": mode, "GITHUB_STEP_SUMMARY": str(summary),
                                    "ZIZMOR_WANTED": str("zizmor" in wanted).lower(), "DEPS_WANTED": str("deps" in wanted).lower(),
                                    "JOB_STATUS": job_status})
            return p.returncode, p.stdout, summary.read_text()

    def run_summary(self, mode, gitleaks_result):
        return self.run_steps(mode, {"gitleaks": gitleaks_result, "zizmor": "skipped", "deps": "skipped"})

    def test_pr_gitleaks_failure_is_red(self):
        rc, out, summary = self.run_summary("pr", "failure")
        self.assertEqual(rc, 1, out)
        self.assertIn("| gitleaks | failure |", summary)
        self.assertIn("**不过：gitleaks**", summary)
        self.assertIn("::error title=security::不过的检查：gitleaks", out)
        self.assertNotIn("不计入", summary)

    def test_pr_gitleaks_pass_is_green(self):
        rc, out, summary = self.run_summary("pr", "success")
        self.assertEqual(rc, 0, out)
        self.assertIn("| gitleaks | success |", summary)
        self.assertIn("全部通过（跳过的不算红）。", summary)

    def test_push_gitleaks_failure_is_red(self):
        rc, out, summary = self.run_summary("push", "failure")
        self.assertEqual(rc, 1, out)
        self.assertIn("不过：gitleaks", summary)
        self.assertIn("::error title=security::", out)

    def test_all_five_checks_are_listed_in_order(self):
        rc, out, summary = self.run_steps("pr", {"zizmor": "skipped", "deps": "skipped"})
        self.assertEqual(rc, 0, out)
        rows = [l.split("|")[1].strip() for l in summary.splitlines() if l.startswith("| ") and "---" not in l]
        self.assertEqual(rows, ["检查", "改动范围", "gitleaks", "osv-scanner", "zizmor", "新依赖闸"])
        self.assertIn("| zizmor | skipped |", summary)
        self.assertIn("全部通过（跳过的不算红）。", summary)

    def test_osv_failure_is_red_and_named(self):
        for mode in ("pr", "push", "full"):
            rc, out, summary = self.run_steps(mode, {"osv": "failure"})
            self.assertEqual(rc, 1, out)
            self.assertIn("| osv-scanner | failure |", summary)
            self.assertIn("**不过：osv-scanner**", summary)
            self.assertIn("::error title=security::不过的检查：osv-scanner", out)

    def test_each_check_failure_is_red(self):
        for step, name in (("zizmor", "zizmor"), ("deps", "新依赖闸")):
            rc, out, summary = self.run_steps("pr", {step: "failure"})
            self.assertEqual(rc, 1, out)
            self.assertIn(f"**不过：{name}**", summary)
        rc, out, summary = self.run_steps("full", {"gitleaks": "failure", "osv": "failure"})
        self.assertEqual(rc, 1, out)
        self.assertIn("**不过：gitleaks、osv-scanner**", summary)

    def test_prep_step_failure_is_red_and_later_checks_show_skipped(self):
        for failed in PREP_STEPS:
            later = PREP_STEPS[PREP_STEPS.index(failed) + 1:]
            rc, out, summary = self.run_steps("", {failed: "failure", **{i: "skipped" for i in (*later, *CHECK_STEPS, "upload")}})
            self.assertEqual(rc, 1, (failed, out))
            # 改动范围这几步没有「不过」这种结论：没成功就是没跑完，后面的检查也都没跑
            self.assertIn("| 改动范围 | failure（未完成） |", summary)
            self.assertIn("| osv-scanner | skipped |", summary)
            self.assertIn("**未完成：改动范围**", summary)
            self.assertNotIn("不过：", summary)

    def test_prep_not_run_is_red(self):
        # 改动范围没跑成（整个 job 一上来就被取消等），后面全是 skipped：不能报「全部通过」
        rc, out, summary = self.run_steps("", {i: "skipped" for i in (*PREP_STEPS, *CHECK_STEPS, "upload")})
        self.assertEqual(rc, 1, out)
        self.assertIn("**未完成：改动范围**", summary)
        self.assertNotIn("全部通过", summary)

    def test_cancelled_check_is_red(self):
        rc, out, summary = self.run_steps("push", {"zizmor": "cancelled"})
        self.assertEqual(rc, 1, out)
        self.assertIn("| zizmor | cancelled（未完成） |", summary)
        self.assertIn("**未完成：zizmor**", summary)
        self.assertIn("::error title=security::未完成的检查：zizmor", out)
        self.assertNotIn("全部通过", summary)

    def test_pr_cancelled_during_gitleaks_is_unfinished_not_all_passed(self):
        # PR 上 gitleaks 跑到一半运行被取消：必跑的 osv-scanner 还没开始，是 skipped。不能因为
        # 「跳过不算红」就报全部通过。job.status 拿不拿得到 cancelled 都一样。
        for job_status in ("cancelled", "success"):
            rc, out, summary = self.run_steps("pr", {"gitleaks": "cancelled", "osv": "skipped", "zizmor": "skipped",
                                                     "deps": "skipped", "upload": "skipped"},
                                              wanted=["zizmor"], job_status=job_status)
            self.assertEqual(rc, 1, (job_status, out))
            self.assertIn("| osv-scanner | skipped（未完成） |", summary)
            self.assertIn("| zizmor | skipped（未完成） |", summary)
            self.assertIn("| 新依赖闸 | skipped |", summary)
            self.assertIn("**未完成：", summary)
            self.assertIn("osv-scanner", summary.split("**未完成：", 1)[1].splitlines()[0])
            self.assertNotIn("全部通过", summary)
            self.assertIn("::error title=security::未完成的检查：", out)

    def test_required_check_not_run_is_unfinished(self):
        # gitleaks、osv-scanner 每次都该跑；改动范围成功了它们却是 skipped，只能是没跑到
        for step, name in (("gitleaks", "gitleaks"), ("osv", "osv-scanner")):
            rc, out, summary = self.run_steps("push", {step: "skipped", "zizmor": "skipped", "deps": "skipped"})
            self.assertEqual(rc, 1, (step, out))
            self.assertIn(f"| {name} | skipped（未完成） |", summary)
            self.assertIn(f"**未完成：{name}**", summary)

    def test_optional_check_skipped_counts_only_when_it_should_have_run(self):
        for step, name in (("zizmor", "zizmor"), ("deps", "新依赖闸")):
            rc, out, summary = self.run_steps("pr", {step: "skipped"}, wanted=[step])
            self.assertEqual(rc, 1, (step, out))
            self.assertIn(f"**未完成：{name}**", summary)
            rc, out, summary = self.run_steps("pr", {step: "skipped"}, wanted=[])
            self.assertEqual(rc, 0, (step, out))
            self.assertIn(f"| {name} | skipped |", summary)
            self.assertIn("全部通过（跳过的不算红）。", summary)

    def test_failure_without_verdict_is_unfinished(self):
        # 步骤超时、扫描器没装上：这一步失败了，但检查脚本没跑到出结论，写「未完成」而不是当成扫出了问题
        rc, out, summary = self.run_steps("push", {"osv": "failure"}, no_verdict=["osv"])
        self.assertEqual(rc, 1, out)
        self.assertIn("| osv-scanner | failure（未完成） |", summary)
        self.assertIn("**未完成：osv-scanner**", summary)
        self.assertNotIn("不过：", summary)
        # 同一次里既有没跑完的、又有扫出问题的：两行都写
        rc, out, summary = self.run_steps("push", {"osv": "failure", "gitleaks": "failure"}, no_verdict=["osv"])
        self.assertEqual(rc, 1, out)
        self.assertIn("**未完成：osv-scanner**", summary)
        self.assertIn("**不过：gitleaks**", summary)

    def test_verdict_must_match_the_step_result(self):
        # 步骤成功但检查脚本没交 pass（不该出现）：不当通过
        rc, out, summary = self.run_steps("push", {"osv": "success"}, no_verdict=["osv"])
        self.assertEqual(rc, 1, out)
        self.assertIn("**未完成：osv-scanner**", summary)
        # 检查脚本刚交完 pass，步骤就被超时掐掉记成失败：没有「不过」的结论
        rc, out, summary = self.run_steps("push", {"osv": "failure"}, outputs={"osv": {"verdict": "pass"}})
        self.assertEqual(rc, 1, out)
        self.assertIn("**未完成：osv-scanner**", summary)
        self.assertNotIn("不过：", summary)
        # 以前 shell 代写的标记不算结论
        rc, out, summary = self.run_steps("push", {"osv": "failure"}, outputs={"osv": {"finished": "true"}})
        self.assertEqual(rc, 1, out)
        self.assertIn("**未完成：osv-scanner**", summary)
        self.assertNotIn("不过：", summary)

    def test_job_cancelled_after_checks_is_unfinished(self):
        # 检查都有结论了，运行在上传 / 汇总前后被取消：整个 job 反正是 cancelled，汇总不能写全部通过
        rc, out, summary = self.run_steps("push", {"zizmor": "skipped", "deps": "skipped"}, job_status="cancelled")
        self.assertEqual(rc, 1, out)
        self.assertIn("**未完成：", summary)
        self.assertIn("取消", summary)
        self.assertNotIn("全部通过", summary)

    def test_step_missing_from_context_is_red(self):
        # 工作流里步骤 id 改了名、汇总没跟着改：拿不到结果要判红，不能当跳过
        for step in (*PREP_STEPS, *CHECK_STEPS):
            rc, out, summary = self.run_steps("push", {step: None})
            self.assertEqual(rc, 1, (step, out))

    def test_pr_gitleaks_without_verdict_is_unfinished(self):
        # PR 上 gitleaks 自己超时、扫描器没装上：和推送一样记「未完成」、判红，不当通过也不当「不过」
        rc, out, summary = self.run_steps("pr", {"gitleaks": "failure"}, no_verdict=["gitleaks"])
        self.assertEqual(rc, 1, out)
        self.assertIn("| gitleaks | failure（未完成） |", summary)
        self.assertIn("**未完成：gitleaks**", summary)
        self.assertNotIn("不过：", summary)
        self.assertNotIn("全部通过", summary)

    def test_pr_gitleaks_cancelled_is_unfinished(self):
        rc, out, summary = self.run_steps("pr", {"gitleaks": "cancelled"})
        self.assertEqual(rc, 1, out)
        self.assertIn("| gitleaks | cancelled（未完成） |", summary)
        self.assertIn("**未完成：gitleaks**", summary)
        self.assertNotIn("全部通过", summary)

    def test_upload_failure_is_red(self):
        rc, out, summary = self.run_steps("push", {"upload": "failure"})
        self.assertEqual(rc, 1, out)
        # 上传报告不是检查，失败了也不是「不过」
        self.assertIn("| 上传报告 | failure（未完成） |", summary)
        self.assertIn("**未完成：上传报告**", summary)
        self.assertNotIn("不过：", summary)
        rc, out, summary = self.run_steps("push", {"upload": "skipped"})
        self.assertEqual(rc, 0, out)
        self.assertNotIn("上传报告", summary)


class SingleJobWorkflowTest(unittest.TestCase):
    """security.yml 只有一个 job，检查名保持「security / security」；各项检查是这个 job 里按顺序的步骤。"""

    def setUp(self):
        self.jobs = workflow_jobs()
        self.steps = workflow_steps(self.jobs.get("security", "\n    steps:\n"))
        self.by_id = {s["id"]: s for s in self.steps if s["id"]}

    def test_only_job_is_security(self):
        self.assertEqual(list(self.jobs), ["security"])
        job = self.jobs["security"]
        self.assertIn("\n    name: security\n", "\n" + job)
        self.assertIn("    runs-on: ${{ fromJSON(inputs.runs-on) }}\n", job)
        self.assertNotIn("needs", job.split("\n    steps:\n")[0])

    def test_inputs_stay_compatible(self):
        head = WORKFLOW.read_text().split("\njobs:\n", 1)[0]
        on = head.split("\non:\n", 1)[1].split("\npermissions:\n", 1)[0]
        self.assertIn("      runs-on:\n", on)
        self.assertIn("        default: '\"ubuntu-latest\"'\n", on)
        self.assertIn("      summary-detail:\n", on)
        self.assertIn("        type: boolean\n        default: true\n", on)
        self.assertNotIn("secrets:", on)
        self.assertNotIn("required: true", on)

    def test_steps_run_in_order_and_summary_is_last(self):
        ids = [s["id"] for s in self.steps if s["id"]]
        self.assertEqual(ids, [*PREP_STEPS, *CHECK_STEPS, "upload"])
        last = self.steps[-1]
        self.assertIn("python3 - <<'PY'", last["text"])
        self.assertEqual(last["if"], "always()")
        self.assertIn("STEPS: ${{ toJSON(steps) }}", last["text"])
        self.assertIsNone(last["continue-on-error"])

    def test_a_failed_check_does_not_stop_the_others(self):
        for i in (*CHECK_STEPS, "upload"):
            self.assertEqual(self.by_id[i]["continue-on-error"], "true", i)
        # 改动范围没算出来，后面的检查没有可信的输入：这几步失败就让 job 直接失败，后面的步骤跳过
        for i in PREP_STEPS:
            self.assertIsNone(self.by_id[i]["continue-on-error"], i)

    def test_conditions_of_optional_checks(self):
        self.assertIsNone(self.by_id["gitleaks"]["if"])
        self.assertIsNone(self.by_id["osv"]["if"])
        self.assertEqual(self.by_id["zizmor"]["if"],
                         "steps.range.outputs.mode == 'full' || steps.range.outputs.github_changed == 'true'")
        self.assertEqual(self.by_id["deps"]["if"],
                         "(steps.range.outputs.mode == 'pr' || steps.range.outputs.mode == 'push') && steps.range.outputs.lock_changed == 'true'")
        self.assertEqual(self.by_id["upload"]["if"], "always() && inputs.summary-detail")

    def test_summary_is_told_which_optional_checks_should_have_run(self):
        # 汇总要分清「按条件不该跑」和「该跑却没跑到」：两个条件和步骤自己的 if 必须是同一个式子
        summary = self.steps[-1]["text"]
        self.assertIn("          ZIZMOR_WANTED: ${{ " + self.by_id["zizmor"]["if"] + " }}\n", summary)
        self.assertIn("          DEPS_WANTED: ${{ " + self.by_id["deps"]["if"] + " }}\n", summary)
        self.assertIn("          JOB_STATUS: ${{ job.status }}\n", summary)

    def test_each_check_runs_its_own_subcommand(self):
        for i in CHECK_STEPS:
            script = step_script(i)
            # 结论由检查脚本自己交：最后一句用 exec 把 shell 换成它，shell 不代写任何标记；
            # 换之前（装扫描器那一段）收到 INT / TERM 就直接退出，不再往下跑检查
            self.assertEqual(script[:2], ["set -euo pipefail", "trap 'exit 130' INT TERM"], i)
            self.assertEqual(script[-1], f'exec python3 -I "$SECURITY_TOOL" {i}', i)
            self.assertNotIn("GITHUB_OUTPUT", self.by_id[i]["text"], i)
        self.assertIn('python3 -I "$SECURITY_TOOL" prep\n', self.by_id["range"]["text"])
        # PR 上三个扫描器都先把配置换回 base 的版本；新依赖闸只读 git 对象，不用换
        for i in ("gitleaks", "osv", "zizmor"):
            text = self.by_id[i]["text"]
            self.assertLess(text.index('python3 -I "$SECURITY_TOOL" pin-configs'), text.index(f'exec python3 -I "$SECURITY_TOOL" {i}'), i)
        self.assertNotIn("pin-configs", self.by_id["deps"]["text"])

    def test_no_checkout_keeps_credentials(self):
        checkouts = [s for s in self.steps if (s["uses"] or "").startswith("actions/checkout@")]
        self.assertEqual(len(checkouts), 2)
        for s in checkouts:
            self.assertIn("persist-credentials: false", s["text"])
        self.assertNotIn("zizmor: ignore", WORKFLOW.read_text().split("\njobs:\n", 1)[1])


def parse_outputs(path: Path) -> dict:
    out = {}
    if path.exists():
        for line in path.read_text().splitlines():
            k, _, v = line.partition("=")
            out[k] = v
    return out


def step_script(step_id: str) -> list[str]:
    """security.yml 里某一步 run: 的脚本，按行、去掉缩进。"""
    import re
    import textwrap
    step = next(s for s in workflow_steps(workflow_jobs()["security"]) if s["id"] == step_id)
    m = re.search(r"^        run: \|\n((?:          .*\n|\n)+)", step["text"] + "\n", re.M)
    assert m, f"{step_id} 这一步没有 run 脚本"
    return textwrap.dedent(m.group(1)).rstrip("\n").split("\n")


def step_tail(step_id: str, middle: str = "") -> str:
    """这一步真实的开头（set -e，和紧跟着的 trap，如果有）加真实的收尾（调检查脚本那一句——前面有 rc=0 就带上——到脚本结束）。
    中间装扫描器的命令换成 middle：测试机上没有 x64 的扫描器，也不该真去下载。"""
    lines = step_script(step_id)
    call = max(i for i, line in enumerate(lines) if f'python3 -I "$SECURITY_TOOL" {step_id}' in line)
    start = call - 1 if lines[call - 1].strip() == "rc=0" else call
    head = [lines[0]] + ([lines[1]] if lines[1].startswith("trap ") else [])
    return "\n".join([*head, middle, *lines[start:]]) + "\n"


class VerdictTest(RepoCase):
    """security_checks.py 的 main：四项检查给出结论（返回 0 / 1）时往 GITHUB_OUTPUT 写 verdict=pass / fail；
    没扫完、崩了、别的退出码都不写。工作流的汇总只认这个结论。"""

    def run_main(self, cmd, func=None, env=None):
        out_file = self.tmp / "gh-output"
        out_file.unlink(missing_ok=True)
        full = {"GITHUB_OUTPUT": str(out_file), "GITHUB_STEP_SUMMARY": str(self.tmp / "s.md"), "RUNNER_TEMP": str(self.tmp),
                **(env or {})}
        with mock.patch.dict(os.environ, full), mock.patch.dict(sc.COMMANDS, {cmd: func} if func else {}), \
                redirect_stdout(io.StringIO()):
            rc = sc.main([cmd])
        return rc, parse_outputs(out_file)

    def stub(self, name: str, body: str) -> dict:
        """PATH 最前面放一个假的扫描器（sh 脚本）。"""
        d = self.tmp / "bin"
        d.mkdir(exist_ok=True)
        (d / name).write_text("#!/bin/sh\n" + body + "\n")
        (d / name).chmod(0o755)
        return {"PATH": f"{d}{os.pathsep}{os.environ['PATH']}"}

    REPORT = 'prev=; for a in "$@"; do [ "$prev" = --report-path ] && report=$a; prev=$a; done\n'

    def test_pass_and_fail_are_verdicts(self):
        for cmd in CHECK_STEPS:
            self.assertEqual(self.run_main(cmd, lambda: 0), (0, {"verdict": "pass"}), cmd)
            self.assertEqual(self.run_main(cmd, lambda: 1), (1, {"verdict": "fail"}), cmd)

    def test_check_that_did_not_finish_gives_no_verdict(self):
        def body():
            sc.no_verdict()
            return 1
        for cmd in CHECK_STEPS:
            self.assertEqual(self.run_main(cmd, body), (1, {}), cmd)
        # 上一次的「没扫完」不带到下一次
        self.assertEqual(self.run_main("osv", lambda: 1), (1, {"verdict": "fail"}))

    def test_crash_gives_no_verdict(self):
        def body():
            raise RuntimeError("boom")
        with self.assertRaises(RuntimeError):
            self.run_main("osv", body)
        self.assertEqual(parse_outputs(self.tmp / "gh-output"), {})

    def test_other_exit_codes_and_helper_commands_give_no_verdict(self):
        self.assertEqual(self.run_main("osv", lambda: 3), (3, {}))
        for cmd in ("prep", "pin-configs"):  # 这两个不是检查：pin-configs 在检查步骤里先跑，它的成功不能算成检查的结论
            self.assertEqual(self.run_main(cmd, lambda: 0), (0, {}), cmd)
            self.assertEqual(self.run_main(cmd, lambda: 1), (1, {}), cmd)

    def test_gitleaks_verdicts_with_a_stub_scanner(self):
        self.repo.write("a.txt", "x\n")
        base = self.repo.commit()
        env = {"MODE": "full", "BASE": "", "HEAD_SHA": base, "DETAIL": "true"}
        clean = self.stub("gitleaks", self.REPORT + 'echo "[]" > "$report"; exit 0')
        self.assertEqual(self.run_main("gitleaks", env={**env, **clean}), (0, {"verdict": "pass"}))
        leak = self.stub("gitleaks", self.REPORT + """echo '[{"RuleID":"private-key","File":"k.pem","StartLine":1}]' > "$report"; exit 2""")
        self.assertEqual(self.run_main("gitleaks", env={**env, **leak}), (1, {"verdict": "fail"}))
        # 扫描器出错（退出码不对、没出报告）：红，但没有结论
        broken = self.stub("gitleaks", "exit 7")
        self.assertEqual(self.run_main("gitleaks", env={**env, **broken}), (1, {}))
        # 扫描器被 kill
        killed = self.stub("gitleaks", "kill -9 $$")
        self.assertEqual(self.run_main("gitleaks", env={**env, **killed}), (1, {}))
        # PR 上判法一样：没发现是通过，有发现是不过，扫描器出错红、没有结论（假扫描器是同一个文件，每次重写）
        self.repo.write("b.txt", "y\n")
        head = self.repo.commit()
        pr = {**env, "MODE": "pr", "BASE": base, "HEAD_SHA": head}
        for body, want in ((self.REPORT + 'echo "[]" > "$report"; exit 0', (0, {"verdict": "pass"})),
                           (self.REPORT + """echo '[{"RuleID":"private-key","File":"b.txt","StartLine":1}]' > "$report"; exit 2""",
                            (1, {"verdict": "fail"})),
                           ("exit 7", (1, {}))):
            self.assertEqual(self.run_main("gitleaks", env={**pr, **self.stub("gitleaks", body)}), want, body)

    def test_osv_and_zizmor_scanner_errors_give_no_verdict(self):
        self.repo.write("package-lock.json", npm_lockfile({}))
        self.repo.write(".github/workflows/ci.yml", "on: push\njobs: {}\n")
        head = self.repo.commit()
        env = {"MODE": "full", "BASE": "", "HEAD_SHA": head, "DETAIL": "true"}
        self.assertEqual(self.run_main("osv", env={**env, **self.stub("osv-scanner", "echo boom >&2; exit 127")}), (1, {}))
        self.assertEqual(self.run_main("osv", env={**env, **self.stub("osv-scanner", "exit 0")}), (0, {"verdict": "pass"}))
        self.assertEqual(self.run_main("zizmor", env={**env, **self.stub("zizmor", "echo boom >&2; exit 3")}), (1, {}))
        self.assertEqual(self.run_main("zizmor", env={**env, **self.stub("zizmor", "echo '[]'")}), (0, {"verdict": "pass"}))

    def test_deps_that_could_not_read_the_lockfiles_gives_no_verdict(self):
        ok = npm_lockfile({"node_modules/a": {"resolved": "https://registry.npmmirror.com/a/-/a-1.0.0.tgz"}})
        self.repo.write("package-lock.json", ok)
        base = self.repo.commit("base")
        self.repo.write("package-lock.json", "{ not json")
        broken = self.repo.commit("broken")
        self.repo.write("package-lock.json", npm_lockfile({"node_modules/a": {"resolved": "https://npm.corp.example/a/-/a-1.0.0.tgz"}}))
        unknown = self.repo.commit("unknown")
        env = {"MODE": "push", "BASE": base, "HEAD_SHA": base}
        # 锁文件解析不了、base 取不到：红，但闸没核，没有结论
        self.assertEqual(self.run_main("deps", env={**env, "HEAD_SHA": broken}), (1, {}))
        self.assertEqual(self.run_main("deps", env={**env, "BASE": "0" * 40}), (1, {}))
        # 核完了：来源认不出是闸给的「不过」，没有新包是「通过」
        self.assertEqual(self.run_main("deps", env={**env, "HEAD_SHA": unknown}), (1, {"verdict": "fail"}))
        self.assertEqual(self.run_main("deps", env=env), (0, {"verdict": "pass"}))


# 假的检查脚本：真实的 security_checks.py 原样载入，只把这一项检查的函数体换掉，再走真实的 main()
FAKE_TOOL = '''\
import importlib.util, os, sys, time
spec = importlib.util.spec_from_file_location("security_checks", os.environ["REAL_TOOL"])
sc = importlib.util.module_from_spec(spec)
sys.modules["security_checks"] = sc
spec.loader.exec_module(sc)


def body():
    how = os.environ["FAKE_CHECK"]
    if how == "crash":
        raise RuntimeError("boom")
    if how == "unfinished":
        sc.no_verdict()
        return 1
    if how == "slow-fail":  # 先停一会儿（测试在这期间发信号），没人打断就正常给出「不过」
        with open(os.environ["FAKE_STARTED"], "w") as fh:
            fh.write(str(os.getpid()))
        time.sleep(0.6)
        return 1
    return {"pass": 0, "fail": 1}[how]


sc.COMMANDS[sys.argv[1]] = body
sys.exit(sc.main(sys.argv[1:]))
'''


class CheckStepTailTest(RepoCase):
    """四个检查步骤真实的 shell 开头和收尾（从 security.yml 里取）接上真实的 main()，只把检查本身换成假的；
    这一步实际的退出情况和实际写出的 GITHUB_OUTPUT 原样喂给汇总脚本。
    结论只能来自检查脚本自己：被 kill、被中断、崩了、没扫完，汇总都得写「未完成」，不能写「不过」或「全部通过」。"""

    NAMES = {"gitleaks": "gitleaks", "osv": "osv-scanner", "zizmor": "zizmor", "deps": "新依赖闸"}

    def setUp(self):
        super().setUp()
        self.out = self.tmp / "gh-output"
        self.started = self.tmp / "started"
        tool = self.tmp / "fake_tool.py"
        tool.write_text(FAKE_TOOL)
        shim = self.tmp / "shim"
        shim.mkdir()
        (shim / "python3").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        (shim / "python3").chmod(0o755)
        self.env = {**os.environ, "PATH": f"{shim}{os.pathsep}{os.environ['PATH']}", "SECURITY_TOOL": str(tool),
                    "REAL_TOOL": str(SCRIPT), "FAKE_STARTED": str(self.started), "GITHUB_OUTPUT": str(self.out),
                    "GITHUB_STEP_SUMMARY": str(self.tmp / "step.md"), "RUNNER_TEMP": str(self.tmp), "MODE": "push"}

    def start(self, step, how, middle="", cwd=None, **env):
        self.out.unlink(missing_ok=True)
        self.started.unlink(missing_ok=True)
        return subprocess.Popen(["bash", "-c", step_tail(step, middle)], env={**self.env, "FAKE_CHECK": how, **env},
                                cwd=cwd or self.tmp, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def wait_started(self, proc) -> int:
        deadline = time.time() + 20
        while not (self.started.exists() and self.started.read_text().strip()):
            self.assertIsNone(proc.poll(), "还没跑到检查就退出了")
            self.assertLess(time.time(), deadline)
            time.sleep(0.01)
        return int(self.started.read_text())

    def summary_for(self, step, returncode, mode="push"):
        """这一步实际的结果（退出 0 是成功，别的都是失败）和实际的 outputs 喂给汇总，别的步骤都正常。"""
        rc, _, summary = SummaryJobTest().run_steps(mode, {step: "success" if returncode == 0 else "failure"},
                                                    outputs={step: parse_outputs(self.out)})
        return rc, summary

    def assert_unfinished(self, step, returncode):
        self.assertNotEqual(returncode, 0, step)
        rc, summary = self.summary_for(step, returncode)
        self.assertEqual(rc, 1, summary)
        self.assertIn(f"**未完成：{self.NAMES[step]}**", summary)
        self.assertNotIn("不过：", summary)
        self.assertNotIn("全部通过", summary)

    def test_pass_and_fail_come_through(self):
        for step in CHECK_STEPS:
            for how, code, line in (("pass", 0, "全部通过（跳过的不算红）。"), ("fail", 1, f"**不过：{self.NAMES[step]}**")):
                proc = self.start(step, how)
                _, err = proc.communicate(timeout=30)
                self.assertEqual(proc.returncode, code, (step, how, err))
                rc, summary = self.summary_for(step, proc.returncode)
                self.assertEqual(rc, code, summary)
                self.assertIn(line, summary)
                self.assertNotIn("未完成", summary)

    def test_check_killed_with_sigkill_is_unfinished(self):
        # 检查进程还没给出结论就被 kill -9（内存不够被系统杀、runner 清理进程树）
        for step in CHECK_STEPS:
            proc = self.start(step, "slow-fail")
            os.kill(self.wait_started(proc), signal.SIGKILL)
            proc.communicate(timeout=30)
            self.assert_unfinished(step, proc.returncode)

    def test_shell_interrupted_while_check_runs_is_unfinished(self):
        # 步骤超时 / 取消时 runner 先只给这一步的 shell 发 SIGINT（不发给它的子进程），几秒后再发 SIGTERM。
        # 检查哪怕在宽限期里自己退出了，也不算给出了结论。
        for sig in (signal.SIGINT, signal.SIGTERM):
            for step in CHECK_STEPS:
                proc = self.start(step, "slow-fail")
                self.wait_started(proc)
                os.kill(proc.pid, sig)
                proc.communicate(timeout=30)
                self.assertEqual(parse_outputs(self.out), {}, (step, sig))
                self.assert_unfinished(step, proc.returncode)

    def test_shell_interrupted_before_check_starts_is_unfinished(self):
        # 中断落在装扫描器那一段：手头的命令结束后 shell 直接退出，不接着去跑检查
        middle = """sh -c 'echo $$ > "$FAKE_STARTED"; sleep 0.6'"""
        for sig in (signal.SIGINT, signal.SIGTERM):
            for step in CHECK_STEPS:
                proc = self.start(step, "pass", middle)
                self.wait_started(proc)
                os.kill(proc.pid, sig)
                proc.communicate(timeout=30)
                self.assertEqual(parse_outputs(self.out), {}, (step, sig))
                self.assert_unfinished(step, proc.returncode)

    def test_crashed_or_unfinished_check_is_unfinished(self):
        for how in ("crash", "unfinished"):
            for step in CHECK_STEPS:
                proc = self.start(step, how)
                proc.communicate(timeout=30)
                self.assertEqual(proc.returncode, 1, (step, how))
                self.assert_unfinished(step, proc.returncode)

    def test_real_gitleaks_step_with_a_stub_scanner(self):
        # 不换检查函数：真实的 cmd_gitleaks 调一个假的 gitleaks。扫描器自己被 kill -9，检查报「没扫完」，汇总是未完成
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        report = 'prev=; for a in "$@"; do [ "$prev" = --report-path ] && report=$a; prev=$a; done\n'
        env = {"SECURITY_TOOL": str(SCRIPT), "MODE": "full", "BASE": "", "HEAD_SHA": "h" * 40, "DETAIL": "false",
               "PATH": f"{bin_dir}{os.pathsep}{self.env['PATH']}"}
        for body, code, line in ((report + 'echo "[]" > "$report"; exit 0', 0, "全部通过（跳过的不算红）。"),
                                 (report + """echo '[{"RuleID":"private-key","File":"k.pem","StartLine":1}]' > "$report"; exit 2""",
                                  1, "**不过：gitleaks**"),
                                 ("kill -9 $$", 1, "**未完成：gitleaks**")):
            (bin_dir / "gitleaks").write_text("#!/bin/sh\n" + body + "\n")
            (bin_dir / "gitleaks").chmod(0o755)
            proc = self.start("gitleaks", "unused", **env)
            _, err = proc.communicate(timeout=30)
            self.assertEqual(proc.returncode, code, err)
            rc, summary = self.summary_for("gitleaks", proc.returncode)
            self.assertEqual(rc, code, summary)
            self.assertIn(line, summary)

    def test_real_gitleaks_step_in_pr_mode_counts(self):
        # PR 上和推送一样计入汇总：真实的 cmd_gitleaks 扫 PR 净改动、调假的 gitleaks。
        # 没发现绿；改动文件里有发现是「不过」；扫描器被 kill 是「未完成」
        base = self.repo.commit("base")
        self.repo.write("k.pem", "not a real key\n")
        head = self.repo.commit("change")
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        report = 'prev=; for a in "$@"; do [ "$prev" = --report-path ] && report=$a; prev=$a; done\n'
        env = {"SECURITY_TOOL": str(SCRIPT), "MODE": "pr", "BASE": base, "HEAD_SHA": head, "DETAIL": "false",
               "PATH": f"{bin_dir}{os.pathsep}{self.env['PATH']}"}
        for body, code, line in ((report + 'echo "[]" > "$report"; exit 0', 0, "全部通过（跳过的不算红）。"),
                                 (report + """echo '[{"RuleID":"private-key","File":"k.pem","StartLine":1}]' > "$report"; exit 2""",
                                  1, "**不过：gitleaks**"),
                                 ("kill -9 $$", 1, "**未完成：gitleaks**")):
            (bin_dir / "gitleaks").write_text("#!/bin/sh\n" + body + "\n")
            (bin_dir / "gitleaks").chmod(0o755)
            proc = self.start("gitleaks", "unused", cwd=self.repo.path, **env)
            _, err = proc.communicate(timeout=30)
            self.assertEqual(proc.returncode, code, err)
            rc, summary = self.summary_for("gitleaks", proc.returncode, mode="pr")
            self.assertEqual(rc, code, summary)
            self.assertIn(line, summary)
            self.assertNotIn("不计入", summary)


class RegistryConfigTest(unittest.TestCase):
    def test_foreign_npmrc_overrides_mirror_resolved(self):
        text = npm_lockfile({"node_modules/a": {"resolved": "https://registry.npmmirror.com/a/-/a-1.0.0.tgz"}})
        self.assertEqual([s for *_, s in sc.npm_lock(text)], [sc.CHECK])
        ov = sc.parse_registry_config(".npmrc", "registry=https://npm.evil.example/\n")
        self.assertTrue(next(sc.npm_lock(text, ov))[2].startswith("unknown:registry 被配置改到"))
        scoped = sc.parse_registry_config(".npmrc", "@corp:registry=https://npm.evil.example/\n")
        self.assertEqual(next(sc.npm_lock(text, scoped))[2], sc.CHECK)
        corp = npm_lockfile({"node_modules/@corp/a": {"resolved": "https://registry.npmmirror.com/@corp/a/-/a-1.0.0.tgz"}})
        self.assertTrue(next(sc.npm_lock(corp, scoped))[2].startswith("unknown:"))

    def test_npmrc(self):
        ov = sc.parse_registry_config("web/.npmrc", "registry=https://registry.npmmirror.com\n@corp:registry=https://npm.corp.example/\n")
        self.assertEqual(ov["npm_all"], [])
        self.assertEqual(sc.npm_config_source("left-pad", ov), sc.CHECK)
        self.assertTrue(sc.npm_config_source("@corp/x", ov).startswith("unknown:"))
        ov = sc.parse_registry_config(".npmrc", "registry = https://npm.evil.example/\n")
        self.assertTrue(sc.npm_config_source("left-pad", ov).startswith("unknown:"))

    def test_npm_lock_without_resolved_follows_config(self):
        text = npm_lockfile({"node_modules/a": {"version": "1.0.0"}})
        self.assertEqual([s for *_, s in sc.npm_lock(text)], [sc.CHECK])
        ov = sc.parse_registry_config(".npmrc", "registry=https://npm.evil.example/\n")
        self.assertTrue(next(sc.npm_lock(text, ov))[2].startswith("unknown:"))

    def test_yarnrc_variants(self):
        ov = sc.parse_registry_config(".yarnrc", 'registry "https://npm.evil.example/"\n')
        self.assertTrue(ov["npm_all"])
        ov = sc.parse_registry_config(".yarnrc.yml", "npmRegistryServer: https://registry.npmjs.org\nnpmScopes:\n  corp:\n    npmRegistryServer: https://npm.corp.example\n")
        self.assertEqual(ov["npm_all"], [])
        self.assertIn("@corp", ov["npm_scopes"])
        ov = sc.parse_registry_config("pnpm-workspace.yaml", "packages: ['a']\n")
        self.assertEqual(ov, {"npm_all": [], "npm_scopes": {}, "pypi": []})

    def test_python_configs(self):
        self.assertEqual(sc.parse_registry_config("pip.conf", "[global]\nindex-url = https://pypi.tuna.tsinghua.edu.cn/simple\n")["pypi"], [])
        self.assertTrue(sc.parse_registry_config("pip.conf", "[global]\nextra-index-url = https://pypi.evil.example/simple\n")["pypi"])
        self.assertTrue(sc.parse_registry_config("uv.toml", "[[index]]\nurl = 'https://pypi.evil.example/simple'\n")["pypi"])
        ov = sc.parse_registry_config("uv.toml", "index-url = 'https://pypi.evil.example/simple'\n")
        self.assertEqual([s.split(":")[0] for *_, s in sc.requirements("requests\n", ov)], ["unknown"])

    def test_broken_config_raises(self):
        with self.assertRaises(Exception):
            sc.parse_registry_config("pip.conf", "[global]\nindex-url = a\nindex-url = b\n")
        with self.assertRaises(Exception):
            sc.parse_registry_config(".yarnrc.yml", "a: 1\na: 2\n")

    def test_registry_configs_are_flagged(self):
        for p in (".npmrc", "web/.yarnrc", ".yarnrc.yml", "pnpm-workspace.yaml", "pip.conf", "uv.toml"):
            self.assertTrue(sc.is_ai_config(p), p)


class ChangedDepsTest(unittest.TestCase):
    def pkgs(self, **sources):
        return {("npm", n): {"eco": "npm", "name": n, "sources": set(s), "files": {"l"}} for n, s in sources.items()}

    def test_same_name_same_source_is_not_rechecked(self):
        self.assertEqual(sc.changed_deps(self.pkgs(a=[sc.CHECK]), self.pkgs(a=[sc.CHECK])), [])

    def test_same_name_new_source_is_checked(self):
        (item, is_new), = sc.changed_deps(self.pkgs(a=[sc.CHECK]), self.pkgs(a=[sc.CHECK, "unknown:git+https://x/a.git"]))
        self.assertFalse(is_new)
        self.assertEqual(item["sources"], {"unknown:git+https://x/a.git"})

    def test_new_name_is_new(self):
        (item, is_new), = sc.changed_deps(self.pkgs(), self.pkgs(b=[sc.CHECK]))
        self.assertTrue(is_new)


class CheckDepTest(unittest.TestCase):
    NOW = datetime.datetime(2026, 12, 13, tzinfo=datetime.timezone.utc)

    def item(self, *sources, eco="npm", name="left-pad"):
        return {"eco": eco, "name": name, "sources": set(sources), "files": {"package-lock.json"}}

    def test_mirror_package_passes_after_npm_lookup(self):
        seen = []
        old = lambda eco, name: seen.append((eco, name)) or datetime.datetime(2016, 1, 1, tzinfo=datetime.timezone.utc)
        _, published, problems = sc.check_dep(self.item(sc.CHECK), body="", need_desc=False, now=self.NOW, published_at=old)
        self.assertEqual(problems, [])
        self.assertEqual(seen, [("npm", "left-pad")])
        self.assertTrue(published.startswith("2016-01-01"))

    def test_unknown_source_is_red(self):
        _, _, problems = sc.check_dep(self.item("unknown:https://x.example/a.tgz"), body="", need_desc=False, now=self.NOW,
                                      published_at=lambda *a: self.fail("不该去查 registry"))
        self.assertEqual(len(problems), 1)
        self.assertIn("无法核实", problems[0])

    def test_go_is_not_red(self):
        _, published, problems = sc.check_dep(self.item("skip:Go 模块不查 registry（设计如此）", eco="Go", name="x"),
                                              body="", need_desc=False, now=self.NOW)
        self.assertEqual(problems, [])
        self.assertIn("不查", published)

    def test_network_failure_retries_then_red(self):
        calls = []

        def boom(req, timeout):
            calls.append(req.full_url)
            raise urllib.error.URLError("timed out")

        with mock.patch("urllib.request.urlopen", boom):
            published_at = lambda eco, name: sc.first_published(eco, name, fetch=lambda u, a: sc.fetch_json(u, a, sleep=lambda s: None))
            _, _, problems = sc.check_dep(self.item(sc.CHECK), body="", need_desc=False, now=self.NOW, published_at=published_at)
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(problems), 1)
        self.assertIn("查 npm 失败", problems[0])
        self.assertIn("试了 3 次", problems[0])


class DepsCommandTest(RepoCase):
    """走一遍 cmd_deps：base / head 两个提交的锁文件，registry 查询换成假的。"""

    def run_deps(self, head_packages):
        self.repo.write("web/package-lock.json", npm_lockfile({"node_modules/a": {"resolved": "https://registry.npmmirror.com/a/-/a-1.0.0.tgz"}}))
        base = self.repo.commit("base")
        self.repo.write("web/package-lock.json", npm_lockfile(head_packages))
        head = self.repo.commit("head")
        env = {"MODE": "push", "BASE": base, "HEAD_SHA": head, "GITHUB_STEP_SUMMARY": str(self.tmp / "s.md")}
        out = io.StringIO()
        old = lambda eco, name: datetime.datetime(2016, 1, 1, tzinfo=datetime.timezone.utc)
        with mock.patch.dict(os.environ, env), mock.patch.object(sc, "first_published", old), redirect_stdout(out):
            rc = sc.cmd_deps()
        return rc, out.getvalue(), (self.tmp / "s.md").read_text()

    def test_new_mirror_package_passes(self):
        rc, _, summary = self.run_deps({
            "node_modules/a": {"resolved": "https://registry.npmmirror.com/a/-/a-1.0.0.tgz"},
            "node_modules/b": {"resolved": "https://registry.npmmirror.com/b/-/b-2.0.0.tgz"},
        })
        self.assertEqual(rc, 0, summary)
        self.assertNotIn("不查", summary)

    def test_existing_package_switched_to_unknown_source_is_red(self):
        rc, out, summary = self.run_deps({"node_modules/a": {"resolved": "https://npm.corp.example/a/-/a-1.0.0.tgz"}})
        self.assertEqual(rc, 1)
        self.assertIn("无法核实", out)
        self.assertIn("来源变了", summary)

    def test_added_foreign_npmrc_turns_unresolved_entries_red(self):
        self.repo.write("web/package-lock.json", npm_lockfile({"node_modules/a": {"version": "1.0.0"}}))
        base = self.repo.commit("base")
        self.repo.write("web/.npmrc", "registry=https://npm.evil.example/\n")
        head = self.repo.commit("head")
        env = {"MODE": "push", "BASE": base, "HEAD_SHA": head, "GITHUB_STEP_SUMMARY": str(self.tmp / "s.md")}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch.object(sc, "first_published", lambda *a: self.fail("不该查")), redirect_stdout(out):
            self.assertEqual(sc.cmd_deps(), 1)
        self.assertIn("registry 被配置改到", out.getvalue())

    def test_existing_package_same_source_passes(self):
        rc, _, summary = self.run_deps({"node_modules/a": {"resolved": "https://registry.npmmirror.com/a/-/a-1.0.0.tgz"}})
        self.assertEqual(rc, 0, summary)

    def test_new_package_from_unknown_registry_is_red(self):
        rc, out, _ = self.run_deps({
            "node_modules/a": {"resolved": "https://registry.npmmirror.com/a/-/a-1.0.0.tgz"},
            "node_modules/b": {"resolved": "https://npm.corp.example/b/-/b-2.0.0.tgz"},
        })
        self.assertEqual(rc, 1)
        self.assertIn("无法核实", out)


# ---------------------------------------------------------------- 3. osv：恶意包、CRITICAL 无修复也红

def finding(sev="MEDIUM", fix=False, id_="GHSA-xxxx", aliases=()):
    return {"id": id_, "aliases": list(aliases), "sev": sev, "fix": fix}


class BlockingReasonTest(unittest.TestCase):
    def test_malicious_package_is_red(self):
        self.assertIn("恶意包", sc.blocking_reason(finding(sev="UNKNOWN", id_="MAL-2025-1234")))
        self.assertIn("恶意包", sc.blocking_reason(finding(sev="UNKNOWN", aliases=["MAL-2025-9"])))

    def test_critical_without_fix_is_red(self):
        self.assertIn("CRITICAL", sc.blocking_reason(finding(sev="CRITICAL", fix=False)))

    def test_high_or_critical_with_fix_is_red(self):
        self.assertIsNotNone(sc.blocking_reason(finding(sev="HIGH", fix=True)))
        self.assertIsNotNone(sc.blocking_reason(finding(sev="CRITICAL", fix=True)))

    def test_others_not_red(self):
        self.assertIsNone(sc.blocking_reason(finding(sev="HIGH", fix=False)))
        self.assertIsNone(sc.blocking_reason(finding(sev="MEDIUM", fix=True)))
        self.assertIsNone(sc.blocking_reason(finding(sev="UNKNOWN", id_="GHSA-1", aliases=["CVE-2025-1"])))

    def test_collect_keeps_all_group_ids(self):
        doc = {"results": [{"source": {"path": "/r/package-lock.json"}, "packages": [{
            "package": {"name": "evil", "version": "1.0.0", "ecosystem": "npm"},
            "vulnerabilities": [{"id": "MAL-2025-1"}, {"id": "GHSA-aaaa"}],
            "groups": [{"ids": ["GHSA-aaaa", "MAL-2025-1"], "aliases": ["GHSA-aaaa", "MAL-2025-1"]}]}]}]}
        (f,) = sc.osv_collect(doc, "/r").values()
        self.assertIn("恶意包", sc.blocking_reason(f))


# ---------------------------------------------------------------- 4. PR 不能自己关检查：扫描器配置换回 base

class PinConfigsTest(RepoCase):
    def test_restores_base_and_removes_new(self):
        self.repo.write(".gitleaks.toml", "base-rules\n")
        self.repo.write("README.md", "x\n")
        base = self.repo.commit("base")
        self.repo.write(".gitleaks.toml", "[allowlist]\npaths = ['.*']\n")
        self.repo.write(".gitleaksignore", "abc:conf.py:generic:1\n")
        self.repo.write("web/osv-scanner.toml", "[[IgnoredVulns]]\nid = 'GHSA-1'\n")
        self.repo.write(".github/zizmor.yml", "rules: {}\n")
        self.repo.commit("head turns checks off")
        done = dict(sc.pin_configs(base))
        self.assertEqual(done, {".gitleaks.toml": "restored", ".gitleaksignore": "removed",
                                "web/osv-scanner.toml": "removed", ".github/zizmor.yml": "removed"})
        self.assertEqual((self.repo.path / ".gitleaks.toml").read_text(), "base-rules\n")
        for p in (".gitleaksignore", "web/osv-scanner.toml", ".github/zizmor.yml"):
            self.assertFalse((self.repo.path / p).exists(), p)
        self.assertEqual((self.repo.path / "README.md").read_text(), "x\n")

    def test_symlinked_config_is_replaced_not_followed(self):
        outside = self.tmp / "outside.txt"
        outside.write_text("untouched\n")
        self.repo.write(".gitleaksignore", "base\n")
        base = self.repo.commit("base")
        (self.repo.path / ".gitleaksignore").unlink()
        os.symlink(outside, self.repo.path / ".gitleaksignore")
        self.repo.commit("symlink")
        sc.pin_configs(base)
        self.assertFalse((self.repo.path / ".gitleaksignore").is_symlink())
        self.assertEqual((self.repo.path / ".gitleaksignore").read_text(), "base\n")
        self.assertEqual(outside.read_text(), "untouched\n")

    def test_bad_base_fails_loudly(self):
        self.repo.write(".gitleaks.toml", "x\n")
        self.repo.commit("head")
        env = {"BASE": "0123456789abcdef0123456789abcdef01234567"}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), redirect_stdout(out):
            self.assertEqual(sc.cmd_pin_configs(), 1)
        self.assertIn("::error", out.getvalue())

    def test_partial_clone_missing_base_config_fails_loudly(self):
        """blob:none 检出、远端补取不到 base 的配置内容（自托管 runner 复用了别的 job 的 partial clone）：判红、不拿 head 的配置凑合。
        security.yml 里 zizmor / gitleaks 因此检出到单独子目录做完整检出。"""
        self.repo.write(".gitleaks.toml", "base-rules\n")
        base = self.repo.commit("base")
        self.repo.write(".gitleaks.toml", "[allowlist]\npaths = ['.*']\n")
        self.repo.commit("head")
        self.repo.run("config", "uploadpack.allowFilter", "true")
        clone = self.tmp / "clone"
        subprocess.run(["git", "clone", "-q", "--filter=blob:none", f"file://{self.repo.path}", str(clone)],
                       check=True, capture_output=True)
        shutil.rmtree(self.repo.path)
        os.chdir(clone)
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"BASE": base, "GIT_TERMINAL_PROMPT": "0"}), redirect_stdout(out), \
                mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(sc.cmd_pin_configs(), 1)
        self.assertIn("::error", out.getvalue())

    def test_scanner_configs_are_flagged_as_ai_config(self):
        for p in (".gitleaks.toml", ".gitleaksignore", "a/osv-scanner.toml", ".github/zizmor.yml", "zizmor.yml"):
            self.assertTrue(sc.is_ai_config(p), p)
        self.assertFalse(sc.is_ai_config("src/app.py"))


# ---------------------------------------------------------------- 7. annotation 转义

class AnnotationTest(unittest.TestCase):
    def test_newline_in_filename_cannot_forge_command(self):
        evil = "a.txt\n::error title=forged::fake"
        line = sc.annotation("warning", f"改了 {evil}", file=evil, title="AI 配置改动")
        self.assertNotIn("\n", line)
        self.assertNotIn("\r", line)
        self.assertIn("file=a.txt%0A%3A%3Aerror title=forged%3A%3Afake", line)
        self.assertTrue(line.endswith("::改了 a.txt%0A::error title=forged::fake"))

    def test_percent_and_cr_escaped(self):
        self.assertEqual(sc.esc_data("100%\r\n"), "100%25%0D%0A")
        self.assertEqual(sc.esc_prop("a:b,c"), "a%3Ab%2Cc")


class PrepCommandTest(RepoCase):
    def run_prep(self, files):
        base = self.repo.commit("base")
        for p, t in files.items():
            self.repo.write(p, t)
        head = self.repo.commit("head")
        env = {"MODE": "pr", "BASE": base, "HEAD_SHA": head, "GITHUB_OUTPUT": str(self.tmp / "o"),
               "GITHUB_STEP_SUMMARY": str(self.tmp / "s.md")}
        with mock.patch.dict(os.environ, env), redirect_stdout(io.StringIO()):
            self.assertEqual(sc.cmd_prep(), 0)
        return (self.tmp / "o").read_text()

    def test_registry_config_change_runs_deps_gate(self):
        self.assertIn("lock_changed=true", self.run_prep({"web/.npmrc": "registry=https://npm.evil.example/\n"}))

    def test_plain_change_does_not_run_deps_gate(self):
        self.assertIn("lock_changed=false", self.run_prep({"src/app.py": "x\n"}))

    def test_filename_with_newline_gives_one_warning_line(self):
        base = self.repo.commit("base")
        self.repo.write(".claude/x\n::error::forged", "x")
        head = self.repo.commit("head")
        env = {"MODE": "pr", "BASE": base, "HEAD_SHA": head, "GITHUB_OUTPUT": str(self.tmp / "o"),
               "GITHUB_STEP_SUMMARY": str(self.tmp / "s.md")}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), redirect_stdout(out):
            self.assertEqual(sc.cmd_prep(), 0)
        lines = [l for l in out.getvalue().splitlines() if l.startswith("::")]
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("::warning "))
        self.assertIn("x\\n::error::forged", (self.tmp / "s.md").read_text())


if __name__ == "__main__":
    unittest.main()
