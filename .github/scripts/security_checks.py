#!/usr/bin/env python3
"""security.yml（md5labs 各仓共用的安全检查可复用工作流）里的判断逻辑。只用标准库，测试在 tests/test_security_checks.py。

工作流在各 job 里把本文件按工作流自己的提交（job.workflow_sha）取到 runner 的 temp 目录，用 python3 -I 跑，
cwd 是被检查仓的检出目录。子命令：
  prep          算改动文件、标 AI 配置 / 扫描器配置改动，写 GITHUB_OUTPUT 和 summary
  pin-configs   PR 上把扫描器配置换回 base 分支的版本（base 没有就删掉），PR 不能自己关检查
  gitleaks      PR 上扫净改动（merge-base..head 的 diff 新增行 + 改动文件在 head 的完整内容），只提示、不红；
                推送 / 定时用 gitleaks dir 扫整棵树，有发现或没扫完（git 出错、区间取不到、退出码不对、日志有 ERR、没报告）红，
                不覆盖二进制文件和 gitleaks 默认放行的路径（锁文件、图片、pdf、node_modules 等）；
                推送改了仓根 .gitleaks.toml / .gitleaksignore 的按推送前的版本扫，并判红要人工确认
  osv           osv-scanner 扫锁文件；PR 改了锁文件时对比 base，新出现的按 blocking_reason 定红不红
  zizmor        跑 zizmor，改到的 .github 文件里 high 级别的发现变红；.github/security-exemptions.toml 里写明理由的
                （规则, 文件）放行，全量读默认分支上的版本，PR / 推送读 base 的版本；判红的发现私有仓总是写位置，
                公开仓仍按 DETAIL
  visibility    判仓库是不是私有（事件里的 repository.private，没有就用 job 令牌查 API），写 step 输出 repo_private
  deps          新依赖闸：新包名要写进 PR 描述、npm / PyPI 首次发布满 24 小时；来源认不出的判「无法核实」（红）
参数都走环境变量（MODE、BASE、HEAD_SHA、DETAIL、DEFAULT_BRANCH、EVENT、REPO_PRIVATE、EVENT_PRIVATE、LOCKFILE_RE、PR_BODY、PR_AUTHOR 和 runner 自带的那些）。
"""

from __future__ import annotations

import codecs
import collections
import concurrent.futures
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request

# osv-scanner 认得的锁文件（工作流的 env.LOCKFILE_RE 是同一个式子，env 里有就用 env 的）
LOCKFILE_RE_DEFAULT = (r"(^|/)(package-lock\.json|pnpm-lock\.yaml|yarn\.lock|bun\.lock|uv\.lock|poetry\.lock|pdm\.lock"
                       r"|Pipfile\.lock|requirements[^/]*\.txt|go\.mod|Cargo\.lock|composer\.lock|Gemfile\.lock)$")


def lockfile_re() -> re.Pattern:
    return re.compile(os.environ.get("LOCKFILE_RE") or LOCKFILE_RE_DEFAULT)


# ---------------------------------------------------------------- 输出：annotation、summary

def esc_data(s) -> str:
    """workflow command 的消息部分：GitHub 规定 % \r \n 要转义，不然文件名里的换行能另起一条伪造的命令。"""
    return str(s).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def esc_prop(s) -> str:
    """workflow command 的属性值（file=、title=）：在消息转义之外再转 : 和 ,。"""
    return esc_data(s).replace(":", "%3A").replace(",", "%2C")


def annotation(level: str, msg, *, title=None, file=None, line=None) -> str:
    props = []
    if file is not None:
        props.append(f"file={esc_prop(file)}")
    if line is not None:
        props.append(f"line={esc_prop(line)}")
    if title:
        props.append(f"title={esc_prop(title)}")
    return f"::{level}{' ' + ','.join(props) if props else ''}::{esc_data(msg)}"


def annotate(level: str, msg, **kw) -> None:
    print(annotation(level, msg, **kw), flush=True)


def md_code(s) -> str:
    """summary 表格里的文件名、包名：换行、竖线、反引号会弄乱 Markdown，换成看得见的写法。"""
    s = str(s).replace("\\", "\\\\").replace("\r", "\\r").replace("\n", "\\n").replace("|", "\\|").replace("`", "'")
    return f"`{s}`"


def write_summary(lines) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    text = "\n".join(lines) + "\n"
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text)
    else:
        sys.stdout.write(text)


def write_output(**kv) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as fh:
        for k, v in kv.items():
            fh.write(f"{k}={v}\n")


def reports_dir() -> str:
    d = os.path.join(os.environ.get("RUNNER_TEMP") or ".", "security-reports")
    os.makedirs(d, exist_ok=True)
    return d


# ---------------------------------------------------------------- git

def git(*args, cwd=None) -> bytes:
    return subprocess.run(["git", *args], check=True, capture_output=True, cwd=cwd).stdout


def tree_files(tree: str, cwd=None) -> list[str]:
    return [p for p in git("ls-tree", "-r", "-z", "--name-only", tree, cwd=cwd).decode("utf-8", "replace").split("\0") if p]


def changed_files(base: str, head: str, cwd=None) -> list[str]:
    out = git("diff", "--name-only", "--no-renames", "-z", base, head, cwd=cwd)
    return [f for f in out.decode("utf-8", "replace").split("\0") if f]


# ---------------------------------------------------------------- AI 配置 / 扫描器配置

# 扫描器会从被扫的仓里读的配置（任何目录都算：osv-scanner.toml 按锁文件所在目录找）。PR 上一律换回 base 的版本。
SCANNER_CONFIG_NAMES = frozenset({".gitleaks.toml", ".gitleaksignore", "osv-scanner.toml", "zizmor.yml", "zizmor.yaml",
                                  "security-exemptions.toml"})


def is_scanner_config(path: str) -> bool:
    return path.rsplit("/", 1)[-1] in SCANNER_CONFIG_NAMES


def is_ai_config(path: str) -> bool:
    parts = path.split("/")
    dirs, name = parts[:-1], parts[-1]
    return (name in (".mcp.json", "AGENTS.md", "CLAUDE.md")
            or any(d in (".claude", ".agents", ".githooks", "hooks") for d in dirs)
            or is_scanner_config(path)
            or name in REGISTRY_CONFIG_NAMES)


def pin_configs(base: str, root: str = ".", only: frozenset[str] | None = None) -> list[tuple[str, str]]:
    """把工作树里的扫描器配置换成 base 的版本；base 没有的删掉。返回 [(路径, 'restored' | 'removed')]。
    only 给了就只处理这些路径（推送上只换仓根的 gitleaks 配置）。"""
    root_real = os.path.realpath(root)
    keep = (lambda p: p in only) if only is not None else is_scanner_config
    base_cfg = {p for p in tree_files(base, cwd=root) if keep(p)}
    head_cfg = {p for p in tree_files("HEAD", cwd=root) if keep(p)}
    done = []
    for path in sorted(base_cfg | head_cfg):
        target = os.path.join(root, path)
        parent = os.path.realpath(os.path.dirname(target) or root)
        if parent != root_real and not parent.startswith(root_real + os.sep):
            raise RuntimeError(f"{path} 的上级目录指到了仓外（{parent}），不处理")
        if os.path.lexists(target):
            os.unlink(target)  # 先删再写：head 里是符号链接时不顺着链接写
        if path in base_cfg:
            data = git("show", f"{base}:{path}", cwd=root)
            os.makedirs(parent, exist_ok=True)
            with open(target, "wb") as fh:
                fh.write(data)
            done.append((path, "restored"))
        else:
            done.append((path, "removed"))
    return done


def cmd_pin_configs() -> int:
    base = os.environ["BASE"]
    try:
        done = pin_configs(base)
    except Exception as e:  # 换不回来就不能扫：PR 的配置可能把检查关了
        annotate("error", f"把扫描器配置换回 base（{base[:10]}）的版本失败：{e}", title="扫描器配置")
        return 1
    for path, what in done:
        print(f"{'用 base 的版本' if what == 'restored' else 'base 没有，删掉'}：{path!r}")
    if not done:
        print("base 和 head 都没有扫描器配置")
    return 0


# ---------------------------------------------------------------- prep

def cmd_prep() -> int:
    mode, base, head = os.environ["MODE"], os.environ["BASE"], os.environ["HEAD_SHA"]
    lock_re = lockfile_re()
    files = changed_files(base, head) if mode != "full" else []
    ai = [f for f in files if is_ai_config(f)]
    github_changed = any(f.startswith(".github/") for f in files)
    # registry 配置改了也算：锁文件没动、只把源改到别处的 PR 也要过新依赖闸
    lock_changed = any((lock_re.search(f) or f.rsplit("/", 1)[-1] in REGISTRY_CONFIG_NAMES) and "/node_modules/" not in "/" + f
                       for f in files)
    write_output(github_changed=str(github_changed).lower(), lock_changed=str(lock_changed).lower())
    scope = {"pr": "这个 PR（merge-base..head）", "push": "这次推送", "full": "全量（定时 / 手动）"}[mode]
    lines = []
    if ai:
        lines += ["> [!WARNING]", f"> **这次改动碰了 AI 配置 / 钩子 / 扫描器配置 / registry 配置文件（{len(ai)} 个），合并前请人看一眼：**", ">"]
        lines += [f"> - {md_code(f)}" for f in ai]
        lines.append("")
        for f in ai:
            annotate("warning", f"改了 AI 配置 / 钩子 / 扫描器配置 / registry 配置文件 {f}，合并前请人看一眼", file=f, title="AI 配置改动")
    lines += ["## 安全检查", "", f"- 范围：{scope}", f"- 改动文件：{len(files)} 个"
              + ("" if mode != "full" else "（全量模式不算改动）"),
              f"- 改了 .github/：{'是' if github_changed else '否'}；改了锁文件：{'是' if lock_changed else '否'}", ""]
    write_summary(lines)
    return 0


# ---------------------------------------------------------------- gitleaks

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_LOG_ERR = re.compile(r"(^|\s)(ERR|FTL|FATAL|ERROR)(\s|$)")
# 和 git 一样：前 8000 字节里有 NUL 就当二进制
_BINARY_PROBE = 8000


def gitleaks_problem(rc: int, stderr: str, report_exists: bool) -> str | None:
    """gitleaks 有没有真扫完。--exit-code 2：0 没发现、2 有发现，其余是出错；
    出错时它有时只在 stderr 打 ERR、退出码仍是 0，所以 stderr 也要看。"""
    if rc not in (0, 2):
        return f"退出码 {rc}"
    for line in _ANSI.sub("", stderr).splitlines():
        if _LOG_ERR.search(line):
            return f"日志里有报错：{line.strip()[:300]}"
    if not report_exists:
        return "没生成报告"
    return None


# --ignore-gitleaks-allow：PR 里自己写的行内 gitleaks:allow 不算数；--log-level info：日志里留「scanned ~N bytes」，排查时看。
# PR 模式的中间报告不带 --redact（要拿原文算指纹里的哈希），只写在临时目录，汇总时自己打码；不开 --verbose，日志里没有原文。
GITLEAKS_COMMON = ["--no-banner", "--no-color", "--exit-code", "2", "--log-level", "info",
                   "--ignore-gitleaks-allow", "--report-format", "json"]


def gitleaks_env() -> dict:
    # 规则只认显式传的 --config（PR 上是换回 base 版本后的仓根 .gitleaks.toml），环境变量里的配置不算
    return {k: v for k, v in os.environ.items() if k not in ("GITLEAKS_CONFIG", "GITLEAKS_CONFIG_TOML")}


def run_gitleaks_once(args: list[str], report: str, *, cwd: str, stdin: bytes | None = None,
                      redact: bool = True) -> tuple[str | None, list]:
    """跑一次 gitleaks，返回 (出错原因或 None, 发现列表)。"""
    if os.path.exists(report):
        os.unlink(report)
    p = subprocess.run(["gitleaks", *args, *GITLEAKS_COMMON, *(["--redact"] if redact else []), "--report-path", report], input=stdin if stdin is not None else b"",
                       capture_output=True, cwd=cwd, env=gitleaks_env())
    stderr = p.stderr.decode("utf-8", "replace")
    sys.stderr.write(stderr)
    problem = gitleaks_problem(p.returncode, stderr, os.path.exists(report))
    if problem:
        return problem, []
    try:
        with open(report) as fh:
            leaks = json.load(fh) or []
    except (OSError, ValueError) as e:
        return f"报告读不了：{e}", []
    if not isinstance(leaks, list):
        return "报告格式不对（不是列表）", []
    if p.returncode == 0 and leaks:
        return "退出码 0 但报告里有发现", []
    if p.returncode == 2 and not leaks:
        return "退出码 2 但报告是空的", []
    return None, leaks


class RangeError(Exception):
    pass


def pr_range(base: str, head: str, cwd=None) -> str:
    """PR 的 base、head 都要是本地已有的提交，返回它们的 merge-base。取不到抛 RangeError。"""
    if not base or not head:
        raise RangeError(f"区间不完整（base={base!r}，head={head!r}）")
    for name, rev in (("base", base), ("head", head)):
        p = subprocess.run(["git", "rev-parse", "--verify", "--quiet", "--end-of-options", f"{rev}^{{commit}}"],
                           capture_output=True, text=True, cwd=cwd)
        if p.returncode != 0:
            raise RangeError(f"本地没有 {name} 提交 {rev}")
    p = subprocess.run(["git", "merge-base", base, head], capture_output=True, text=True, cwd=cwd)
    if p.returncode != 0 or not p.stdout.strip():
        raise RangeError(f"git merge-base {base} {head} 失败：{' | '.join(p.stderr.strip().splitlines()[-3:]) or '没有共同祖先'}")
    return p.stdout.strip()


def _unquote_git_path(s: bytes) -> str:
    """git diff 头里的路径：带特殊字符时是 C 风格引号串。"""
    if s.startswith(b'"') and s.endswith(b'"') and len(s) >= 2:
        s = codecs.escape_decode(s[1:-1])[0]
    return s.decode("utf-8", "replace")


_HUNK = re.compile(rb"^@@+ (?:-\d+(?:,(\d+))? )+\+(\d+)(?:,(\d+))? @@")


def diff_new_lines(diff: bytes) -> dict[int, tuple[str, int, bool]]:
    """统一 diff 的第几行（从 1 数，和 gitleaks stdin 的 StartLine 一致）→ (head 里的文件, 行号, 是不是新增的「+」行)。
    只收 head 一侧有的行（新增行和上下文行），删掉的行、文件头、hunk 头不收。"""
    out: dict[int, tuple[str, int, bool]] = {}
    path = None
    new_left = old_left = 0
    new_no = 0
    for i, line in enumerate(diff.split(b"\n"), 1):
        if new_left > 0 or old_left > 0:
            tag = line[:1]
            if tag == b"+":
                if path is not None:
                    out[i] = (path, new_no, True)
                new_no += 1
                new_left -= 1
            elif tag == b"-":
                old_left -= 1
            elif tag == b"\\":
                pass
            else:  # 上下文行（空格开头；--text 下空行可能连空格都没有）
                if path is not None:
                    out[i] = (path, new_no, False)
                new_no += 1
                new_left -= 1
                old_left -= 1
            continue
        if line.startswith(b"diff --git "):
            path = None
        elif line.startswith(b"+++ "):
            target = line[4:].rstrip(b"\r")
            path = None if target == b"/dev/null" else _unquote_git_path(target)
            if path is not None and path.startswith("b/"):
                path = path[2:]
        elif line.startswith(b"@@"):
            m = _HUNK.match(line)
            if m:
                # 合并区间才有多个「-」段，这里只处理普通两方 diff
                old_m = re.match(rb"^@@ -\d+(?:,(\d+))? ", line)
                old_left = int(old_m.group(1)) if old_m and old_m.group(1) is not None else 1
                new_no = int(m.group(2))
                new_left = int(m.group(3)) if m.group(3) is not None else 1
                if new_left == 0:  # 「+c,0」时 c 是插入点前一行
                    new_no += 1
    return out


def head_files(mb: str, head: str, cwd=None) -> list[tuple[str, bytes]]:
    """PR 新增或改动的文件（不含删掉的、子模块）在 head 的完整内容。"""
    names = [f for f in git("diff", "--name-only", "--no-renames", "--diff-filter=d", "-z", mb, head, cwd=cwd)
             .decode("utf-8", "surrogateescape").split("\0") if f]
    if not names:
        return []
    entries = []
    for chunk in (names[i:i + 500] for i in range(0, len(names), 500)):
        for rec in git("ls-tree", "-z", "--full-tree", head, "--", *chunk, cwd=cwd).split(b"\0"):
            if not rec:
                continue
            meta, path = rec.split(b"\t", 1)
            mode, typ, oid = meta.split(b" ")
            if typ == b"blob":
                entries.append((path.decode("utf-8", "surrogateescape"), oid.decode()))
    if not entries:
        return []
    p = subprocess.run(["git", "cat-file", "--batch"], input="".join(oid + "\n" for _, oid in entries).encode(),
                       capture_output=True, cwd=cwd)
    if p.returncode != 0:
        raise RangeError(f"git cat-file 读 head 的文件失败：{p.stderr.decode('utf-8', 'replace').strip()[-300:]}")
    out, buf, pos = [], p.stdout, 0
    for path, oid in entries:
        nl = buf.index(b"\n", pos)
        header = buf[pos:nl].split(b" ")
        if len(header) != 3 or header[1] != b"blob":
            raise RangeError(f"git cat-file 读 {path} 失败：{buf[pos:nl][:200]!r}")
        size = int(header[2])
        out.append((path, buf[nl + 1:nl + 1 + size]))
        pos = nl + 1 + size + 1
    return out


def secret_hash(secret: str) -> str:
    """指纹里的内容哈希：匹配到的原文的 SHA-256 前 16 位（原文不落盘、不进报告）。"""
    return hashlib.sha256(secret.encode("utf-8", "surrogateescape")).hexdigest()[:16]


def load_ignore(path: str) -> set[str]:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return {s.strip() for s in fh if s.strip() and not s.strip().startswith("#")}
    except FileNotFoundError:
        return set()


def scan_pr(base: str, head: str, report: str) -> tuple[str | None, dict]:
    """PR 模式：扫净改动（merge-base..head 的 diff 新增行）+ 新增 / 改动文件在 head 的完整内容。

    不扫中间提交（加了又删的密钥由每周 trufflehog 全历史扫描兜底）。返回 (出错原因或 None, 统计)，发现写进 report。"""
    stats = {"files": 0, "diff_bytes": 0, "file_bytes": 0, "binary": 0}
    # git 只读本地对象：缺对象时直接报错，不去远端补取、不等输入用户名
    os.environ["GIT_NO_LAZY_FETCH"] = "1"
    os.environ["GIT_TERMINAL_PROMPT"] = "0"
    repo = os.getcwd()
    try:
        mb = pr_range(base, head)
        diff = git("-c", "core.quotePath=false", "diff", "--text", "--no-ext-diff", "--no-textconv", "--no-renames",
                   "--no-color", "--src-prefix=a/", "--dst-prefix=b/", mb, head)
        files = head_files(mb, head)
    except RangeError as e:
        return f"PR 区间不可用：{e}", stats
    except subprocess.CalledProcessError as e:
        msg = (e.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        return f"PR 区间不可用：git {' '.join(map(str, e.cmd[1:4]))} 失败：{' | '.join(msg[-3:])}", stats
    stats.update(files=len(files), diff_bytes=len(diff), file_bytes=sum(len(c) for _, c in files), merge_base=mb)
    found: dict[tuple, dict] = {}

    added_at: set[tuple[str, int]] = set()  # PR 新增的行（diff 里的「+」行），填好之后才调 add

    def add(leak: dict, path: str, start: int, end: int, added: bool | None = None, from_diff: bool = False) -> None:
        """记一条发现（head 里的文件、起止行）。整段 [start, end] 里有任一行是 PR 新增的，就算新增、不按指纹放行。"""
        secret = str(leak.get("Secret", ""))
        rule = leak.get("RuleID", "")
        if added is None:
            added = any((path, n) in added_at for n in range(start, max(start, end) + 1))
        leak = dict(leak, File=path, StartLine=start, EndLine=max(start, end),
                    Fingerprint=f"{path}:{rule}:{start}:{secret_hash(secret)}", Secret="REDACTED", _added=added, _diff=from_diff)
        for k in ("Match", "Line"):
            if isinstance(leak.get(k), str) and secret:
                leak[k] = leak[k].replace(secret, "REDACTED")
        prev = found.get((path, start, rule))
        if prev is not None:
            # 同一处既从 diff 又从文件内容扫到：指纹用文件内容那份（diff 里每行带「+」，哈希对不上以后的扫描），新增与否取并
            keep = prev if leak["_diff"] else leak
            keep["_added"] = prev["_added"] or leak["_added"]
            leak = keep
        found[(path, start, rule)] = leak

    if not diff and not files:
        with open(report, "w") as fh:
            fh.write("[]")
        return None, stats
    config = os.path.join(repo, ".gitleaks.toml")
    with tempfile.TemporaryDirectory(prefix="gitleaks-pr-") as tmp:
        # 配置只认仓根的（PR 上已换回 base 的版本）；临时目录里没有 .gitleaksignore，忽略规则由下面统一按指纹过滤
        cfg = ["--config", config] if os.path.isfile(config) else []
        noignore = os.path.join(tmp, "noignore")
        os.makedirs(noignore)
        ign = ["--gitleaks-ignore-path", noignore]
        part = os.path.join(tmp, "part.json")
        # 1) 净改动：只认 diff 里新增的行（删掉的、上下文行里的不算这个 PR 带进来的）
        problem, leaks = run_gitleaks_once(["stdin", *cfg, *ign], part, cwd=tmp, stdin=diff, redact=False)
        if problem:
            return f"扫 diff：{problem}", stats
        new_lines = diff_new_lines(diff)
        added_at.update((p, n) for p, n, is_added in new_lines.values() if is_added)
        for l in leaks:
            # 按整段映射：段里任一行是新增的才算这个 PR 带进来的；位置取段里 head 一侧的第一行和最后一行
            s = int(l.get("StartLine") or 0)
            span = [new_lines[i] for i in range(s, max(s, int(l.get("EndLine") or s)) + 1) if i in new_lines]
            if any(is_added for _, _, is_added in span):
                add(l, span[0][0], span[0][1], span[-1][1], added=True, from_diff=True)
        # 2) 新增 / 改动文件在 head 的完整内容（拷进临时目录扫，不受 .gitattributes 影响）。
        #    拷贝里不放仓根的 .gitleaks.toml / .gitleaksignore（gitleaks dir 会读扫描根目录里的这两个文件，PR 不能借此改规则），
        #    它们和二进制文件（gitleaks dir 按文件类型会跳过）一起逐个走 stdin 扫。
        if files:
            root = os.path.join(tmp, "h")
            os.makedirs(root)
            text_bytes = 0
            one_by_one = []
            for path, content in files:
                if path in (".gitleaks.toml", ".gitleaksignore") or b"\0" in content[:_BINARY_PROBE]:
                    one_by_one.append((path, content))
                    continue
                dest = os.path.normpath(os.path.join(root, path))
                if not dest.startswith(root + os.sep):
                    return f"文件路径不对：{path!r}", stats
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with open(dest, "wb") as fh:
                    fh.write(content)
                text_bytes += len(content)
            if text_bytes or len(one_by_one) < len(files):
                problem, leaks = run_gitleaks_once(["dir", *cfg, *ign, "."], part, cwd=root, redact=False)
                if problem:
                    return f"扫改动文件：{problem}", stats
                for l in leaks:
                    add(l, str(l.get("File", "")).removeprefix("./"), int(l.get("StartLine") or 0), int(l.get("EndLine") or 0))
            stats["binary"] = sum(1 for p, c in one_by_one if b"\0" in c[:_BINARY_PROBE])
            for path, content in one_by_one:
                problem, leaks = run_gitleaks_once(["stdin", *cfg, *ign], part, cwd=tmp, stdin=content, redact=False)
                if problem:
                    return f"扫文件 {path}：{problem}", stats
                for l in leaks:
                    add(l, path, int(l.get("StartLine") or 0), int(l.get("EndLine") or 0))
    # .gitleaksignore 只放行不是这个 PR 新增的发现（改动文件里原有的误报）；整段里碰到新增行的一律不按指纹放行，
    # 不然 PR 在已被忽略的那一行换一个新密钥也能过。指纹里带匹配内容的哈希，换了内容指纹就变。
    ignore = load_ignore(os.path.join(repo, ".gitleaksignore"))
    leaks = [l for l in found.values() if l["_added"] or l["Fingerprint"] not in ignore]
    for l in leaks:
        del l["_added"], l["_diff"]
    with open(report, "w") as fh:
        json.dump(leaks, fh, ensure_ascii=False, indent=1)
    return None, stats


# gitleaks dir 只从扫描根目录读这两个文件
GITLEAKS_ROOT_CONFIGS = frozenset({".gitleaks.toml", ".gitleaksignore"})


def run_gitleaks(mode: str, base: str, head: str, report: str) -> tuple[str | None, dict]:
    """返回 (出错原因或 None, 统计)。PR 上扫净改动，推送和定时扫当前整棵树。

    推送改了仓根 .gitleaks.toml / .gitleaksignore 的：先把这两个文件换回推送前（base）的版本再扫（base 没有就删掉），
    统计里记 config_changed，由调用方判红要人工确认；定时 / 手动全量照用当前配置。"""
    if mode == "pr":
        return scan_pr(base, head, report)
    stats: dict = {}
    if mode == "push":
        try:
            changed = sorted(p for p in changed_files(base, head) if p in GITLEAKS_ROOT_CONFIGS)
            if changed:
                stats["config_changed"] = changed
                pin_configs(base, only=GITLEAKS_ROOT_CONFIGS)
        except (subprocess.CalledProcessError, RuntimeError, OSError) as e:
            msg = e.stderr.decode("utf-8", "replace").strip() if isinstance(e, subprocess.CalledProcessError) and e.stderr else str(e)
            return f"推送前的扫描器配置取不到（{base[:10]}）：{msg[-300:]}", stats
    problem, _ = run_gitleaks_once(["dir", "."], report, cwd=os.getcwd())
    return problem, stats


# PR 上的密钥扫描只提示、不挡（误红 / 假绿还没收敛，见仓里的跟踪 Issue）；推送 / 定时扫整棵树照常会红，
# 但 gitleaks dir 不扫二进制文件，也跳过它默认放行的路径（锁文件、图片、pdf、node_modules 等）。
GITLEAKS_PR_NOTE = ("**PR 上的密钥扫描目前只提示。合并后推送主干的全量扫描有发现会红，"
                    "但不覆盖二进制文件和 gitleaks 默认放行的路径（锁文件、图片、pdf、node_modules 等）。**")


def cmd_gitleaks() -> int:
    mode, base, head = os.environ["MODE"], os.environ["BASE"], os.environ["HEAD_SHA"]
    detail = os.environ.get("DETAIL") == "true"
    advisory = mode == "pr"
    level = "warning" if advisory else "error"
    note = [GITLEAKS_PR_NOTE, ""] if advisory else []
    report = os.path.join(reports_dir(), "gitleaks.json")
    try:
        problem, stats = run_gitleaks(mode, base, head, report)
    except Exception as e:  # PR 上扫描器自己崩了也只告警；推送 / 定时照常抛出、判红
        if not advisory:
            raise
        problem, stats = f"扫描出错：{type(e).__name__}: {e}", {}
    if problem:
        annotate(level, f"gitleaks 没扫完：{problem}", title="gitleaks")
        write_summary(note + ["## gitleaks", "", f"**没扫完：{problem}**", ""])
        return 0 if advisory else 1
    cfg_changed = stats.get("config_changed") or []
    if cfg_changed:
        # 推送带进来的放行规则（.gitleaks.toml 的 allowlist、.gitleaksignore）可能把密钥藏掉：已用推送前的版本扫，另外要人看一眼
        annotate("error", f"扫描器配置被改动，需人工确认：{'、'.join(cfg_changed)}（这次按推送前的版本扫）", title="gitleaks 配置")
        note = ["**扫描器配置被改动，需人工确认：" + "、".join(md_code(p) for p in cfg_changed)
                + "。这次按推送前的版本扫，确认改动无误后重跑或等下次推送 / 定时扫描。**", ""]
    with open(report) as fh:
        leaks = json.load(fh) or []
    if mode == "pr":
        scope = (f"这个 PR 的净改动（merge-base..head 的 diff 新增行 {stats['diff_bytes']} 字节，"
                 f"加上新增 / 改动的 {stats['files']} 个文件在 head 的完整内容 {stats['file_bytes']} 字节，其中二进制 {stats['binary']} 个；"
                 "不扫中间提交）")
        if not stats["diff_bytes"] and not stats["files"]:
            scope = "这个 PR 的净改动（没有改动）"
        print(f"gitleaks PR 扫描：diff {stats['diff_bytes']} 字节，文件 {stats['files']} 个 / {stats['file_bytes']} 字节")
    else:
        scope = "当前整棵树"
    lines = ["## gitleaks", "", f"范围：{scope}。发现 **{len(leaks)}** 处疑似密钥。", ""]
    if leaks:
        by_rule = collections.Counter(l.get("RuleID", "?") for l in leaks)
        lines += ["| 规则 | 数量 |", "|---|---|"] + [f"| {md_code(r)} | {n} |" for r, n in by_rule.most_common()] + [""]
        # PR 上的发现是这个 PR 自己带进来的，照常写位置；已有的问题按 summary-detail 决定写不写
        if detail or mode == "pr":
            lines += ["| 文件 | 行 | 规则 |", "|---|---|---|"]
            for l in leaks[:300]:
                lines.append(f"| {md_code(l.get('File', ''))} | {l.get('StartLine', '')} | {md_code(l.get('RuleID', ''))} |")
            if len(leaks) > 300:
                lines.append(f"| … | | 另有 {len(leaks) - 300} 处{'见 artifact' if detail else '没列出'} |")
            for l in leaks[:50]:  # annotation 每个 step 最多显示 10 条错误，多打无用
                annotate(level, f"疑似密钥（{l.get('RuleID', '')}）", file=l.get("File", ""), line=l.get("StartLine", 1), title="gitleaks")
            lines.append("")
        lines.append("确认是误报的，把 report 里的 Fingerprint（PR 上是 `文件:规则:行:内容哈希`，推送 / 定时是 `文件:规则:行`）加进仓根 `.gitleaksignore`（PR 上用的是 base 分支的版本，要先合进默认分支，且只放行 PR 没新增的行）；"
                     "真密钥先作废再从历史里清掉。")
    write_summary(note + lines)
    return 1 if (leaks and not advisory) or cfg_changed else 0


# ---------------------------------------------------------------- osv-scanner

def norm_pkg(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def osv_severity(group: dict, vulns: dict) -> str:
    try:
        score = float(group.get("max_severity") or "")
    except ValueError:
        score = None
    if score is not None:
        return "CRITICAL" if score >= 9 else "HIGH" if score >= 7 else "MEDIUM" if score >= 4 else "LOW" if score > 0 else "UNKNOWN"
    labels = {str((vulns.get(i, {}).get("database_specific") or {}).get("severity", "")).upper() for i in group.get("ids", [])}
    for lvl in ("CRITICAL", "HIGH", "MODERATE", "MEDIUM", "LOW"):
        if lvl in labels:
            return "MEDIUM" if lvl == "MODERATE" else lvl
    return "UNKNOWN"


def osv_has_fix(group: dict, vulns: dict, name: str) -> bool:
    for i in group.get("ids", []):
        for aff in vulns.get(i, {}).get("affected", []) or []:
            if norm_pkg((aff.get("package") or {}).get("name", "")) != norm_pkg(name):
                continue
            for rng in aff.get("ranges", []) or []:
                if any("fixed" in ev for ev in rng.get("events", []) or []):
                    return True
    return False


def osv_collect(doc: dict, root: str) -> dict:
    found = {}
    for res in doc.get("results", []) or []:
        src = os.path.relpath(res["source"]["path"], root)
        for p in res.get("packages", []) or []:
            pkg = p.get("package", {})
            vulns = {v["id"]: v for v in p.get("vulnerabilities", []) or []}
            for g in p.get("groups", []) or []:
                ids = sorted(g.get("ids", ["?"]))
                gid = ids[0]
                key = (pkg.get("ecosystem", ""), norm_pkg(pkg.get("name", "")), gid)
                found[key] = {"src": src, "eco": pkg.get("ecosystem", ""), "name": pkg.get("name", ""),
                              "version": pkg.get("version", ""), "id": gid,
                              "aliases": [a for a in ids[1:] + list(g.get("aliases", []) or []) if a != gid],
                              "sev": osv_severity(g, vulns), "fix": osv_has_fix(g, vulns, pkg.get("name", ""))}
    return found


def blocking_reason(f: dict) -> str | None:
    """新出现的发现要不要变红。恶意包（MAL-）和没有修复版本的 CRITICAL 也红：没修复版本不等于可以带进来。"""
    if any(str(i).upper().startswith("MAL-") for i in [f["id"], *f.get("aliases", [])]):
        return "恶意包（MAL-）"
    if f["sev"] == "CRITICAL" and not f["fix"]:
        return "CRITICAL，没有修复版本：换掉这个包或版本"
    if f["sev"] in ("HIGH", "CRITICAL") and f["fix"]:
        return f"{f['sev']}，已有修复版本：请升级"
    return None


def cmd_osv() -> int:
    mode, base, head = os.environ["MODE"], os.environ["BASE"], os.environ["HEAD_SHA"]
    detail = os.environ.get("DETAIL") == "true"
    compare = mode == "pr" and os.environ.get("LOCK_CHANGED") == "true"
    lock_re = lockfile_re()
    tmp = os.environ.get("RUNNER_TEMP") or "."
    out_dir = reports_dir()
    summary = []

    class Fail(Exception):
        pass

    def lockfiles(tree):
        return sorted(p for p in tree_files(tree) if lock_re.search(p) and "/node_modules/" not in "/" + p)

    def extract(tree, files, root):
        for f in files:
            data = git("show", f"{tree}:{f}")
            os.makedirs(os.path.dirname(os.path.join(root, f)) or root, exist_ok=True)
            with open(os.path.join(root, f), "wb") as fh:
                fh.write(data)

    def scan(root, files, label):
        if not files:
            return {}
        args = ["osv-scanner", "scan", "source", "--format", "json", "--no-resolve", "--no-call-analysis=all"]
        for f in files:
            name = f.rsplit("/", 1)[-1]
            # requirements-dev.txt 这类非标准文件名要显式指定解析器
            args += ["-L", f"requirements.txt:{f}" if name.startswith("requirements") and name != "requirements.txt" else f]
        p = subprocess.run(args, cwd=root, capture_output=True, text=True)
        with open(os.path.join(out_dir, f"osv-{label}.json"), "w") as fh:
            fh.write(p.stdout)
        # 0 没漏洞，1 有漏洞，128 没找到可扫的包；其余是出错（含网络失败）
        if p.returncode not in (0, 1, 128):
            raise Fail(f"osv-scanner 扫 {label} 出错（退出码 {p.returncode}）：" + " | ".join(p.stderr.strip().splitlines()[-2:]))
        if p.returncode == 128 or not p.stdout.strip():
            return {}
        return osv_collect(json.loads(p.stdout), root)

    try:
        head_files = lockfiles(head)
        summary.append(f"锁文件：{len(head_files)} 个。")
        head_found = scan(os.getcwd(), head_files, "head")
        new_keys = set()
        if compare:
            base_root = os.path.join(tmp, "security-osv-base")
            base_files = lockfiles(base)
            # base 的扫描也带上 base 的 osv-scanner.toml，两边按同一份配置比
            extract(base, base_files + [p for p in tree_files(base) if p.rsplit("/", 1)[-1] == "osv-scanner.toml"], base_root)
            base_found = scan(base_root, base_files, "base")
            new_keys = set(head_found) - set(base_found)
            summary.append(f"对比 base（{base[:10]}）和 head（{head[:10]}）：head 新出现 {len(new_keys)} 条。")
        elif mode == "pr":
            summary.append("这个 PR 没改锁文件，只扫 head，不会因为已有问题变红。")
        else:
            summary.append("推送 / 定时只出清单，不变红。")
    except (Fail, subprocess.CalledProcessError) as e:
        msg = str(e) if isinstance(e, Fail) else f"git {' '.join(e.cmd[1:3])} 失败：{(e.stderr or b'').decode('utf-8', 'replace').strip()[-300:]}"
        annotate("error", msg, title="osv-scanner")
        write_summary(["## osv-scanner", ""] + summary + ["", f"**没扫完：{msg}**"])
        return 1

    blocking = sorted(((head_found[k], r) for k in new_keys if (r := blocking_reason(head_found[k]))),
                      key=lambda fr: (fr[0]["src"], fr[0]["name"], fr[0]["id"]))
    blocking_ids = {id(f) for f, _ in blocking}
    others = [f for f in head_found.values() if id(f) not in blocking_ids]
    lines = ["## osv-scanner", ""] + summary + [""]
    if blocking:
        lines += [f"**这个 PR 新带进来 {len(blocking)} 条要处理的问题（恶意包、CRITICAL 无修复、HIGH / CRITICAL 有修复）：**", "",
                  "| 锁文件 | 包 | 版本 | 漏洞 | 严重度 | 为什么红 |", "|---|---|---|---|---|---|"]
        for f, reason in blocking:
            ids = ", ".join([f["id"]] + f["aliases"][:2])
            lines.append(f"| {md_code(f['src'])} | {md_code(f['name'])} | {md_code(f['version'])} | {ids} | {f['sev']} | {reason} |")
            annotate("error", f"{f['name']}@{f['version']}（{f['src']}）：{f['id']}，{reason}", title="osv-scanner")
        lines.append("")
    sev_order = ["CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN"]
    if others:
        cnt = collections.Counter((f["eco"], f["sev"]) for f in others)
        lines += [f"其余发现 {len(others)} 条（已有的，或严重度 / 修复版本不到变红的线）：", "",
                  "| 生态 | 严重度 | 数量 | 其中有修复版本 |", "|---|---|---|---|"]
        for (eco, sev), n in sorted(cnt.items(), key=lambda kv: (kv[0][0], sev_order.index(kv[0][1]))):
            fixable = sum(1 for f in others if f["eco"] == eco and f["sev"] == sev and f["fix"])
            lines.append(f"| {eco} | {sev} | {n} | {fixable} |")
        lines.append("")
        if detail:
            lines += ["<details><summary>明细</summary>", "", "| 锁文件 | 包 | 版本 | 漏洞 | 严重度 | 有修复 |", "|---|---|---|---|---|---|"]
            for f in sorted(others, key=lambda f: (sev_order.index(f["sev"]), f["src"], f["name"]))[:300]:
                lines.append(f"| {md_code(f['src'])} | {md_code(f['name'])} | {md_code(f['version'])} | {f['id']} | {f['sev']} | {'是' if f['fix'] else '否'} |")
            if len(others) > 300:
                lines.append(f"| … | 另有 {len(others) - 300} 条见 artifact | | | | |")
            lines += ["", "</details>", ""]
    elif not blocking:
        lines.append("没有已知漏洞。")
    write_summary(lines)
    return 1 if blocking else 0


# ---------------------------------------------------------------- zizmor

def zizmor_primary(f: dict) -> tuple[str, int]:
    for loc in f.get("locations", []):
        sym = loc.get("symbolic", {})
        if sym.get("kind") == "Primary":
            path = (sym.get("key", {}).get("Local") or {}).get("verbatim_path", "")
            path = path[2:] if path.startswith("./") else path
            row = ((loc.get("concrete") or {}).get("location") or {}).get("start_point", {}).get("row", 0) + 1
            return path, row
    return "", 0


# --collect=all：不按 .gitignore 跳过文件；--strict-collection：语法 / schema 错的文件直接报错（判红），不是警告后跳过；
# --no-ignores：行内 # zizmor: ignore 由 PR 自己写，不算数（配置文件里的 ignore 规则也一并不认）。
# 要放行的只认 EXEMPTIONS_PATH，且从可信的提交读（见 exemptions_ref）
ZIZMOR_ARGS = ("zizmor", "--offline", "--no-exit-codes", "--collect=all", "--strict-collection", "--no-ignores",
               "--format", "json", ".")


def run_zizmor() -> subprocess.CompletedProcess:
    return subprocess.run(list(ZIZMOR_ARGS), capture_output=True, text=True)


# 豁免文件：每条 [[zizmor]] 写 rule（zizmor 规则名）、file（仓根起的路径）、reason（为什么可以放行），三项都必填。
# 只放行列出的（规则, 文件），不按严重度、不按目录。缺项、多出认不出的键、格式错都判红。
EXEMPTIONS_PATH = ".github/security-exemptions.toml"
EXEMPTION_KEYS = ("rule", "file", "reason")


def exemptions_ref(mode: str, base: str, default_branch: str, event: str, cwd=None) -> str | None:
    """读豁免文件用哪个提交。PR / 推送用 base：PR 自己加的、推送带进来的豁免这次都不算数。
    全量用默认分支（检出是 fetch-depth: 0，远端分支都在 refs/remotes/origin/ 下），手动在别的分支上跑也只认默认分支上的；
    定时只在默认分支上跑，取不到默认分支名时用检出的提交。都定不下来返回 None：不用豁免，只会更严。"""
    if mode != "full":
        return base
    if default_branch:
        ref = f"refs/remotes/origin/{default_branch}"
        if subprocess.run(["git", "rev-parse", "--verify", "-q", f"{ref}^{{commit}}"], cwd=cwd,
                          capture_output=True).returncode == 0:
            return ref
    if event == "schedule":
        return "HEAD"
    return None


def has_exemptions_file(ref: str, cwd=None) -> bool:
    return bool(git("ls-tree", "-z", "--full-tree", ref, "--", EXEMPTIONS_PATH, cwd=cwd).strip(b"\0"))


def load_exemptions(ref: str, cwd=None) -> tuple[list[dict], list[str]]:
    """读 ref 上的豁免文件，返回（有效条目, 问题）。没有这个文件就是（[], []）。问题每条都判红；
    有问题的条目不生效，其余条目照常生效。git 读不了（ref 或对象不在本地）抛 CalledProcessError。"""
    listing = git("ls-tree", "-z", "--full-tree", ref, "--", EXEMPTIONS_PATH, cwd=cwd).decode("utf-8", "replace").strip("\0")
    if not listing:
        return [], []
    mode_, kind, obj = listing.split("\t", 1)[0].split()
    if kind != "blob" or mode_ not in ("100644", "100755"):
        return [], [f"{EXEMPTIONS_PATH} 不是普通文件（{mode_} {kind}），豁免一条都不生效"]
    try:
        doc = tomllib.loads(git("cat-file", "blob", obj, cwd=cwd).decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        return [], [f"{EXEMPTIONS_PATH} 不是合法的 UTF-8 TOML（{e}），豁免一条都不生效"]
    problems = []
    unknown = sorted(set(doc) - {"zizmor"})
    if unknown:
        problems.append(f"{EXEMPTIONS_PATH} 里有认不出的键：{', '.join(unknown)}（只认 [[zizmor]]）")
    items = doc.get("zizmor", [])
    if not isinstance(items, list):
        problems.append(f"{EXEMPTIONS_PATH} 里 zizmor 要写成 [[zizmor]] 条目")
        items = []
    entries = []
    for n, it in enumerate(items, 1):
        if not isinstance(it, dict):
            problems.append(f"{EXEMPTIONS_PATH} 第 {n} 条 [[zizmor]] 不是表")
            continue
        missing = [k for k in EXEMPTION_KEYS if not isinstance(it.get(k), str) or not it[k].strip()]
        extra = sorted(set(it) - set(EXEMPTION_KEYS))
        if missing or extra:
            what = "、".join(([f"缺 {'、'.join(missing)}（必填、不能为空）"] if missing else [])
                            + ([f"认不出的键 {', '.join(extra)}"] if extra else []))
            problems.append(f"{EXEMPTIONS_PATH} 第 {n} 条 [[zizmor]]（rule={it.get('rule')!r}，file={it.get('file')!r}）{what}，这条不生效")
            continue
        path = it["file"].strip()
        path = path[2:] if path.startswith("./") else path
        entries.append({"n": n, "rule": it["rule"].strip(), "file": path, "reason": " ".join(it["reason"].split()), "hits": 0})
    return entries, problems


def github_api_json(url: str, token: str) -> dict:
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}",
                                               "User-Agent": "md5labs-security-check"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def repo_private(event_value: str, *, repo: str = "", token: str = "", api: str = "https://api.github.com",
                 fetch=github_api_json) -> bool | None:
    """仓库是不是私有。先看事件里的 repository.private（定时事件的 payload 里没有），没有就用 job 令牌查
    GET /repos/{repo}。查不到返回 None，调用方按公开仓对待（不多写位置）。"""
    if event_value in ("true", "false"):
        return event_value == "true"
    if not repo or not token:
        return None
    try:
        v = fetch(f"{api.rstrip('/')}/repos/{repo}", token).get("private")
    except Exception as e:  # 网络、权限、限流：都按公开仓对待
        print(f"查仓库可见性失败（{type(e).__name__}: {e}），按公开仓对待")
        return None
    return v if isinstance(v, bool) else None


def cmd_visibility() -> int:
    """写 step 输出 repo_private=true|false，给 zizmor 定判红的发现要不要总是写位置。总是返回 0。"""
    private = repo_private(os.environ.get("EVENT_PRIVATE", ""), repo=os.environ.get("GITHUB_REPOSITORY", ""),
                           token=os.environ.get("GH_TOKEN", ""), api=os.environ.get("GITHUB_API_URL") or "https://api.github.com")
    write_output(repo_private=str(bool(private)).lower())
    print({True: "私有仓", False: "公开仓", None: "查不到可见性，按公开仓对待"}[private])
    return 0


def cmd_zizmor() -> int:
    mode, base, head = os.environ["MODE"], os.environ["BASE"], os.environ["HEAD_SHA"]
    detail = os.environ.get("DETAIL") == "true"
    # 判红的发现写不写位置（annotation 的文件:行）：私有仓总是写；公开仓的 annotation 谁都看得到，位置等于告诉外人
    # 哪个工作流可被利用，所以仍按 summary-detail（false 时全量模式只写规则和数量）。PR 上是这个 PR 自己带进来的，照常写。
    private = os.environ.get("REPO_PRIVATE") == "true"
    show_location = detail or mode != "full" or private
    out = reports_dir()
    p = run_zizmor()
    with open(os.path.join(out, "zizmor.json"), "w") as fh:
        fh.write(p.stdout)
    with open(os.path.join(out, "zizmor.log"), "w") as fh:
        fh.write(p.stderr)
    if p.returncode != 0:
        msg = f"zizmor 运行出错（退出码 {p.returncode}）：{' '.join(p.stderr[-600:].split())}"
        annotate("error", msg, title="zizmor")
        write_summary(["## zizmor", "", f"**没扫完：{msg}**", ""])
        return 1
    findings = json.loads(p.stdout)  # 带 ignored 标记的也照样计入
    changed = None if mode == "full" else set(changed_files(base, head))
    ex_ref = exemptions_ref(mode, base, os.environ.get("DEFAULT_BRANCH", ""), os.environ.get("EVENT", ""))
    entries, ex_problems, ex_note = [], [], None
    if ex_ref is None:
        if has_exemptions_file("HEAD"):
            ex_note = "取不到默认分支，这次不用豁免文件（只会更严）"
            annotate("warning", ex_note, file=EXEMPTIONS_PATH, title="zizmor 豁免")
    else:
        try:
            entries, ex_problems = load_exemptions(ex_ref)
        except subprocess.CalledProcessError as e:
            ex_problems = [f"读 {ex_ref} 上的 {EXEMPTIONS_PATH} 失败：{(e.stderr or b'').decode('utf-8', 'replace').strip()[-300:]}"]
    exempt_by = {(e["rule"], e["file"]): e for e in reversed(entries)}  # 同一（规则, 文件）写了多条，记在第一条上
    rows = []
    for f in findings:
        path, row = zizmor_primary(f)
        sev = f.get("determinations", {}).get("severity", "Unknown")
        ident = f.get("ident", "?")
        ex = exempt_by.get((ident, path))
        if ex:
            ex["hits"] += 1
        blocks = sev == "High" and (changed is None or path in changed) and not ex
        rows.append({"ident": ident, "desc": f.get("desc", ""), "sev": sev, "exempt": bool(ex),
                     "conf": f.get("determinations", {}).get("confidence", ""), "path": path, "row": row, "blocks": blocks})
    blocking = [r for r in rows if r["blocks"]]
    exempted = [r for r in rows if r["exempt"]]
    others = [r for r in rows if not r["blocks"] and not r["exempt"]]
    scope = "全量" if mode == "full" else "改到的 .github 文件里的 high 才变红"
    lines = ["## zizmor", "", f"范围：{scope}。发现 {len(rows)} 条，变红 {len(blocking)} 条"
             + (f"，按豁免文件放行 {len(exempted)} 条" if entries or ex_problems else "") + "。", ""]
    if blocking and not detail and mode == "full":
        cnt = collections.Counter(r["ident"] for r in blocking)
        lines += [f"变红的（只写数量和类型{'，位置见 annotation' if private else ''}）：", ""] + [f"- {ident}：{n} 条" for ident, n in cnt.most_common()] + [""]
    elif blocking:
        lines += ["| 文件 | 行 | 规则 | 说明 | 把握 |", "|---|---|---|---|---|"]
        for r in blocking:
            lines.append(f"| {md_code(r['path'])} | {r['row']} | {r['ident']} | {r['desc']} | {r['conf']} |")
        lines.append("")
    for r in (blocking if show_location else []):
        annotate("error", f"{r['desc']}（high）", file=r["path"], line=r["row"], title=f"zizmor {r['ident']}")
    for msg in ex_problems:
        annotate("error", msg, file=EXEMPTIONS_PATH, title="zizmor 豁免")
    if ex_note:
        lines += [f"**{ex_note}**", ""]
    if entries or ex_problems:
        src = "默认分支" if mode == "full" else "base"
        lines += [f"豁免（{md_code(EXEMPTIONS_PATH)}，读的是{src}上的版本）：", ""]
        lines += [f"- **判红：{md_code(m)}**" for m in ex_problems]
        if entries:
            lines += ([""] if ex_problems else []) + ["| 规则 | 文件 | 理由 | 放行条数 |", "|---|---|---|---|"]
            lines += [f"| {md_code(e['rule'])} | {md_code(e['file'])} | {md_code(e['reason'])} | {e['hits']} |" for e in entries]
        lines.append("")
    if others:
        cnt = collections.Counter((r["sev"], r["ident"]) for r in others)
        order = ["High", "Medium", "Low", "Informational", "Unknown"]
        lines += ["其余发现（不变红）：", "", "| 严重度 | 规则 | 数量 |", "|---|---|---|"]
        for (sev, ident), n in sorted(cnt.items(), key=lambda kv: (order.index(kv[0][0]) if kv[0][0] in order else 9, kv[0][1])):
            lines.append(f"| {sev} | {ident} | {n} |")
        lines.append("")
        if detail:
            lines += ["<details><summary>明细</summary>", "", "| 文件 | 行 | 严重度 | 规则 |", "|---|---|---|---|"]
            lines += [f"| {md_code(r['path'])} | {r['row']} | {r['sev']} | {r['ident']} |" for r in others[:300]]
            lines += ["", "</details>", ""]
    write_summary(lines)
    return 1 if blocking or ex_problems else 0


# ---------------------------------------------------------------- 新依赖闸：解析锁文件、判来源

NPM_REGISTRY = "https://registry.npmjs.org/"
# 同步 npm 的公共镜像：包名、发布时间和 npm 一致，按包名去 npm 查。不在表里的来源一律「无法核实」。
NPM_MIRRORS = (
    "https://registry.npmjs.org/",
    "https://registry.yarnpkg.com/",
    "https://registry.npmmirror.com/",
    "https://registry.npm.taobao.org/",
    "https://mirrors.cloud.tencent.com/npm/",
    "https://mirrors.huaweicloud.com/repository/npm/",
    "https://repo.huaweicloud.com/repository/npm/",
)
PYPI_SIMPLE = "https://pypi.org/simple"
PYPI_MIRRORS = frozenset({
    "https://pypi.org/simple",
    "https://pypi.python.org/simple",
    "https://pypi.tuna.tsinghua.edu.cn/simple",
    "https://mirrors.aliyun.com/pypi/simple",
    "https://mirrors.cloud.tencent.com/pypi/simple",
    "https://repo.huaweicloud.com/repository/pypi/simple",
    "https://mirrors.huaweicloud.com/repository/pypi/simple",
    "https://pypi.mirrors.ustc.edu.cn/simple",
    "https://mirrors.bfsu.edu.cn/pypi/web/simple",
    "https://mirror.sjtu.edu.cn/pypi/web/simple",
})

# ---------------------------------------------------------------- 新依赖闸：registry 配置文件

# 能把 npm / PyPI 的源改到别处的配置。锁文件里没写来源的条目（package-lock 没有 resolved、pnpm 只记 integrity、
# requirements 里的包）实际从这些配置指的源装，配置指到白名单以外时这些条目就核实不了。PR 改了它们也进提醒名单。
NPM_REGISTRY_CONFIG_NAMES = frozenset({".npmrc", ".yarnrc", ".yarnrc.yml", "pnpm-workspace.yaml"})
PYPI_REGISTRY_CONFIG_NAMES = frozenset({"pip.conf", "pip.ini", "uv.toml"})
REGISTRY_CONFIG_NAMES = NPM_REGISTRY_CONFIG_NAMES | PYPI_REGISTRY_CONFIG_NAMES


def npm_registry_ok(url: str) -> bool:
    url = url.strip().strip("'\"")
    return (url if url.endswith("/") else url + "/") in NPM_MIRRORS


def _walk(obj, path=()):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _walk(v, path + (str(k),))
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v, path)
    else:
        yield path, obj


def parse_registry_config(path: str, text: str) -> dict:
    """返回这个文件里指到白名单以外的源：{"npm_all": [...], "npm_scopes": {"@scope": url}, "pypi": [...]}。解析不了抛错（判红）。"""
    name = path.rsplit("/", 1)[-1]
    ov = {"npm_all": [], "npm_scopes": {}, "pypi": []}
    if name == ".npmrc":
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith(("#", ";")) or "=" not in line:
                continue
            key, val = (x.strip() for x in line.split("=", 1))
            if key == "registry" and not npm_registry_ok(val):
                ov["npm_all"].append(val)
            elif (m := re.match(r"^(@[^:]+):registry$", key)) and not npm_registry_ok(val):
                ov["npm_scopes"][m.group(1).lower()] = val
    elif name == ".yarnrc":
        import shlex
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = shlex.split(line)
            if len(parts) < 2:
                continue
            key, val = parts[0], parts[1]
            if key == "registry" and not npm_registry_ok(val):
                ov["npm_all"].append(val)
            elif (m := re.match(r"^(@[^:]+):registry$", key)) and not npm_registry_ok(val):
                ov["npm_scopes"][m.group(1).lower()] = val
    elif name in (".yarnrc.yml", "pnpm-workspace.yaml"):
        for doc in yaml_load_all_strict(text):
            for keys, val in _walk(doc):
                if not keys or "registr" not in keys[-1].lower():
                    continue
                if isinstance(val, str) and npm_registry_ok(val):
                    continue
                if "npmScopes" in keys and keys.index("npmScopes") + 1 < len(keys):
                    ov["npm_scopes"]["@" + keys[keys.index("npmScopes") + 1].lstrip("@").lower()] = str(val)
                else:
                    ov["npm_all"].append(str(val))
    elif name in ("pip.conf", "pip.ini"):
        import configparser
        cp = configparser.ConfigParser(strict=True, interpolation=None)
        cp.read_string(text)
        for section in cp.sections():
            for key, val in cp.items(section):
                if key.replace("_", "-") in ("index-url", "extra-index-url", "find-links", "index"):
                    ov["pypi"] += [u for u in val.split() if u.rstrip("/") not in PYPI_MIRRORS]
    elif name in ("uv.toml", "pyproject.toml"):
        doc = tomllib.loads(text)
        if name == "pyproject.toml":
            doc = (doc.get("tool") or {}).get("uv") or {}
        for keys, val in _walk(doc):
            if not keys:
                continue
            if keys[-1] in ("index-url", "extra-index-url", "find-links") or (keys[-1] == "url" and "index" in keys[:-1]):
                if str(val).rstrip("/") not in PYPI_MIRRORS:
                    ov["pypi"].append(str(val))
    return ov


def registry_overrides(tree: str) -> dict:
    """树里所有 registry 配置合起来（任何目录都算，宁可多判）。"""
    total = {"npm_all": [], "npm_scopes": {}, "pypi": []}
    for path in tree_files(tree):
        base = path.rsplit("/", 1)[-1]
        if base not in REGISTRY_CONFIG_NAMES and base != "pyproject.toml":
            continue
        if "/node_modules/" in "/" + path:
            continue
        text = git("show", f"{tree}:{path}").decode("utf-8")
        try:
            ov = parse_registry_config(path, text)
        except Exception as e:
            raise RuntimeError(f"解析 registry 配置 {path} 失败：{e}") from None
        total["npm_all"] += [f"{u}（{path}）" for u in ov["npm_all"]]
        total["npm_scopes"].update({k: f"{v}（{path}）" for k, v in ov["npm_scopes"].items()})
        total["pypi"] += [f"{u}（{path}）" for u in ov["pypi"]]
    return total


def npm_config_source(name: str, ov: dict | None) -> str:
    """锁文件没记来源的 npm 包：看配置把它的 registry 指到了哪。"""
    if ov:
        scope = name.split("/", 1)[0].lower() if name.startswith("@") else None
        if scope and scope in ov["npm_scopes"]:
            return f"unknown:registry 被配置改到 {ov['npm_scopes'][scope]}"
        if ov["npm_all"]:
            return "unknown:registry 被配置改到 " + "、".join(ov["npm_all"])[:300]
    return CHECK


def pypi_config_source(ov: dict | None) -> str:
    if ov and ov["pypi"]:
        return "unknown:PyPI 源被配置改到 " + "、".join(ov["pypi"])[:300]
    return CHECK


# 每条解析结果是 (生态, 包名, 来源)。来源：
#   "check"            按包名去 npm / PyPI 查首次发布时间
#   "skip:<原因>"      设计上不查（Go 模块）
#   "unknown:<来源>"   来源认不出，没法核实 → 红
CHECK = "check"


def _segments_ok(path: str) -> bool:
    return all(seg not in ("", ".", "..") for seg in path.split("/"))


def npm_tarball_ok(name: str, version: str, resolved: str) -> bool:
    """resolved 要精确是认得的源上这个包这个版本的 tarball：<源前缀><名>/-/<去 scope 的名>-<版本>.tgz。
    解码前后都不许有 . / .. / 空路径段，不许带 query、fragment、账号口令、端口，防 ../ 或 %2e%2e 绕到别的包。"""
    if not version:
        return False
    try:
        u = urllib.parse.urlsplit(resolved)
    except ValueError:
        return False
    if u.scheme != "https" or u.query or u.fragment or u.username or u.password or u.port is not None:
        return False
    expected = f"{name}/-/{name.rsplit('/', 1)[-1]}-{version}.tgz"
    for prefix in NPM_MIRRORS:
        p = urllib.parse.urlsplit(prefix)
        if u.hostname != p.hostname or not u.path.startswith(p.path):
            continue
        rest = u.path[len(p.path):]
        decoded = urllib.parse.unquote(rest)
        if _segments_ok(rest) and _segments_ok(decoded) and decoded == expected:
            return True
    return False


def npm_source(name: str, resolved: str, version: str = "", ov: dict | None = None) -> str:
    if not resolved:
        return npm_config_source(name, ov)  # 没写 resolved：从配置的 registry 装，按包名查 npm
    if npm_tarball_ok(name, version, resolved):
        # npm 默认会把锁文件里 npmjs 的地址换成配置的 registry（replace-registry-host），配置改了源就不能信 resolved
        return npm_config_source(name, ov)
    return f"unknown:{resolved}"


def npm_lock(text: str, ov: dict | None = None):
    doc = json.loads(text)
    if "packages" in doc:
        for key, v in doc["packages"].items():
            if "node_modules/" not in key or v.get("link"):
                continue  # 根项目和工作区包
            name = v.get("name") or key.rsplit("node_modules/", 1)[1]
            yield "npm", name, npm_source(name, v.get("resolved", ""), v.get("version", ""), ov)
    else:  # lockfileVersion 1
        stack = [doc.get("dependencies") or {}]
        while stack:
            for name, v in stack.pop().items():
                version = v.get("version", "")
                if version.startswith(("file:", "link:")):
                    continue
                yield "npm", name, npm_source(name, v.get("resolved", ""), version, ov)
                stack.append(v.get("dependencies") or {})


def load_yaml_module():
    """PyYAML：工作流把钉了 SHA-256 的纯 Python 版放在 SECURITY_PYDEPS；拿不到就报错（调用方判红），不退回正则。"""
    extra = os.environ.get("SECURITY_PYDEPS")
    if extra and extra not in sys.path:
        sys.path.insert(0, extra)
    try:
        import yaml
    except ImportError:
        raise RuntimeError("没有 PyYAML，pnpm 锁文件 / YAML 配置没法可靠解析") from None
    return yaml


def yaml_load_all_strict(text: str) -> list:
    """按 YAML 解析（可多文档），重复键报错：同一个包写两遍时不能只信后一份。"""
    yaml = load_yaml_module()

    class StrictLoader(yaml.SafeLoader):
        pass

    def construct_mapping(loader, node, deep=False):
        loader.flatten_mapping(node)
        seen = set()
        for key_node, _ in node.value:
            key = loader.construct_object(key_node, deep=True)
            if key in seen:
                raise ValueError(f"重复键 {key!r}（第 {key_node.start_mark.line + 1} 行）")
            seen.add(key)
        return yaml.SafeLoader.construct_mapping(loader, node, deep)

    StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, construct_mapping)
    return list(yaml.load_all(text, Loader=StrictLoader))


PNPM_RESOLUTION_KEYS = frozenset({"integrity", "tarball", "commit", "repo", "type", "directory", "path"})


def pnpm_source(name: str, ver: str, res: dict, ov: dict | None = None) -> str:
    """pnpm 只在包来自 registry 时只记 integrity；记了 tarball / commit / repo / type 的是别的来源。
    只记 integrity 时 pnpm 用的是 .npmrc 等配置里的 registry，配置指到白名单以外就核实不了。"""
    if "://" in ver or ver.startswith(("git", "github:")):
        return f"unknown:{ver}"
    if set(res) == {"integrity"}:
        return npm_config_source(name, ov)
    if set(res) <= {"integrity", "tarball"} and "tarball" in res and npm_tarball_ok(name, ver, res["tarball"]):
        return npm_config_source(name, ov)
    return "unknown:" + ", ".join(f"{k}={v}" for k, v in sorted(res.items()) if k != "integrity")


def pnpm_lock(text: str, ov: dict | None = None):
    """用 YAML 解析器读 packages[键]['resolution']；解析失败、重复键、认不出的版本或结构都抛错（判红）。"""
    docs = [d for d in yaml_load_all_strict(text) if d is not None]
    if not docs:
        raise ValueError("pnpm 锁文件是空的")
    for doc in docs:
        if not isinstance(doc, dict):
            raise ValueError("pnpm 锁文件顶层不是映射")
        version = str(doc.get("lockfileVersion", ""))
        if not re.match(r"^(6|9)\.\d+$", version):
            raise ValueError(f"认不出的 pnpm lockfileVersion {version!r}")
        packages = doc.get("packages") or {}
        if not isinstance(packages, dict):
            raise ValueError("packages 不是映射")
        for key, val in packages.items():
            if not isinstance(key, str) or not isinstance(val, dict):
                raise ValueError(f"认不出的 packages 条目 {key!r}")
            k = re.sub(r"\(.*$", "", key[1:] if key.startswith("/") else key)  # v6 的前导 / 和 peer 后缀
            at = k.find("@", 1)
            if at <= 0:
                raise ValueError(f"认不出的包名 {key!r}")
            name, ver = k[:at], k[at + 1:]
            if ver.startswith(("link:", "file:", "workspace:")):
                continue  # 仓里自己的包
            res = val.get("resolution")
            if (not isinstance(res, dict) or not res or not set(res) <= PNPM_RESOLUTION_KEYS
                    or not all(isinstance(v, str) for v in res.values())):
                raise ValueError(f"{key!r} 的 resolution 认不出：{res!r}")
            yield "npm", name, pnpm_source(name, ver, res, ov)


def pypi_index_source(url: str) -> str:
    return CHECK if url.rstrip("/") in PYPI_MIRRORS else f"unknown:{url}"


def uv_lock(text: str, ov: dict | None = None):
    for p in tomllib.loads(text).get("package", []):
        src = p.get("source", {})
        if any(k in src for k in ("editable", "virtual", "directory", "path")):
            continue  # 仓里自己的包
        if "registry" in src:
            yield "PyPI", p["name"], pypi_index_source(src["registry"])
        else:
            yield "PyPI", p["name"], "unknown:" + (src.get("git") or src.get("url") or json.dumps(src, ensure_ascii=False))


def poetry_lock(text: str, ov: dict | None = None):
    for p in tomllib.loads(text).get("package", []):
        src = p.get("source") or {}
        kind = src.get("type")
        if kind in ("directory", "file"):
            continue
        if not kind:
            yield "PyPI", p["name"], CHECK
        elif kind == "legacy":
            yield "PyPI", p["name"], pypi_index_source(src.get("url", ""))
        else:
            yield "PyPI", p["name"], f"unknown:{kind} {src.get('url', '')}".rstrip()


# requirements 文件里放行的选项：不改包从哪来的。其余选项（-r / -c 包含、未知选项、缩写、指到白名单以外的源）
# 一律让整份文件的包判「无法核实」，并多记一条以选项本身为名的条目，只有选项没有包的文件也红。
_REQ_SAFE_FLAGS = frozenset({"--require-hashes", "--prefer-binary", "--pre", "--no-index"})
_REQ_SAFE_VALUE_OPTS = frozenset({"--only-binary", "--no-binary"})
_REQ_INDEX_OPTS = frozenset({"-i", "--index-url", "--extra-index-url"})


def _req_logical_lines(text: str) -> list[str]:
    """pip 的顺序：先接续行（行尾反斜杠），再去注释（行首 # 或空白后的 #）。"""
    joined, buf = [], ""
    for raw in text.splitlines():
        if raw.endswith("\\"):
            buf += raw[:-1]
            continue
        joined.append(buf + raw)
        buf = ""
    if buf:
        joined.append(buf)
    return [re.split(r"(^|\s)#", l, maxsplit=1)[0].strip() for l in joined]


def _local_relative(path: str) -> bool:
    return bool(path) and "://" not in path and not path.startswith(("/", "~", "\\")) and not re.match(r"^[A-Za-z]:", path) \
        and not path.startswith(("git+", "hg+", "svn+", "bzr+"))


def _req_option_problem(line: str) -> str | None:
    """以 - 开头的一行：放行返回 None，否则返回原因。"""
    m = re.match(r"^(--[A-Za-z][A-Za-z-]*|-[A-Za-z])(?:=|\s+)?(.*)$", line)
    if not m:
        return f"认不出的选项 {line}"
    opt, val = m.group(1), m.group(2).strip()
    if opt in _REQ_SAFE_FLAGS and not val:
        return None
    if opt in _REQ_SAFE_VALUE_OPTS and val and " " not in val:
        return None
    if opt in ("-e", "--editable") and _local_relative(val):
        return None
    if opt in _REQ_INDEX_OPTS and val.rstrip("/") in PYPI_MIRRORS:
        return None
    return f"选项 {line}"


def requirements(text: str, ov: dict | None = None):
    pkgs, problems = [], []
    for line in _req_logical_lines(text):
        if not line:
            continue
        if line.startswith("-"):
            if (p := _req_option_problem(line)):
                problems.append(p)
            continue
        tokens = line.split()
        spec_tokens, rest = [], []
        for i, t in enumerate(tokens):
            if t.startswith("--"):
                rest = tokens[i:]
                break
            spec_tokens.append(t)
        spec = " ".join(spec_tokens)
        j = 0
        while j < len(rest):  # 包名后面只许跟 --hash
            if rest[j].startswith("--hash="):
                j += 1
            elif rest[j] == "--hash" and j + 1 < len(rest):
                j += 2
            else:
                problems.append(f"选项 {' '.join(rest[j:])}")
                break
        if _local_relative(spec) and spec.startswith("."):
            continue  # 仓里自己的本地包
        m = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)\s*(\[[^\]]*\])?\s*(.*)$", spec)
        if m and m.group(3).lstrip().startswith("@"):
            pkgs.append((m.group(1), f"unknown:{m.group(3).lstrip()[1:].strip()[:200]}"))
            continue
        if not m or "://" in spec.split(";")[0]:
            pkgs.append((spec[:120], f"unknown:直接地址 {spec[:200]}"))
            continue
        pkgs.append((m.group(1), pypi_config_source(ov)))
    for name, source in pkgs:
        yield "PyPI", name, (f"unknown:文件里有{'、'.join(problems)[:300]}" if problems else source)
    for p in problems:
        yield "PyPI", f"<{p[:120]}>", f"unknown:{p[:300]}"


def go_mod(text: str, ov: dict | None = None):
    in_require = False
    for raw in text.splitlines():
        line = raw.split("//", 1)[0].strip()
        if in_require:
            if line == ")":
                in_require = False
            elif line:
                yield "Go", line.split()[0], "skip:Go 模块不查 registry（设计如此）"
        elif re.match(r"^require\s*\($", line):
            in_require = True
        elif line.startswith("require "):
            yield "Go", line.split()[1], "skip:Go 模块不查 registry（设计如此）"


PARSERS = {"package-lock.json": npm_lock, "pnpm-lock.yaml": pnpm_lock, "uv.lock": uv_lock,
           "poetry.lock": poetry_lock, "go.mod": go_mod}
PARSED_RE = re.compile(r"(^|/)(package-lock\.json|pnpm-lock\.yaml|uv\.lock|poetry\.lock|requirements[^/]*\.txt|go\.mod)$")


def parse_lockfile(path: str, text: str, ov: dict | None = None):
    return PARSERS.get(path.rsplit("/", 1)[-1], requirements)(text, ov)


def dep_key(eco: str, name: str) -> tuple[str, str]:
    return eco, (norm_pkg(name) if eco == "PyPI" else name.lower())


def merge_entries(entries, path: str, found: dict) -> dict:
    for eco, name, source in entries:
        item = found.setdefault(dep_key(eco, name), {"eco": eco, "name": name, "sources": set(), "files": set()})
        item["sources"].add(source)
        item["files"].add(path)
    return found


def collect_deps(tree: str) -> tuple[dict, list[str]]:
    lock_re = lockfile_re()
    found, skipped = {}, []
    ov = registry_overrides(tree)
    for path in sorted(p for p in tree_files(tree) if lock_re.search(p) and "/node_modules/" not in "/" + p):
        if not PARSED_RE.search(path):
            skipped.append(path)
            continue
        text = git("show", f"{tree}:{path}").decode("utf-8")
        try:
            merge_entries(parse_lockfile(path, text, ov), path, found)
        except Exception as e:
            raise RuntimeError(f"解析 {path}（{tree[:10]}）失败：{e}") from None
    return found, skipped


def changed_deps(base_pkgs: dict, head_pkgs: dict) -> list[tuple[dict, bool]]:
    """按（包名, 来源）比：新包名，或已有包名在 head 里多了 base 没有的来源（resolved 换了源、改成 git / tarball）。
    返回 [(只带新来源的条目, 是不是新包名)]。"""
    out = []
    for k in sorted(head_pkgs):
        h, b = head_pkgs[k], base_pkgs.get(k)
        if b is None:
            out.append((h, True))
        elif added := h["sources"] - b["sources"]:
            out.append(({**h, "sources": added}, False))
    return out


def in_body(body: str, eco: str, name: str) -> bool:
    parts = re.split(r"[-_.]+", name.lower()) if eco == "PyPI" else [name.lower()]
    pat = r"[-_.]+".join(re.escape(p) for p in parts)
    return re.search(r"(?<![a-z0-9_.@/-])" + pat + r"(?![a-z0-9_/-])(?!\.[a-z0-9])", body) is not None


class NotFound(Exception):
    pass


def fetch_json(url: str, accept: str, attempts: int = 3, timeout: int = 60, sleep=time.sleep):
    """请求 registry：网络错误、超时、5xx、429 重试，attempts 次都不行抛 RuntimeError（调用方判红并写原因）。"""
    last = None
    for attempt in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": "md5labs-security-check"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise NotFound(url) from None
            last = f"HTTP {e.code}"
            if e.code < 500 and e.code != 429:
                break
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            last = f"{type(e).__name__}: {e}"
        if attempt + 1 < attempts:
            sleep(3 * (attempt + 1))
    raise RuntimeError(f"{url} 请求失败（试了 {attempts} 次）：{last}")


def first_published(eco: str, name: str, fetch=fetch_json) -> datetime.datetime:
    if eco == "npm":
        doc = fetch(NPM_REGISTRY + urllib.parse.quote(name, safe="@"), "application/json")
        created = (doc.get("time") or {}).get("created")
        stamps = [created] if created else []
    else:
        doc = fetch(f"{PYPI_SIMPLE}/{norm_pkg(name)}/", "application/vnd.pypi.simple.v1+json")
        stamps = [f["upload-time"] for f in doc.get("files", []) if f.get("upload-time")]
    if not stamps:
        raise RuntimeError("registry 返回里没有发布时间")
    return min(datetime.datetime.fromisoformat(s.replace("Z", "+00:00")) for s in stamps)


def check_dep(item: dict, *, body: str, need_desc: bool, now: datetime.datetime,
              min_age=datetime.timedelta(hours=24), published_at=first_published) -> tuple[dict, str, list[str]]:
    problems, published = [], ""
    if need_desc and not in_body(body, item["eco"], item["name"]):
        problems.append("没写进 PR 描述")
    sources = item["sources"]
    unknown = sorted(s[len("unknown:"):] for s in sources if s.startswith("unknown:"))
    if unknown:
        problems.append("无法核实：来源不是认得的 npm / PyPI 公共源或其镜像（" + "；".join(u[:200] for u in unknown[:3]) + "）")
    if CHECK in sources and item["eco"] in ("npm", "PyPI"):
        where = item["eco"]
        try:
            t = published_at(item["eco"], item["name"])
            published = t.strftime("%Y-%m-%d %H:%M UTC")
            if now - t < min_age:
                problems.append(f"{where} 上首次发布不满 24 小时（{published}）")
        except NotFound:
            problems.append(f"{where} 上查不到这个包")
        except Exception as e:
            problems.append(f"查 {where} 失败：{e}")
    elif not unknown:
        published = "不查（" + "；".join(sorted(s[len("skip:"):] for s in sources if s.startswith("skip:"))) + "）"
    return item, published, problems


def cmd_deps() -> int:
    mode, base, head = os.environ["MODE"], os.environ["BASE"], os.environ["HEAD_SHA"]
    body = (os.environ.get("PR_BODY") or "").lower()
    dependabot = os.environ.get("PR_AUTHOR") == "dependabot[bot]"
    need_desc = mode == "pr" and not dependabot
    now = datetime.datetime.now(datetime.timezone.utc)
    try:
        base_pkgs, _ = collect_deps(base)
        head_pkgs, skipped = collect_deps(head)
    except Exception as e:  # 解析不了不能放过
        annotate("error", f"解析锁文件失败：{e}", title="新依赖闸")
        return 1
    todo = changed_deps(base_pkgs, head_pkgs)
    n_new = sum(1 for _, is_new in todo if is_new)
    # 写进 PR 描述只要求新包名；已有包名换了来源的照样查来源和 registry
    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(lambda t: check_dep(t[0], body=body, need_desc=need_desc and t[1], now=now), todo))
    changed_names = {id(it) for it, is_new in todo if not is_new}
    bad = [r for r in results if r[2]]
    lines = ["## 新依赖闸", "",
             f"锁文件里新出现 {n_new} 个包名、{len(todo) - n_new} 个已有包名换了来源，不过 {len(bad)} 个。"
             + ("（Dependabot 的 PR，免「写进描述」这条。）" if dependabot and mode == "pr" else "")
             + ("（推送没有 PR 描述，只查 registry。）" if mode != "pr" else ""), ""]
    if results:
        lines += ["| 包 | 生态 | 首次发布 | 结论 |", "|---|---|---|---|"]
        for item, published, problems in results:
            verdict = ("；".join(problems) or "通过").replace("|", "\\|")
            label = md_code(item["name"]) + ("（来源变了）" if id(item) in changed_names else "")
            lines.append(f"| {label} | {item['eco']} | {published or '-'} | {verdict} |")
        lines.append("")
    if bad and need_desc:
        lines.append("新依赖要在 PR 描述里写出包名（说明为什么要加），并等它在 registry 上首次发布满 24 小时再合。")
    if any(any(s.startswith("unknown:") for s in item["sources"]) for item, _, _ in bad):
        lines.append("「无法核实」的包来源不是 npm / PyPI 公共源或认得的镜像（git、tarball 地址、私有源），本闸查不了首次发布时间；"
                     "确实要用就换成公共源的包，或请管理员看过后绕过这次检查。")
    if skipped:
        lines.append("下列锁文件格式本闸不解析，里面的新包没核：" + "、".join(md_code(p) for p in skipped))
        annotate("warning", "有锁文件格式本闸不解析，里面的新包没核：" + ", ".join(skipped), title="新依赖闸")
    for item, _, problems in bad:
        annotate("error", f"{item['name']}（{item['eco']}，{'、'.join(sorted(item['files']))}）：{'；'.join(problems)}", title="新依赖闸")
    write_summary(lines)
    return 1 if bad else 0


COMMANDS = {"prep": cmd_prep, "pin-configs": cmd_pin_configs, "gitleaks": cmd_gitleaks, "osv": cmd_osv,
            "zizmor": cmd_zizmor, "visibility": cmd_visibility, "deps": cmd_deps}


def main(argv: list[str]) -> int:
    if len(argv) != 1 or argv[0] not in COMMANDS:
        print(f"用法：security_checks.py {{{'|'.join(COMMANDS)}}}", file=sys.stderr)
        return 2
    return COMMANDS[argv[0]]()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
