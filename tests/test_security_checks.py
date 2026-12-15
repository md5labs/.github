"""security_checks.py（security.yml 的判断逻辑）的测试。只用标准库：python3 -m unittest discover -s tests（在仓根）。

装了 gitleaks 的机器上会多跑几条真调 gitleaks 的用例（没装就跳过）。"""

from __future__ import annotations

import datetime
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github" / "scripts" / "security_checks.py"
# 可选：拿真实锁文件再核一遍（本机有就设环境变量，CI 上没有就跳过）
REAL_NPM_LOCK = Path(os.environ.get("SECURITY_TEST_NPM_LOCK", "/nonexistent"))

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


class GitleaksAdvisoryTest(RepoCase):
    """PR 上 gitleaks 只提示：发现、没扫完、扫描器崩溃都只出 warning、退出 0，summary 第一行写明；推送 / 定时照常红。"""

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

    def test_pr_leak_only_warns(self):
        rc, out, summary = self.run_cmd("pr", (None, [self.LEAK]))
        self.assertEqual(rc, 0, out)
        self.assertIn("::warning file=conf.py,line=1,title=gitleaks::", out)
        self.assertNotIn("::error", out)
        self.assertEqual(summary.splitlines()[0], sc.GITLEAKS_PR_NOTE)

    def test_pr_unfinished_only_warns(self):
        rc, out, summary = self.run_cmd("pr", ("退出码 1", []))
        self.assertEqual(rc, 0, out)
        self.assertIn("::warning title=gitleaks::gitleaks 没扫完", out)
        self.assertEqual(summary.splitlines()[0], sc.GITLEAKS_PR_NOTE)

    def test_pr_scanner_crash_only_warns(self):
        rc, out, summary = self.run_cmd("pr", exc=FileNotFoundError("gitleaks"))
        self.assertEqual(rc, 0, out)
        self.assertIn("扫描出错：FileNotFoundError", out)
        self.assertNotIn("::error", out)

    def test_push_leak_and_unfinished_still_red(self):
        rc, out, summary = self.run_cmd("push", (None, [self.LEAK]))
        self.assertEqual(rc, 1, out)
        self.assertIn("::error file=conf.py,line=1,title=gitleaks::", out)
        self.assertNotIn(sc.GITLEAKS_PR_NOTE, summary)
        rc, out, _ = self.run_cmd("full", ("退出码 1", []))
        self.assertEqual(rc, 1, out)
        self.assertIn("::error title=gitleaks::gitleaks 没扫完", out)

    def test_push_scanner_crash_still_raises(self):
        with self.assertRaises(FileNotFoundError):
            self.run_cmd("push", exc=FileNotFoundError("gitleaks"))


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

    # PR 模式只提示：有发现 = 出 warning annotation、退出 0；没发现 = 没有 gitleaks 的 annotation；没扫完 = warning、退出 0
    def assert_leak(self, rc, out):
        self.assertEqual(rc, 0, out)
        self.assertIn("::warning file=", out)
        self.assertIn("title=gitleaks::疑似密钥", out)
        self.assertNotIn("::error", out)

    def assert_clean(self, rc, out):
        self.assertEqual(rc, 0, out)
        self.assertNotIn("title=gitleaks", out)

    def assert_unfinished(self, rc, out):
        self.assertEqual(rc, 0, out)
        self.assertIn("::warning title=gitleaks::gitleaks 没扫完", out)
        self.assertNotIn("::error", out)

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

    def test_invalid_range_warns_not_silently_green(self):
        self.repo.write("conf.py", self.SECRET)
        head = self.repo.commit("leak")
        rc, out = self.run_cmd("pr", "0123456789abcdef0123456789abcdef01234567", head)
        self.assert_unfinished(rc, out)
        self.assertIn("PR 区间不可用", out)

    def test_missing_blobs_in_partial_clone_warns(self):
        """blob:none 检出、本地缺文件内容：不去远端补取，直接判没扫完（PR 上只提示）。"""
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

    def test_ac1_real_zizmor_full_mode_exempts_only_listed_rule(self):
        """真跑 zizmor：默认分支上的豁免只放行列出的（规则, 文件），同一文件里别的 high 照样红；都列上才绿。"""
        self.repo.write(".github/workflows/ci.yml", self.BAD.replace("{comment}", ""))
        entry = ('[[zizmor]]\nrule = "{rule}"\nfile = ".github/workflows/ci.yml"\n'
                 'reason = "workflow_run 风格的安全写法，只读 artifact"\n')
        self.repo.write(".github/security-exemptions.toml", entry.format(rule="dangerous-triggers"))
        head = self.repo.commit("exempt one rule")
        self.repo.run("update-ref", "refs/remotes/origin/main", head)
        env = {"MODE": "full", "BASE": "", "HEAD_SHA": head, "DETAIL": "false", "DEFAULT_BRANCH": "main",
               "EVENT": "schedule", "REPO_PRIVATE": "true", "RUNNER_TEMP": str(self.tmp), "GITHUB_STEP_SUMMARY": str(self.tmp / "s.md")}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), redirect_stdout(out):
            rc = sc.cmd_zizmor()
        self.assertEqual(rc, 1, out.getvalue())
        self.assertIn("title=zizmor template-injection", out.getvalue())
        self.assertNotIn("title=zizmor dangerous-triggers", out.getvalue())
        self.repo.write(".github/security-exemptions.toml",
                        entry.format(rule="dangerous-triggers") + "\n" + entry.format(rule="template-injection"))
        head = self.repo.commit("exempt both")
        self.repo.run("update-ref", "refs/remotes/origin/main", head)
        out = io.StringIO()
        with mock.patch.dict(os.environ, {**env, "HEAD_SHA": head}), redirect_stdout(out):
            self.assertEqual(sc.cmd_zizmor(), 0, out.getvalue())


def zz_finding(ident: str, path: str, line: int, sev: str = "High") -> dict:
    """zizmor --format json 里一条发现的最小形状（字段取自 zizmor 1.33 的真实输出）。"""
    return {"ident": ident, "desc": f"{ident} 的说明", "determinations": {"severity": sev, "confidence": "High"},
            "locations": [{"symbolic": {"key": {"Local": {"verbatim_path": "./" + path}}, "kind": "Primary"},
                           "concrete": {"location": {"start_point": {"row": line - 1, "column": 0}}}}]}


class ZizmorExemptionTest(RepoCase):
    """zizmor 豁免文件、判红的总是写位置。zizmor 用假输出（CI 上不一定装了 zizmor），git 是真的。"""
    A = ".github/workflows/a.yml"
    B = ".github/workflows/b.yml"
    EX = ".github/security-exemptions.toml"
    REASON = "只读上一个工作流的 artifact，不检出 PR 代码"

    def setUp(self):
        super().setUp()
        self.repo.write(self.A, "on: push\n")
        self.repo.write(self.B, "on: push\n")
        self.dt_a = zz_finding("dangerous-triggers", self.A, 1)
        self.ti_a = zz_finding("template-injection", self.A, 7)
        self.dt_b = zz_finding("dangerous-triggers", self.B, 1)

    def write_exemptions(self, *entries, raw: str | None = None):
        lines = []
        for e in entries:
            lines.append("[[zizmor]]")
            lines += [f"{k} = {json.dumps(v, ensure_ascii=False)}" for k, v in e.items()]
            lines.append("")
        self.repo.write(self.EX, raw if raw is not None else "\n".join(lines))

    def entry(self, rule, path, reason=None):
        return {"rule": rule, "file": path, "reason": self.REASON if reason is None else reason}

    def publish_default(self, sha=None):
        """模拟 actions/checkout 的 fetch-depth: 0：默认分支在 refs/remotes/origin/main。"""
        self.repo.run("update-ref", "refs/remotes/origin/main", sha or self.repo.run("rev-parse", "HEAD"))

    def run_zizmor(self, findings, *, mode="full", base="", head=None, detail=True, default_branch="main",
                   event="workflow_dispatch", private=""):
        summary = self.tmp / "s.md"
        if summary.exists():
            summary.unlink()
        env = {"MODE": mode, "BASE": base, "HEAD_SHA": head or self.repo.run("rev-parse", "HEAD"),
               "DETAIL": "true" if detail else "false", "DEFAULT_BRANCH": default_branch, "EVENT": event,
               "REPO_PRIVATE": private, "RUNNER_TEMP": str(self.tmp), "GITHUB_STEP_SUMMARY": str(summary)}
        fake = subprocess.CompletedProcess(list(sc.ZIZMOR_ARGS), 0, json.dumps(findings), "")
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch.object(sc, "run_zizmor", return_value=fake), redirect_stdout(out):
            rc = sc.cmd_zizmor()
        return rc, out.getvalue(), summary.read_text()

    @staticmethod
    def errors(out: str) -> list[str]:
        return [l for l in out.splitlines() if l.startswith("::error")]

    # ---- 1. 默认分支上的豁免文件，只放行列出的条目；缺理由判红；PR 关不掉检查

    def test_ac1_full_mode_exempts_only_listed_rule_and_file(self):
        self.write_exemptions(self.entry("dangerous-triggers", self.A))
        self.repo.commit("exempt")
        self.publish_default()
        rc, out, summary = self.run_zizmor([self.dt_a, self.ti_a, self.dt_b])
        self.assertEqual(rc, 1, out)
        errs = self.errors(out)
        self.assertEqual(len(errs), 2, out)
        self.assertTrue(any("file=.github/workflows/b.yml,line=1,title=zizmor dangerous-triggers" in e for e in errs), out)
        self.assertTrue(any("file=.github/workflows/a.yml,line=7,title=zizmor template-injection" in e for e in errs), out)
        self.assertIn("放行 1 条", summary)
        self.assertIn(self.REASON, summary)

    def test_ac1_full_mode_green_when_every_finding_is_listed(self):
        self.write_exemptions(self.entry("dangerous-triggers", self.A), self.entry("dangerous-triggers", "./" + self.B))
        self.repo.commit("exempt")
        self.publish_default()
        rc, out, _ = self.run_zizmor([self.dt_a, self.dt_b])
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.errors(out), [])

    def test_ac1_entry_without_reason_is_red_and_does_not_exempt(self):
        self.write_exemptions({"rule": "dangerous-triggers", "file": self.A},
                              self.entry("dangerous-triggers", self.B, reason="   "))
        self.repo.commit("no reasons")
        self.publish_default()
        rc, out, summary = self.run_zizmor([self.dt_a])
        self.assertEqual(rc, 1, out)
        errs = self.errors(out)
        self.assertEqual(sum("file=.github/security-exemptions.toml" in e and "缺 reason" in e for e in errs), 2, out)
        self.assertTrue(any("file=.github/workflows/a.yml,line=1" in e for e in errs), out)
        self.assertIn("判红", summary)

    def test_ac1_entry_without_reason_is_red_even_with_no_findings(self):
        self.write_exemptions({"rule": "dangerous-triggers", "file": self.A})
        self.repo.commit("no reason")
        self.publish_default()
        rc, out, _ = self.run_zizmor([])
        self.assertEqual(rc, 1, out)

    def test_ac1_malformed_or_unknown_keys_are_red(self):
        for raw in ("[[zizmor]\nrule = 1\n",
                    '[[zizmor]]\nrule = "dangerous-triggers"\nfile = ".github/workflows/a.yml"\nreason = "x"\nline = 3\n',
                    '[[gitleaks]]\nrule = "x"\n',
                    'zizmor = "all"\n'):
            with self.subTest(raw=raw):
                self.write_exemptions(raw=raw)
                self.repo.commit("bad")
                self.publish_default()
                rc, out, _ = self.run_zizmor([])
                self.assertEqual(rc, 1, out)
                self.assertIn("file=.github/security-exemptions.toml", out)

    def test_ac1_full_mode_reads_default_branch_not_checked_out_commit(self):
        default = self.repo.commit("default branch: no exemptions")
        self.publish_default(default)
        self.write_exemptions(self.entry("dangerous-triggers", self.A))
        self.repo.commit("manual run on a branch that adds an exemption")
        rc, out, _ = self.run_zizmor([self.dt_a])
        self.assertEqual(rc, 1, out)
        self.assertIn("file=.github/workflows/a.yml,line=1", out)

    def test_ac1_full_mode_keeps_default_branch_exemption_when_checkout_differs(self):
        self.write_exemptions(self.entry("dangerous-triggers", self.A))
        self.publish_default(self.repo.commit("default branch has the exemption"))
        (self.repo.path / self.EX).unlink()
        self.repo.commit("branch without it")
        rc, out, _ = self.run_zizmor([self.dt_a])
        self.assertEqual(rc, 0, out)

    def test_ac1_schedule_without_default_branch_name_uses_checkout(self):
        self.write_exemptions(self.entry("dangerous-triggers", self.A))
        self.repo.commit("exempt")
        rc, out, _ = self.run_zizmor([self.dt_a], default_branch="", event="schedule")
        self.assertEqual(rc, 0, out)

    def test_ac1_unknown_default_branch_applies_no_exemptions(self):
        self.write_exemptions(self.entry("dangerous-triggers", self.A))
        self.repo.commit("exempt")
        rc, out, _ = self.run_zizmor([self.dt_a], default_branch="", event="workflow_dispatch")
        self.assertEqual(rc, 1, out)
        self.assertIn("::warning file=.github/security-exemptions.toml", out)

    def test_ac1_pr_cannot_exempt_itself(self):
        base = self.repo.commit("base")
        self.repo.write(self.A, "on: pull_request_target\n")
        self.write_exemptions(self.entry("dangerous-triggers", self.A))
        head = self.repo.commit("PR adds a dangerous trigger and exempts it")
        rc, out, _ = self.run_zizmor([self.dt_a], mode="pr", base=base, head=head)
        self.assertEqual(rc, 1, out)
        self.assertIn("file=.github/workflows/a.yml,line=1,title=zizmor dangerous-triggers", out)

    def test_ac1_pr_uses_base_exemptions_even_if_pr_deletes_them(self):
        self.write_exemptions(self.entry("dangerous-triggers", self.A))
        base = self.repo.commit("base with exemption")
        self.repo.write(self.A, "on: workflow_run\n")
        (self.repo.path / self.EX).unlink()
        head = self.repo.commit("PR touches the workflow and drops the exemption")
        rc, out, _ = self.run_zizmor([self.dt_a], mode="pr", base=base, head=head)
        self.assertEqual(rc, 0, out)

    def test_ac1_exemption_file_is_a_scanner_config(self):
        self.assertTrue(sc.is_scanner_config(self.EX))
        self.assertTrue(sc.is_ai_config(self.EX))
        self.write_exemptions()
        base = self.repo.commit("base")
        self.write_exemptions(self.entry("dangerous-triggers", self.A))
        self.repo.commit("head")
        self.assertIn((self.EX, "restored"), sc.pin_configs(base))

    # ---- 2. 判红的发现：私有仓总是写位置；公开仓仍按 summary-detail（annotation 谁都看得到）

    def test_ac2_private_repo_full_mode_without_detail_annotates_location(self):
        self.publish_default(self.repo.commit("no exemptions"))
        rc, out, summary = self.run_zizmor([self.dt_b], detail=False, private="true")
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.errors(out), [sc.annotation("error", "dangerous-triggers 的说明（high）", file=self.B, line=1,
                                                          title="zizmor dangerous-triggers")])
        self.assertNotIn("b.yml", summary)  # summary 照旧只写数量和类型

    def test_ac2_public_repo_full_mode_without_detail_writes_no_location(self):
        self.publish_default(self.repo.commit("no exemptions"))
        for private in ("false", ""):  # 公开仓，或查不到可见性（按公开仓对待）
            with self.subTest(private=private):
                rc, out, summary = self.run_zizmor([self.dt_b], detail=False, private=private)
                self.assertEqual(rc, 1, out)
                self.assertNotIn("b.yml", out + summary)
                self.assertNotIn("line=", out)
                self.assertIn("- dangerous-triggers：1 条", summary)

    def test_ac2_public_repo_with_detail_still_annotates_location(self):
        self.publish_default(self.repo.commit("no exemptions"))
        rc, out, _ = self.run_zizmor([self.dt_b], detail=True, private="false")
        self.assertEqual(rc, 1, out)
        self.assertIn("file=.github/workflows/b.yml,line=1,title=zizmor dangerous-triggers", out)

    def test_ac2_gitleaks_without_detail_writes_no_location_public_or_private(self):
        def fake_run(mode, base, head, report):
            with open(report, "w") as fh:
                json.dump([{"File": "conf/app.env", "StartLine": 3, "RuleID": "generic-api-key"}], fh)
            return None, {}
        for private in ("true", "false"):
            with self.subTest(private=private):
                env = {"MODE": "push", "BASE": "b" * 40, "HEAD_SHA": "h" * 40, "DETAIL": "false", "REPO_PRIVATE": private,
                       "RUNNER_TEMP": str(self.tmp), "GITHUB_STEP_SUMMARY": str(self.tmp / "g.md")}
                out = io.StringIO()
                with mock.patch.dict(os.environ, env), mock.patch.object(sc, "run_gitleaks", fake_run), redirect_stdout(out):
                    rc = sc.cmd_gitleaks()
                self.assertEqual(rc, 1, out.getvalue())
                self.assertNotIn("conf/app.env", out.getvalue() + (self.tmp / "g.md").read_text())

    def test_ac2_visibility_from_event_then_api(self):
        def boom(url, token):
            raise AssertionError("事件里有值时不该查 API")
        self.assertIs(sc.repo_private("true", repo="o/r", token="t", fetch=boom), True)
        self.assertIs(sc.repo_private("false", repo="o/r", token="t", fetch=boom), False)
        seen = []

        def api(url, token):
            seen.append((url, token))
            return {"private": True}
        self.assertIs(sc.repo_private("", repo="o/r", token="t", api="https://api.example/", fetch=api), True)
        self.assertEqual(seen, [("https://api.example/repos/o/r", "t")])
        self.assertIs(sc.repo_private("", repo="o/r", token="t", fetch=lambda u, t: {"private": False}), False)

    def test_ac2_visibility_unknown_is_treated_as_public(self):
        def fail(url, token):
            raise urllib.error.URLError("down")
        with redirect_stdout(io.StringIO()):
            self.assertIsNone(sc.repo_private("", repo="o/r", token="t", fetch=fail))
        self.assertIsNone(sc.repo_private("", repo="o/r", token="", fetch=lambda u, t: {"private": True}))
        self.assertIsNone(sc.repo_private("", repo="o/r", token="t", fetch=lambda u, t: {"private": "yes"}))
        env = {"EVENT_PRIVATE": "", "GITHUB_REPOSITORY": "o/r", "GH_TOKEN": "", "GITHUB_OUTPUT": str(self.tmp / "o")}
        with mock.patch.dict(os.environ, env), redirect_stdout(io.StringIO()):
            self.assertEqual(sc.cmd_visibility(), 0)
        self.assertEqual((self.tmp / "o").read_text(), "repo_private=false\n")

    # ---- 3. 不加豁免文件的调用方行为不变

    def test_ac3_without_exemption_file_behaviour_is_unchanged(self):
        base = self.repo.commit("base")
        self.publish_default(base)
        rc, out, summary = self.run_zizmor([self.dt_a, zz_finding("unpinned-uses", self.B, 4, "Medium")])
        self.assertEqual(rc, 1, out)
        self.assertNotIn("豁免", summary + out)
        self.assertNotIn("::warning", out)
        self.assertIn("--no-ignores", sc.ZIZMOR_ARGS)  # 行内 ignore 和 zizmor.yml 照旧不认
        # PR 上只看改到的文件：没改到的文件里的 high 照旧不红
        self.repo.write("README.md", "x\n")
        head = self.repo.commit("unrelated")
        rc, out, _ = self.run_zizmor([self.dt_a], mode="pr", base=base, head=head)
        self.assertEqual(rc, 0, out)

    def test_ac3_workflow_passes_default_branch_event_and_visibility_to_zizmor(self):
        text = (ROOT / ".github" / "workflows" / "security.yml").read_text()
        step = text.split("- name: 审 GitHub Actions 配置", 1)[1].split("- uses:", 1)[0]
        self.assertIn("DEFAULT_BRANCH: $" "{{ github.event.repository.default_branch }}", step)
        self.assertIn("EVENT: $" "{{ github.event_name }}", step)
        self.assertIn("REPO_PRIVATE: $" "{{ steps.visibility.outputs.repo_private }}", step)
        self.assertNotIn("GH_TOKEN", step)  # 令牌不进跑 zizmor 的那一步
        self.assertIn('python3 -I "$SECURITY_TOOL" zizmor', step)
        vis = text.split("id: visibility", 1)[1].split("- name:", 1)[0]
        self.assertIn("EVENT_PRIVATE: $" "{{ github.event.repository.private }}", vis)
        self.assertIn('python3 -I "$SECURITY_TOOL" visibility', vis)


class SummaryJobTest(unittest.TestCase):
    """security.yml 里汇总 job 的内联脚本：PR 上 gitleaks 只提示、不计入红绿；推送 / 定时照常计入。"""

    @staticmethod
    def script() -> str:
        import re
        import textwrap
        text = (ROOT / ".github" / "workflows" / "security.yml").read_text()
        m = re.search(r"python3 - <<'PY'\n(.*?)\n[ ]*PY\n", text, re.S)
        assert m, "security.yml 里找不到汇总 job 的内联脚本"
        return textwrap.dedent(m.group(1))

    def run_summary(self, mode, gitleaks_result):
        needs = {"prep": {"result": "success"}, "gitleaks": {"result": gitleaks_result}, "osv": {"result": "success"},
                 "zizmor": {"result": "skipped"}, "deps": {"result": "skipped"}}
        with tempfile.TemporaryDirectory() as d:
            summary = Path(d) / "s.md"
            p = subprocess.run([sys.executable, "-I", "-c", self.script()], capture_output=True, text=True,
                               env={"NEEDS": json.dumps(needs), "MODE": mode, "GITHUB_STEP_SUMMARY": str(summary)})
            return p.returncode, p.stdout, summary.read_text()

    def test_pr_gitleaks_failure_is_not_counted(self):
        rc, out, summary = self.run_summary("pr", "failure")
        self.assertEqual(rc, 0, out)
        self.assertIn("| gitleaks | failure（PR 上只提示，不计入） |", summary)
        self.assertNotIn("::error", out)

    def test_push_gitleaks_failure_is_red(self):
        rc, out, summary = self.run_summary("push", "failure")
        self.assertEqual(rc, 1, out)
        self.assertIn("不过：gitleaks", summary)
        self.assertIn("::error title=security::", out)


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
