#!/usr/bin/env python3
"""admission.yml（md5labs 各仓共用的自动部署准入检查）的判断逻辑。只用标准库，测试在 tests/test_admission.py。

PR 合并后能不能自动部署，由机器从 diff 判定，不靠作者自报；改动、删除、跳过已有测试，降低阈值，改已上线迁移的，
判「削弱测试」（weakens_tests），不准自动合并也不准自动部署；已有测试挪目录、测试运行器配置有改动的判 manual。子命令：
  analyze   比 base 和 head（按两者的 merge-base 算净改动），输出 JSON：
              {"tier": "auto"|"manual", "reasons": [...], "weakens_tests": bool,
               "weakening": [{"file", "kind", "detail"}], "complete": bool, ...}
            退出码：0 判完且没有削弱；1 判完、有削弱；2 没判完（git 出错、base 取不到、策略文件写错），此时一律 manual。
  publish   按 analyze 的 JSON 写 head 提交的 commit status（context admission，description 开头 auto / manual），
            再维护 PR 标签 deploy:auto / deploy:manual / weakens-tests（标签不存在先建；PR head 已变就不动标签）。

准入策略读 base 提交里的 .github/deploy-policy.yml（没有就用 DEFAULT_POLICY），PR 改不了判它自己的规则；
PR 改了这个文件本身也判 manual。路径匹配规则见 glob_match。
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import re
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request

POLICY_PATH = ".github/deploy-policy.yml"

# 路径匹配规则（glob_match）：不带 / 的式子匹配路径里任一段（目录名或文件名），像 .gitignore；
# 带 / 的从仓根匹配整条路径，* 和 ? 不跨 /，** 跨任意层（含零层）。不分大小写。
DEFAULT_POLICY: dict = {
    # 计费、支付、权限、删除等：碰到就人工部署
    "high_risk_globs": [
        "*billing*", "*payment*", "*payout*", "*stripe*", "*wallet*", "*invoice*", "*subscription*",
        "*refund*", "*checkout*", "*pricing*", "*permission*", "*rbac*", "*auth*", "*credential*",
        "*secret*", "*delet*", "*purge*", "*retention*", "*gdpr*",
    ],
    # 迁移：新增的判 manual；已存在于 base 的被改、被删、被挪走判削弱（migration_modified）
    "migration_globs": ["migrations", "migration", "migrate", "alembic"],
    # 部署脚本、容器和编排清单、反代配置、环境变量样例、CI 配置
    "deploy_globs": [
        "deploy*", "Dockerfile*", "*.dockerfile", "docker-compose*", "compose.yml", "compose.yaml",
        "compose.*.yml", "compose.*.yaml", "k8s", "kubernetes", "kustomize*", "kustomization.yml",
        "kustomization.yaml", "helm", "charts", "Caddyfile*", "*.caddy", "nginx*", ".env*", "*.service",
        "*.timer", "systemd", "terraform", "*.tf", "ansible", "Procfile", "fly.toml", "vercel.json",
        "netlify.toml", "wrangler.toml", "Makefile", "justfile", "infra", "ops",
        ".github/workflows/**", ".github/actions/**",
    ],
    # 测试文件：已有的被删、断言变少、加了跳过，判削弱；新增测试文件、新增测试函数不算
    "test_globs": [
        "tests", "test", "__tests__", "e2e", "spec", "test_*.py", "*_test.py", "conftest.py", "*_test.go",
        "*.test.*", "*.spec.*", "*_spec.rb", "*Test.java", "*Tests.java", "*Test.kt", "*Tests.cs",
    ],
    # true：这个仓永不自动部署
    "manual_only": False,
}
LIST_KEYS = ("high_risk_globs", "migration_globs", "deploy_globs", "test_globs")
BOOL_KEYS = ("manual_only",)

# 阈值在这些文件里找（另加 test_globs 命中的测试文件）。覆盖率按指标给的阈值（lines、branches…）只在覆盖率配置里认。
TEST_CONFIG_GLOBS = [
    "pyproject.toml", "setup.cfg", "tox.ini", "pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml", ".coveragerc",
    "noxfile.py", "package.json", "jest.config.*", "vitest.config.*", "vite.config.*", "vitest.workspace.*", "playwright.config.*", "karma.conf.*",
    ".nycrc*", ".c8rc*", ".mocharc*", "codecov.yml", ".codecov.yml", "Makefile", "justfile",
    ".github/workflows/**",
]
COVERAGE_CONFIG_GLOBS = ["package.json", "jest.config.*", "vitest.config.*", "vite.config.*", ".nycrc*", ".c8rc*", "karma.conf.*",
                         "codecov.yml", ".codecov.yml"]

# 三项声明：写成「无」才算没有；找不到当未声明
DECLARATION_ITEMS = ("风险档", "迁移", "新环境变量")
# 风险档：只有声明为「高」（merge-rules 第三档）才判 manual；低 / 中 / 文档类放行（真实风险仍以 diff 判定为准）。
# 认不出的写法按 manual。迁移、新环境变量两项仍须写「无」。
RISK_TIER_PASS = {"无", "低", "低档", "中", "中档", "文档", "文档类", "一档", "二档", "第一档", "第二档"}
RISK_TIER_HIGH = {"高", "高档", "三档", "第三档"}

LABEL_AUTO = "deploy:auto"
LABEL_MANUAL = "deploy:manual"
LABEL_WEAKENS = "weakens-tests"
LABEL_SPECS = {
    LABEL_AUTO: ("0e8a16", "准入检查：合并后可自动部署"),
    LABEL_MANUAL: ("fbca04", "准入检查：合并后要人工部署"),
    LABEL_WEAKENS: ("d93f0b", "准入检查：改动、删除或跳过了已有测试，降低了阈值，或改了已上线的迁移"),
}

# ---------------------------------------------------------------- 测试内容：断言、跳过、阈值

# 断言：Python assert / self.assertX / pytest.raises、JS expect( / assert.x( / .should、Go t.Error… / testify、Rust assert!…
ASSERT_RE = re.compile(
    r"\bassert\w*!?"
    r"|\bexpect\s*\("
    r"|\b[tb]\.(?:Error|Errorf|Fatal|Fatalf|Fail|FailNow)\s*\("
    r"|\brequire\.\w+\s*\("
    r"|\bpytest\.raises\s*\("
    r"|\bself\.fail\s*\("
    r"|\.should\b"
)

# 跳过：pytest / unittest 的 skip、xfail，JS 的 it.skip / xit / .only（只跑一条等于跳过其余），Go 的 t.Skip，
# Rust 的 #[ignore]，conftest 的 collect_ignore，pytest / jest 配置里排除测试的选项
SKIP_RE = re.compile(
    r"\bpytest\.mark\.(?:skip|skipif|xfail)\b"
    r"|\bpytest\.(?:skip|xfail|importorskip)\s*\("
    r"|\bunittest\.(?:skip\w*|expectedFailure)\b"
    r"|@(?:skip|skipIf|skipUnless|expectedFailure)\b"
    r"|\.skipTest\s*\("
    r"|\b(?:it|test|describe|context|suite|specify)\.(?:skip|todo|fixme|only)\b"
    r"|\b(?:xit|xtest|xdescribe|xcontext|xspecify|fit|fdescribe)\s*\("
    r"|\b[tb]\.Skip(?:f|Now)?\s*\("
    r"|#\[ignore\]"
    r"|\bcollect_ignore(?:_glob)?\b"
    r"|--deselect\b|--ignore(?:-glob)?\b|\btestPathIgnorePatterns\b|\bmodulePathIgnorePatterns\b"
)

FLAG_NUM_RE = re.compile(r"(?<![\w-])--(?P<key>[A-Za-z][\w-]*)(?:=|\s+)[\"']?(?P<num>\d+(?:\.\d+)?)(?P<unit>ms|s|m)?(?![\w.])")
KV_NUM_RE = re.compile(r"(?<![\w.-])[\"']?(?P<key>[A-Za-z_][\w.-]*)[\"']?\s*[:=]\s*[\"']?(?P<num>\d+(?:\.\d+)?)(?P<unit>ms|s|m)?(?![\w.])")
COVERAGE_KEY_RE = re.compile(r"^(?:cov_fail_under|fail_under|min_coverage|minimum_coverage|coverage_threshold|"
                             r"coverage_min|threshold)$")
PER_METRIC_KEYS = {"branches", "functions", "lines", "statements"}

# 被收集的测试函数 / 用例：Python def test*、Go func Test* / Benchmark* / Fuzz* / Example*、JS it( / test( / specify(、
# Rust #[test] / #[tokio::test]、Java / Kotlin / C# 的 @Test、[Test]、[Fact]
TEST_CASE_RE = re.compile(
    r"^\s*(?:async\s+)?def\s+test\w*\s*\("
    r"|^\s*func\s+(?:\(\s*\w+\s+\*?\w+\s*\)\s*)?(?:Test|Benchmark|Fuzz|Example)\w*\s*\("
    r"|(?<![\w.$])(?:it|test|specify)\s*\("
    r"|#\[(?:\w+::)*test\]"
    r"|@Test\b|\[(?:Test|Fact|Theory|TestMethod)\]"
)

# 测试运行器的专用配置：新增、改动、删除、改名都判 manual
RUNNER_CONFIG_GLOBS = [
    "pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml", "conftest.py", ".coveragerc", "noxfile.py", "jest.config.*", "vitest.config.*", "vitest.workspace.*",
    "playwright.config.*", "karma.conf.*", "cypress.config.*", "ava.config.*", ".mocharc*", ".nycrc*", ".c8rc*",
    "codecov.yml", ".codecov.yml",
]
# vite.config.* 里可以写 vitest 的 test 段：新旧任一版有 test 段、文件又改了，整文件算测试运行器配置（不解析 JS）
VITE_CONFIG_GLOBS = ["vite.config.*"]
_VITE_TEST_RE = re.compile(r"(?<![\w.$])test\s*:")
# 通用配置文件只看测试相关的部分：pyproject.toml 既比下面这些节的原文、又用 tomllib 比 tool.pytest* / tool.coverage* / tool.tox* 的值，任一有变就算；这几个看 [tool.pytest…] [tool.coverage…] [pytest] [tool:pytest] [coverage:…] [testenv…] [tox…] 节
SECTIONED_CONFIG_GLOBS = ["pyproject.toml", "setup.cfg", "tox.ini"]
_RUNNER_SECTION_RE = re.compile(r"^\s*\[\s*(?:tool\.pytest|tool\.coverage|tool:pytest|pytest\b|coverage\b|coverage:|"
                                r"testenv|tox\b|tool\.tox)[^\]]*\]", re.IGNORECASE)
# package.json 只看这些键和名字带 test / spec / e2e 的 scripts
PACKAGE_RUNNER_KEYS = ("jest", "vitest", "mocha", "ava", "nyc", "c8", "playwright")
JS_RUNNER_CONFIG_GLOBS = ["jest.config.*", "vitest.config.*", "vitest.workspace.*", "playwright.config.*", "karma.conf.*",
                          "cypress.config.*", "ava.config.*", ".mocharc*"]

# 收集 / 选择范围的设置：这些行新增或改动算 skip_added（范围变窄就等于跳过测试）
SELECT_KEY_RE = re.compile(r"\b(?:testpaths|python_files|python_classes|python_functions|norecursedirs|"
                           r"collect_ignore(?:_glob)?|testMatch|testRegex|testPathIgnorePatterns|modulePathIgnorePatterns|"
                           r"testPathPattern|testNamePattern)\b")
JS_SELECT_KEY_RE = re.compile(r"\b(?:include|exclude|spec|ignore|grep|grepInvert|testIgnore|testDir|testMatch|roots|files|"
                              r"projects)\s*[:=]")
SELECT_FLAG_RE = re.compile(r"(?<![\w-])(?:-k|-m|-t|-g|--ignore|--ignore-glob|--deselect|--grep|--grep-invert|--invert|"
                            r"--testNamePattern|--testPathPattern|--testPathPatterns|--testPathIgnorePatterns|--exclude|"
                            r"--project|-run|-skip|--skip|--spec)(?=[\s=\"',\]]|$)")
RUNNER_WORD_RE = re.compile(r"\b(?:pytest|py\.test|addopts|jest|vitest|mocha|playwright|cypress|go\s+test|cargo\s+test|"
                            r"nox|tox)\b")
_PY_MODULE_RE = re.compile(r"\bpython(?:3(?:\.\d+)?)?\s+-m\s+\S+")


def count_test_cases(text: str) -> int:
    return sum(len(TEST_CASE_RE.findall(line)) for line in code_lines(text))


# 有名字的测试用例：Python def test*、Go func Test* / Benchmark* / Fuzz* / Example*、JS it / test / specify('名字')
_TEST_NAME_RES = (
    (re.compile(r"^\s*(?:async\s+)?def\s+(test\w*)\s*\("), 1),
    (re.compile(r"^\s*func\s+(?:\(\s*\w+\s+\*?\w+\s*\)\s*)?((?:Test|Benchmark|Fuzz|Example)\w*)\s*\("), 1),
    (re.compile(r"(?<![\w.$])(?:it|test|specify)\s*\(\s*(['\"\x60])(.*?)\1"), 2),
)


def test_names(text: str) -> collections.Counter:
    names: collections.Counter = collections.Counter()
    for line in code_lines(text):
        for rx, group in _TEST_NAME_RES:
            for m in rx.finditer(line):
                names[m.group(group)] += 1
    return names


def pyproject_runner_part(text: str) -> str | None:
    """pyproject.toml 里 tool.* 下以 pytest / coverage / tox 开头的键（含 tool.pytest_env 这类）的值；解析不了返回 None（当作改了）。"""
    try:
        data = tomllib.loads(text) if text.strip() else {}
    except (tomllib.TOMLDecodeError, ValueError):
        return None
    tool = data.get("tool") if isinstance(data.get("tool"), dict) else {}
    part = {k: v for k, v in tool.items() if re.match(r"(?:pytest|coverage|tox)", str(k), re.IGNORECASE)}
    return json.dumps(part, sort_keys=True, default=str, ensure_ascii=False)


def runner_sections(text: str) -> str:
    out, on = [], False
    for line in text.splitlines():
        if re.match(r"^\s*\[", line):
            on = bool(_RUNNER_SECTION_RE.match(line))
        if on:
            out.append(line.rstrip())
    return "\n".join(out)


def package_runner_part(text: str) -> str | None:
    """package.json 里测试相关的部分；解析不了返回 None（当作改了）。"""
    try:
        data = json.loads(text) if text.strip() else {}
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    scripts = data.get("scripts") if isinstance(data.get("scripts"), dict) else {}
    part = {k: data[k] for k in PACKAGE_RUNNER_KEYS if k in data}
    part["scripts"] = {k: v for k, v in scripts.items() if re.search(r"test|spec|e2e", str(k), re.IGNORECASE)}
    return json.dumps(part, sort_keys=True, ensure_ascii=False)


def runner_config_changed(old: str | None, new: str | None, old_text: str | None, new_text: str | None) -> bool:
    paths = [p for p in (old, new) if p]
    if any(matches_any(p, RUNNER_CONFIG_GLOBS) for p in paths):
        return old != new or (old_text or "") != (new_text or "")
    if any(matches_any(p, VITE_CONFIG_GLOBS) for p in paths):
        changed = old != new or (old_text or "") != (new_text or "")
        return changed and bool(_VITE_TEST_RE.search(old_text or "") or _VITE_TEST_RE.search(new_text or ""))
    if any(_basename(p) == "pyproject.toml" for p in paths):
        # 两种比法取「或」：测试相关节的原文有变动，或 tomllib 解析出的值有变动（解析不了也算）
        if runner_sections(old_text or "") != runner_sections(new_text or ""):
            return True
        a, b = pyproject_runner_part(old_text or ""), pyproject_runner_part(new_text or "")
        return a is None or b is None or a != b
    if any(matches_any(p, SECTIONED_CONFIG_GLOBS) for p in paths):
        return runner_sections(old_text or "") != runner_sections(new_text or "")
    if any(_basename(p) == "package.json" for p in paths):
        a, b = package_runner_part(old_text or ""), package_runner_part(new_text or "")
        return a is None or b is None or a != b
    return False


def selection_lines(path: str, text: str) -> list[str]:
    """测试配置里决定收集 / 选择哪些测试的行（去掉首尾空白）。专用运行器配置和测试相关的节里每行都看选择参数，
    其余文件（Makefile、CI 工作流、package.json…）只看提到测试运行器的行；python -m 模块名先去掉，免得 -m 误判。"""
    dedicated = matches_any(path, RUNNER_CONFIG_GLOBS)
    js_cfg = matches_any(path, JS_RUNNER_CONFIG_GLOBS)
    body = runner_sections(text) if matches_any(path, SECTIONED_CONFIG_GLOBS) else text
    whole = dedicated or matches_any(path, SECTIONED_CONFIG_GLOBS)
    out = []
    for line in code_lines(body if whole else text):
        s = line.strip()
        if not s:
            continue
        flag_src = _PY_MODULE_RE.sub("", s)
        if (SELECT_KEY_RE.search(s) or (js_cfg and JS_SELECT_KEY_RE.search(s))
                or ((whole or RUNNER_WORD_RE.search(s)) and SELECT_FLAG_RE.search(flag_src))):
            out.append(s)
    return out


def selection_changes(old: str | None, old_text: str, new: str, new_text: str) -> list[str]:
    """新版里新增或改动过的收集 / 选择行（按行比，旧版没有一模一样的行就算）。"""
    before = collections.Counter(selection_lines(old or new, old_text))
    after = collections.Counter(selection_lines(new, new_text))
    return list((after - before).elements())


def code_lines(text: str):
    """去掉整行注释（#、//、/*、*、<!--）后的行；#[ignore] 这类 Rust 属性不算注释。注释掉的断言、跳过不算数。"""
    for line in text.splitlines():
        s = line.lstrip()
        if s.startswith("#") and not s.startswith("#["):
            continue
        if s.startswith(("//", "/*", "*", "<!--")):
            continue
        yield line


def count_assertions(text: str) -> int:
    return sum(len(ASSERT_RE.findall(line)) for line in code_lines(text))


def count_skips(text: str) -> int:
    return sum(len(SKIP_RE.findall(line)) for line in code_lines(text))


def _num(num: str, unit: str | None) -> float:
    v = float(num)
    return v / 1000 if unit == "ms" else v * 60 if unit == "m" else v


def thresholds(text: str, *, per_metric: bool) -> dict[str, list[float]]:
    """文件里的阈值：{键: [数值…]}。键统一小写、- 换成 _、只取点号后最后一段。"""
    found: dict[str, list[float]] = {}
    for line in code_lines(text):
        for rx in (FLAG_NUM_RE, KV_NUM_RE):
            for m in rx.finditer(line):
                key = m.group("key").lower().replace("-", "_").split(".")[-1]
                if COVERAGE_KEY_RE.match(key) or (per_metric and key in PER_METRIC_KEYS):
                    found.setdefault(key, []).append(_num(m.group("num"), m.group("unit")))
    return found


def lowered_thresholds(old: str, new: str, *, per_metric: bool) -> list[str]:
    """「下限」类阈值（覆盖率、threshold）数字变小（取各键最小值比），整个删掉也算。
    超时不在其中：调小更严、调大是放宽上限，都不算削弱。"""
    before, after = thresholds(old, per_metric=per_metric), thresholds(new, per_metric=per_metric)
    out = []
    for key, vals in sorted(before.items()):
        if key not in after:
            out.append(f"{key}：{_fmt(min(vals))} → 删除")
            continue
        if min(after[key]) < min(vals):
            out.append(f"{key}：{_fmt(min(vals))} → {_fmt(min(after[key]))}")
    return out


def _fmt(v: float) -> str:
    return str(int(v)) if v == int(v) else str(v)


# ---------------------------------------------------------------- 路径匹配

_GLOB_CACHE: dict[str, re.Pattern] = {}


def _glob_re(glob: str) -> re.Pattern:
    rx = _GLOB_CACHE.get(glob)
    if rx is not None:
        return rx
    g = glob.strip().lstrip("/")
    out, i = [], 0
    while i < len(g):
        if g.startswith("**/", i):
            out.append("(?:[^/]*/)*")
            i += 3
        elif g.startswith("/**", i) and i + 3 == len(g):
            out.append("(?:/.*)?")
            i += 3
        elif g.startswith("**", i):
            out.append(".*")
            i += 2
        elif g[i] == "*":
            out.append("[^/]*")
            i += 1
        elif g[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(g[i]))
            i += 1
    rx = _GLOB_CACHE[glob] = re.compile("".join(out) + r"\Z", re.IGNORECASE | re.DOTALL)
    return rx


def glob_match(path: str, glob: str) -> bool:
    """不带 / 的式子匹配路径里任一段（目录名或文件名）；带 / 的从仓根匹配整条路径（** 跨层，* ? 不跨 /）。不分大小写。"""
    rx = _glob_re(glob)
    if "/" not in glob.strip().lstrip("/"):
        return any(rx.match(seg) for seg in path.split("/"))
    return bool(rx.match(path))


def matches_any(path: str | None, globs) -> bool:
    return bool(path) and any(glob_match(path, g) for g in globs)


# ---------------------------------------------------------------- 策略文件（YAML 的一个小子集，不依赖 PyYAML）

class PolicyError(Exception):
    pass


def _scalar(raw: str, lineno: int) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        return s[1:-1]
    if not s or s[0] in "\"'[]{}&*!|>%@" or s.startswith("- "):
        raise PolicyError(f"第 {lineno} 行：认不出的值 {raw.strip()!r}（只支持字符串、true / false、[a, b] 和 - 列表；以 * 开头的要加引号）")
    return s


def _strip_comment(line: str) -> str:
    quote = None
    for i, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
            return line[:i].rstrip()
    return line.rstrip()


def parse_policy(text: str) -> dict:
    """解析 deploy-policy.yml：顶层只认 DEFAULT_POLICY 里的键；写了的键整个替换默认值，没写的用默认值。
    支持「键: true/false」「键: [a, "b"]」「键:」下接「  - 值」。认不出的写法、未知的键都报 PolicyError。"""
    policy = {k: (list(v) if isinstance(v, list) else v) for k, v in DEFAULT_POLICY.items()}
    seen: set[str] = set()
    current: str | None = None
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = _strip_comment(raw)
        if not line.strip():
            continue
        if line.strip() == "---" and not seen:
            continue
        if line[0] in " \t-":
            item = line.strip()
            if current is None or not item.startswith("-"):
                raise PolicyError(f"第 {lineno} 行：缩进的内容只能是上一个列表键下的「- 值」")
            policy[current].append(_scalar(item[1:], lineno))
            continue
        m = re.fullmatch(r"([A-Za-z_][\w-]*)\s*:\s*(.*)", line)
        if not m:
            raise PolicyError(f"第 {lineno} 行：认不出的写法 {line.strip()!r}")
        key, val = m.group(1), m.group(2).strip()
        if key not in DEFAULT_POLICY:
            raise PolicyError(f"第 {lineno} 行：不认识的键 {key!r}（只认 {', '.join(DEFAULT_POLICY)}）")
        if key in seen:
            raise PolicyError(f"第 {lineno} 行：键 {key!r} 写了两次")
        seen.add(key)
        current = None
        if key in BOOL_KEYS:
            if val.lower() not in ("true", "false"):
                raise PolicyError(f"第 {lineno} 行：{key} 只能是 true 或 false")
            policy[key] = val.lower() == "true"
        elif val == "":
            policy[key] = []
            current = key
        elif val.startswith("[") and val.endswith("]"):
            inner = val[1:-1].strip()
            policy[key] = [_scalar(x, lineno) for x in inner.split(",")] if inner else []
        else:
            raise PolicyError(f"第 {lineno} 行：{key} 要写成列表（「[a, b]」或下一行起「  - 值」）")
    return policy


# ---------------------------------------------------------------- git

class AdmissionError(Exception):
    pass


def git(*args, cwd=None) -> bytes:
    p = subprocess.run(["git", *args], capture_output=True, cwd=cwd)
    if p.returncode != 0:
        err = " | ".join(p.stderr.decode("utf-8", "replace").strip().splitlines()[-3:])
        raise AdmissionError(f"git {' '.join(args)} 失败（退出码 {p.returncode}）：{err}")
    return p.stdout


def _shallow_hint(cwd=None) -> str:
    p = subprocess.run(["git", "rev-parse", "--is-shallow-repository"], capture_output=True, text=True, cwd=cwd)
    return "（本地是浅克隆，检出时要 fetch-depth: 0）" if p.stdout.strip() == "true" else ""


def resolve_commit(rev: str, what: str, cwd=None) -> str:
    if not rev or not re.fullmatch(r"[0-9A-Za-z_./-]+", rev) or rev.startswith("-"):
        raise AdmissionError(f"{what} 不是合法的提交（{rev!r}）")
    p = subprocess.run(["git", "rev-parse", "--verify", "-q", f"{rev}^{{commit}}"], capture_output=True, cwd=cwd)
    if p.returncode != 0:
        raise AdmissionError(f"{what} {rev} 在本地取不到{_shallow_hint(cwd)}")
    return p.stdout.decode().strip()


def merge_base(base: str, head: str, cwd=None) -> str:
    p = subprocess.run(["git", "merge-base", base, head], capture_output=True, cwd=cwd)
    if p.returncode != 0:
        raise AdmissionError(f"找不到 base {base} 和 head {head} 的共同祖先{_shallow_hint(cwd)}")
    return p.stdout.decode().strip()


def read_file(rev: str, path: str, cwd=None) -> str | None:
    """rev 里 path 的内容；树里没有这个路径返回 None，二进制、子模块当空文本。
    树里有、内容却读不到（partial clone 取不到、对象库坏了）抛 AdmissionError，不能当「文件不存在」。"""
    # --full-tree：path 是相对仓根的路径，不在仓根（--repo-dir 指到子目录）跑也一样
    out = git("--literal-pathspecs", "ls-tree", "--full-tree", "-z", rev, "--", path, cwd=cwd)
    entry = next((e for e in out.split(b"\0") if e.partition(b"\t")[2].decode("utf-8", "surrogateescape") == path), None)
    if entry is None:
        return None
    meta = entry.partition(b"\t")[0].split()
    if len(meta) != 3:
        raise AdmissionError(f"git ls-tree 的输出认不出（{rev}:{path}）")
    kind, sha = meta[1].decode(), meta[2].decode()
    if kind == "tree":
        return None  # 是目录，不是文件
    if kind != "blob":
        return ""  # 子模块
    data = git("cat-file", "blob", sha, cwd=cwd)
    if b"\0" in data:
        return ""
    return data.decode("utf-8", "replace")


def name_status(base: str, head: str, cwd=None) -> list[tuple[str, str | None, str | None]]:
    """[(状态字母, 旧路径, 新路径)]，开改名检测。新增的旧路径是 None，删除的新路径是 None。"""
    raw = git("diff", "--name-status", "-z", "-M", "--no-ext-diff", base, head, cwd=cwd).decode("utf-8", "surrogateescape")
    parts = raw.split("\0")
    if parts and parts[-1] == "":
        parts.pop()
    out, i = [], 0
    while i < len(parts):
        status = parts[i]
        letter = status[:1]
        if letter in ("R", "C"):
            if i + 2 >= len(parts):
                raise AdmissionError(f"git diff --name-status 的输出不完整（{status}）")
            old, new = parts[i + 1], parts[i + 2]
            out.append((letter, old if letter == "R" else None, new))
            i += 3
            continue
        if i + 1 >= len(parts):
            raise AdmissionError(f"git diff --name-status 的输出不完整（{status}）")
        path = parts[i + 1]
        if letter == "A":
            out.append(("A", None, path))
        elif letter == "D":
            out.append(("D", path, None))
        elif letter in ("M", "T"):
            out.append(("M", path, path))
        else:
            raise AdmissionError(f"认不出的改动状态 {status!r}（{path}）")
        i += 2
    return out


# ---------------------------------------------------------------- PR 描述里的三项声明

_COMMENT_RE = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
_DECL_RE = re.compile(
    r"^\s*(?:[-*+]\s+|\d+[.)]\s+|#{1,6}\s+|\|\s*)?(?:\*\*|__)?\s*(?P<item>" + "|".join(DECLARATION_ITEMS) + r")"
    r"\s*(?:\*\*|__)?\s*(?:(?:[:：|])\s*(?P<val>.*))?$"
)
_VALUE_CUT_RE = re.compile(r"[（(，,;；。.、\s]")


def _decl_value(raw: str) -> str:
    s = raw.strip().strip("|").strip()
    s = re.sub(r"[*_\x60~]", "", s).strip()
    return _VALUE_CUT_RE.split(s, 1)[0] if s else ""


def check_declarations(body: str | None) -> list[str]:
    """PR 描述里「风险档 / 迁移 / 新环境变量」三项：找不到、风险档为高或认不出、迁移 / 新环境变量不是「无」的，返回对应的原因
    （空列表=都放行）。
    认「风险档：无」「- **迁移**: 无」「| 新环境变量 | 无 |」「## 迁移」下一行写「无」等写法；HTML 注释里的不算。"""
    if body is None:
        return ["没有提供 PR 描述，三项声明（风险档 / 迁移 / 新环境变量）当未声明"]
    lines = _COMMENT_RE.sub("", body.replace("\r\n", "\n")).split("\n")
    values: dict[str, list[str]] = {k: [] for k in DECLARATION_ITEMS}
    for i, line in enumerate(lines):
        m = _DECL_RE.match(line)
        if not m:
            continue
        val = m.group("val")
        if val is None or not _decl_value(val):
            # 标题或单独一行的写法：值在下一个非空行
            nxt = next((ln for ln in lines[i + 1:] if ln.strip()), "")
            if _DECL_RE.match(nxt) or nxt.lstrip().startswith("#"):
                nxt = ""
            val = re.sub(r"^\s*(?:[-*+]\s+)?", "", nxt)
        values[m.group("item")].append(_decl_value(val))
    reasons = []
    for item in DECLARATION_ITEMS:
        vals = values[item]
        if not vals:
            reasons.append(f"PR 描述里没找到「{item}」，当未声明")
        elif item == "风险档":
            high = [v for v in vals if v in RISK_TIER_HIGH]
            odd = [v or "（空）" for v in vals if v not in RISK_TIER_HIGH and v not in RISK_TIER_PASS]
            if high:
                reasons.append("PR 描述里「风险档」为高（第三档）")
            if odd:
                reasons.append(f"PR 描述里「风险档」认不出（写的是：{'、'.join(odd)}；只认 无 / 低 / 中 / 高 / 文档类）")
        elif any(v != "无" for v in vals):
            shown = "、".join(v or "（空）" for v in vals if v != "无")
            reasons.append(f"PR 描述里「{item}」不是「无」（写的是：{shown}）")
    return reasons


# ---------------------------------------------------------------- 判定

def _weak(file: str, kind: str, detail: str) -> dict:
    return {"file": file, "kind": kind, "detail": detail}


def find_weakening(changes, policy: dict, mb: str, head: str, cwd=None) -> tuple[list[dict], list[str]]:
    """返回 (削弱列表, 只判 manual 的理由)。"""
    tests, migrations = policy["test_globs"], policy["migration_globs"]
    # 文件名规则（不带 / 且带 . 的 test_globs，如 test_*.py）：改名后不再匹配，运行器就不收集了
    name_globs = [g for g in tests if "/" not in g and "." in g]
    out: list[dict] = []
    moved: list[str] = []
    runner_cfg: list[str] = []
    renamed: list[str] = []
    for status, old, new in changes:
        # 已上线的迁移（base 里已有）被改、删、挪走
        if old and matches_any(old, migrations) and status in ("M", "D", "R"):
            what = {"M": "被改动", "D": "被删除", "R": f"被挪到 {new}"}[status]
            out.append(_weak(old, "migration_modified", f"base 里已有的迁移文件{what}"))

        old_is_test = matches_any(old, tests)
        new_is_test = matches_any(new, tests)
        if old_is_test and status == "D":
            out.append(_weak(old, "test_deleted", "已有测试文件被删除"))
            continue
        if old_is_test and status == "R":
            gone = None
            if not new_is_test:
                gone = f"已有测试文件被挪出测试路径（到 {new}）"
            elif os.path.splitext(old)[1].lower() != os.path.splitext(new)[1].lower():
                gone = f"已有测试文件改了扩展名（到 {new}），运行器可能不再收集"
            elif matches_any(_basename(old), name_globs) and not matches_any(_basename(new), name_globs):
                gone = f"已有测试文件改名（到 {new}）后不再匹配测试文件名规则，运行器不再收集"
            if gone:
                out.append(_weak(old, "test_deleted", gone))
                continue
            if os.path.dirname(old) != os.path.dirname(new):
                moved.append(f"{old} → {new}")

        old_text = read_file(mb, old, cwd) if old else None
        new_text = read_file(head, new, cwd) if new else None

        if old_is_test and new_is_test and old_text is not None and new_text is not None:
            a, b = count_assertions(old_text), count_assertions(new_text)
            if b < a:
                out.append(_weak(new, "test_modified_assertion_removed", f"断言 {a} → {b}"))
            a, b = count_test_cases(old_text), count_test_cases(new_text)
            if b < a:
                out.append(_weak(new, "test_case_removed", f"测试函数 / 用例 {a} → {b}"))
            else:
                # 数没少、但有名字消失：多半是改名，不算削弱，判 manual 让人看一眼
                gone = sorted((test_names(old_text) - test_names(new_text)).elements())
                if gone:
                    renamed.append(f"{new}（{_clip('、'.join(gone), 60)}）")

        # 测试运行器配置：新增、改动、删除一律判 manual（pyproject / setup.cfg / tox.ini 只看测试相关的节，package.json 只看测试相关的键）
        cfg_path = new or old
        if runner_config_changed(old, new, old_text, new_text):
            runner_cfg.append(cfg_path)

        # 跳过：已有测试文件里跳过标记变多；测试配置（含新增的）里跳过标记变多、或收集 / 选择范围的行有新增或改动
        is_config = matches_any(new, TEST_CONFIG_GLOBS) or matches_any(new, RUNNER_CONFIG_GLOBS)
        skip_target = (old_is_test and new_is_test) or is_config
        if skip_target and new_text is not None:
            notes = []
            a, b = count_skips(old_text or ""), count_skips(new_text)
            if b > a:
                notes.append(f"跳过标记 {a} → {b}")
            if is_config:
                added = selection_changes(old, old_text or "", new, new_text)
                if added:
                    notes.append(f"收集 / 选择范围的设置新增或改动：{_clip(added[0])}"
                                 + (f" 等 {len(added)} 行" if len(added) > 1 else ""))
            if notes:
                out.append(_weak(new, "skip_added", "；".join(notes)))
        # 阈值：已有的测试文件和测试配置文件（被删的配置文件也算）
        cfg_old = matches_any(old, TEST_CONFIG_GLOBS)
        if old_text is not None and ((old_is_test and new_is_test) or cfg_old):
            per_metric = matches_any(old, COVERAGE_CONFIG_GLOBS)
            for d in lowered_thresholds(old_text, new_text or "", per_metric=per_metric):
                out.append(_weak(new or old, "threshold_lowered", d))
    reasons = []
    if moved:
        reasons.append(f"已有测试文件挪了目录：{_shorten(moved)}")
    if renamed:
        reasons.append(f"已有测试用例改名或消失：{_shorten(renamed)}")
    if runner_cfg:
        reasons.append(f"改了测试运行器配置：{_shorten(runner_cfg)}")
    return out, reasons


def _basename(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def _clip(s: str, n: int = 80) -> str:
    return s if len(s) <= n else s[:n] + "…"


def analyze(base: str, head: str, pr_body: str | None, cwd=None, *, base_ref: str | None = None,
            default_branch: str | None = None) -> tuple[dict, int]:
    """base_ref / default_branch：PR 的目标分支名和仓的默认分支名。default_branch 必须给（不给算没判完）；
    base_ref 不等于它判 manual（PR 先合进别的分支、再由那个分支合进主干时，这里看到的净改动不是最终进主干的改动）。"""
    result: dict = {"tier": "manual", "reasons": [], "weakens_tests": False, "weakening": [], "complete": False,
                    "base": base, "head": head, "base_ref": base_ref, "default_branch": default_branch,
                    "merge_base": None, "changed_files": 0}
    reasons: list[str] = result["reasons"]
    try:
        if not default_branch:
            raise AdmissionError("没给默认分支名（--default-branch 或环境变量 DEFAULT_BRANCH），核不了 PR 的目标分支")
        if base_ref != default_branch:
            reasons.append(f"PR 的目标分支（{base_ref or '没给'}）不是默认分支（{default_branch}），按人工部署")
        base_c = resolve_commit(base, "base", cwd)
        head_c = resolve_commit(head, "head", cwd)
        mb = merge_base(base_c, head_c, cwd)
        result["merge_base"] = mb

        policy_text = read_file(base_c, POLICY_PATH, cwd)
        try:
            policy = parse_policy(policy_text) if policy_text is not None else DEFAULT_POLICY
        except PolicyError as e:
            raise AdmissionError(f"base 里的 {POLICY_PATH} 写错了：{e}") from e

        changes = name_status(mb, head_c, cwd)
        result["changed_files"] = len(changes)
        paths = sorted({p for _, old, new in changes for p in (old, new) if p})

        if policy["manual_only"]:
            reasons.append(f"本仓 {POLICY_PATH} 设了 manual_only: true，永不自动部署")
        if POLICY_PATH in paths:
            reasons.append(f"改了准入策略 {POLICY_PATH} 本身")
        for label, key in (("高风险路径", "high_risk_globs"), ("部署相关文件", "deploy_globs")):
            hit = [p for p in paths if matches_any(p, policy[key])]
            if hit:
                reasons.append(f"改了{label}：{_shorten(hit)}")
        new_mig = [new for st, _, new in changes if st in ("A", "C") and matches_any(new, policy["migration_globs"])]
        if new_mig:
            reasons.append(f"新增迁移：{_shorten(new_mig)}")

        weakening, notes = find_weakening(changes, policy, mb, head_c, cwd)
        reasons.extend(notes)
        result["weakening"] = weakening
        result["weakens_tests"] = bool(weakening)
        if weakening:
            kinds = sorted({w["kind"] for w in weakening})
            reasons.append(f"削弱测试（{', '.join(kinds)}），共 {len(weakening)} 处")

        reasons.extend(check_declarations(pr_body))
        result["complete"] = True
    except AdmissionError as e:
        reasons.append(f"判定没做完，按人工部署：{e}")
    except Exception as e:  # 任何意外都不能报绿
        reasons.append(f"判定脚本出错，按人工部署：{type(e).__name__}: {e}")

    result["tier"] = "auto" if result["complete"] and not reasons else "manual"
    rc = 2 if not result["complete"] else 1 if result["weakens_tests"] else 0
    return result, rc


def _shorten(paths: list[str], n: int = 5) -> str:
    shown = "、".join(paths[:n])
    return shown + (f" 等 {len(paths)} 个" if len(paths) > n else "")


# ---------------------------------------------------------------- 输出：summary、annotation

def esc_data(s) -> str:
    """workflow command 的消息部分：% \r \n 要转义，不然文件名里的换行能另起一条伪造的命令。"""
    return str(s).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def esc_prop(s) -> str:
    return esc_data(s).replace(":", "%3A").replace(",", "%2C")


def md_code(s) -> str:
    s = str(s).replace("\\", "\\\\").replace("\r", "\\r").replace("\n", "\\n").replace("|", "\\|").replace("\x60", "'")
    return f"\x60{s}\x60"


def md_text(s) -> str:
    return str(s).replace("\r", " ").replace("\n", " ").replace("|", "\\|")


def summary_lines(result: dict) -> list[str]:
    tier = result.get("tier", "manual")
    lines = [f"## 部署准入：{'可自动部署（deploy:auto）' if tier == 'auto' else '人工部署（deploy:manual）'}", ""]
    if not result.get("complete"):
        lines += ["**判定没做完，按人工部署处理，本检查判红。**", ""]
    if result.get("weakens_tests"):
        lines += ["**削弱测试（weakens-tests）：不准自动合并，也不准自动部署。**", ""]
    reasons = result.get("reasons") or []
    if reasons:
        lines += ["理由：", ""] + [f"- {md_text(r)}" for r in reasons] + [""]
    else:
        lines += ["没有要人工部署的理由。", ""]
    weakening = result.get("weakening") or []
    if weakening:
        lines += ["| 文件 | 类型 | 说明 |", "|---|---|---|"]
        lines += [f"| {md_code(w['file'])} | {w['kind']} | {md_text(w['detail'])} |" for w in weakening]
        lines.append("")
    lines.append(f"比较范围：merge-base {result.get('merge_base') or '（没算出来）'} .. head {result.get('head')}，"
                 f"改动文件 {result.get('changed_files', 0)} 个。")
    return lines


def write_summary(lines) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")


def print_annotations(result: dict) -> None:
    for w in result.get("weakening") or []:
        print(f"::error file={esc_prop(w['file'])},title={esc_prop('削弱测试 ' + w['kind'])}::{esc_data(w['detail'])}",
              flush=True)
    if not result.get("complete"):
        for r in result.get("reasons") or []:
            print(f"::error title=admission::{esc_data(r)}", flush=True)


# ---------------------------------------------------------------- PR 标签

MANAGED_LABELS = (LABEL_AUTO, LABEL_MANUAL, LABEL_WEAKENS)


def labels_for(result: dict | None) -> list[str]:
    if not result or result.get("tier") != "auto" or not result.get("complete"):
        want = [LABEL_MANUAL]
    else:
        want = [LABEL_AUTO]
    if result and result.get("weakens_tests"):
        want.append(LABEL_WEAKENS)
    return want


def github_api(method: str, url: str, token: str, data=None, *, opener=urllib.request.urlopen, attempts: int = 3):
    """返回 (状态码, JSON 或 None)。网络错误和 5xx 重试，4xx 原样返回给调用方判断。"""
    body = json.dumps(data).encode() if data is not None else None
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "md5labs-admission"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    last = None
    for i in range(attempts):
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with opener(req, timeout=30) as resp:
                raw = resp.read()
                return resp.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            raw = e.read() if e.fp is not None else b""
            if e.code < 500:
                try:
                    return e.code, (json.loads(raw) if raw else None)
                except ValueError:
                    return e.code, None
            last = f"HTTP {e.code}"
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = str(e)
        if i + 1 < attempts:
            time.sleep(2 * (i + 1))
    raise AdmissionError(f"{method} {url} 失败（重试 {attempts} 次）：{last}")


def strip_auto(*, repo: str, pr: str, token: str, api_url: str, call=github_api) -> None:
    """摘掉 PR 上的 deploy:auto（本来就没有也算成功），摘不掉抛 AdmissionError。"""
    status, payload = call("DELETE", f"{api_url}/repos/{repo}/issues/{pr}/labels/{urllib.parse.quote(LABEL_AUTO, safe='')}", token)
    if status not in (200, 404):
        raise AdmissionError(f"摘 PR #{pr} 的 {LABEL_AUTO} 失败：HTTP {status} {payload}")


def sync_labels(want: list[str], *, repo: str, pr: str, token: str, api_url: str, call=github_api) -> list[str]:
    """标签不存在先建，加上 want，去掉不该有的受管标签。返回 PR 上现在的受管标签。"""
    def q(s: str) -> str:
        return urllib.parse.quote(s, safe="")

    # 先摘 deploy:auto：后面任何一步失败，PR 上都不会留着旧判定的 auto
    if LABEL_AUTO not in want:
        strip_auto(repo=repo, pr=pr, token=token, api_url=api_url, call=call)
    for name in want:
        status, _ = call("GET", f"{api_url}/repos/{repo}/labels/{q(name)}", token)
        if status == 404:
            color, desc = LABEL_SPECS[name]
            status, payload = call("POST", f"{api_url}/repos/{repo}/labels", token,
                                   {"name": name, "color": color, "description": desc})
            if status not in (201, 422):  # 422：并发的另一次运行刚建好
                raise AdmissionError(f"建标签 {name} 失败：HTTP {status} {payload}")
        elif status != 200:
            raise AdmissionError(f"查标签 {name} 失败：HTTP {status}")
    status, payload = call("POST", f"{api_url}/repos/{repo}/issues/{pr}/labels", token, {"labels": want})
    if status != 200 or not isinstance(payload, list):
        raise AdmissionError(f"给 PR #{pr} 加标签失败：HTTP {status} {payload}")
    current = {lb.get("name") for lb in payload if isinstance(lb, dict)}
    for name in MANAGED_LABELS:
        if name in current and name not in want:
            status, payload = call("DELETE", f"{api_url}/repos/{repo}/issues/{pr}/labels/{q(name)}", token)
            if status not in (200, 404):
                raise AdmissionError(f"去掉 PR #{pr} 的标签 {name} 失败：HTTP {status} {payload}")
            current.discard(name)
    return sorted(n for n in current if n in MANAGED_LABELS)


# ---------------------------------------------------------------- 命令行

def cmd_analyze(args) -> int:
    if args.pr_body_file:
        with open(args.pr_body_file, encoding="utf-8") as fh:
            body = fh.read()
    else:
        body = os.environ.get("PR_BODY")
    base_ref = args.base_ref if args.base_ref is not None else (os.environ.get("BASE_REF") or None)
    default_branch = args.default_branch if args.default_branch is not None else (os.environ.get("DEFAULT_BRANCH") or None)
    result, rc = analyze(args.base, args.head, body, cwd=args.repo_dir, base_ref=base_ref, default_branch=default_branch)
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    print(text)
    if args.summary:
        write_summary(summary_lines(result))
        print_annotations(result)
    return rc


STATUS_CONTEXT = "admission"


def status_for(result: dict | None) -> tuple[str, str]:
    """绑定 head 提交的 commit status：(state, description)。削弱测试或没判完是 failure，其余 success；
    description 开头是 auto / manual。只是 PR 上的提示：PR 自带的工作流能伪造同名 status，部署前的最终判定由推进器
    在可信环境里自己重跑 analyze（见 README「消费方」一节）。"""
    if not result:
        return "failure", "manual incomplete"
    tier = "auto" if result.get("tier") == "auto" and result.get("complete") else "manual"
    desc = tier + (" weakens-tests" if result.get("weakens_tests") else "") + ("" if result.get("complete") else " incomplete")
    bad = result.get("weakens_tests") or not result.get("complete")
    return ("failure" if bad else "success"), desc


def publish(result: dict | None, *, repo: str, pr: str, head_sha: str, token: str, api_url: str, target_url: str = "",
            call=github_api) -> list[str] | None:
    """判定不是 auto 就先摘 deploy:auto；再把判定写成 head_sha 上的 commit status（context admission），再维护 PR 标签。
    打标签前重新取 PR：head 已经不是这次判定的提交（判定期间又推了新提交）就不动标签，返回 None，留给新提交那次运行。"""
    # 这次判定不是 auto（含判定没做、结果读不到）就先摘 deploy:auto，再写 status：写 status 失败时也不会留着旧的 auto
    if LABEL_AUTO not in labels_for(result):
        strip_auto(repo=repo, pr=pr, token=token, api_url=api_url, call=call)
    state, desc = status_for(result)
    payload = {"state": state, "context": STATUS_CONTEXT, "description": desc[:140]}
    if target_url:
        payload["target_url"] = target_url
    status, body = call("POST", f"{api_url}/repos/{repo}/statuses/{head_sha}", token, payload)
    if status != 201:
        raise AdmissionError(f"写 commit status 失败：HTTP {status} {body}")
    status, body = call("GET", f"{api_url}/repos/{repo}/pulls/{pr}", token)
    if status != 200 or not isinstance(body, dict):
        raise AdmissionError(f"取 PR #{pr} 失败：HTTP {status}")
    current_head = (body.get("head") or {}).get("sha")
    if current_head != head_sha:
        return None
    return sync_labels(labels_for(result), repo=repo, pr=pr, token=token, api_url=api_url, call=call)


def cmd_publish(args) -> int:
    result = None
    try:
        with open(args.result, encoding="utf-8") as fh:
            result = json.load(fh)
    except (OSError, ValueError) as e:
        print(f"::error title=admission::读不到判定结果 {esc_data(args.result)}（{esc_data(e)}），按人工部署处理", flush=True)
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    repo, pr = os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("PR_NUMBER", "")
    head_sha = os.environ.get("HEAD_SHA", "")
    api_url = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    target_url = f"{server}/{repo}/actions/runs/{run_id}" if run_id else ""
    if not (token and repo and re.fullmatch(r"\d+", pr) and re.fullmatch(r"[0-9a-f]{40}", head_sha)):
        print("::error title=admission::缺 GITHUB_TOKEN / GITHUB_REPOSITORY / PR_NUMBER / HEAD_SHA，没法写状态和标签", flush=True)
        return 1
    try:
        now = publish(result, repo=repo, pr=pr, head_sha=head_sha, token=token, api_url=api_url, target_url=target_url)
    except AdmissionError as e:
        print(f"::error title=admission::{esc_data(e)}", flush=True)
        return 1
    if now is None:
        print(f"::notice title=admission::PR #{pr} 的 head 已不是 {head_sha}，只写了这个提交的 commit status，标签留给新提交那次运行")
    else:
        print(f"{head_sha} 的 commit status 已写；PR #{pr} 的准入标签：{', '.join(now)}")
    return 0 if result is not None else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="自动部署准入检查")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("analyze", help="比 base 和 head，输出准入判定 JSON")
    a.add_argument("--base", required=True, help="base 提交（PR 的目标分支提交）")
    a.add_argument("--head", required=True, help="head 提交")
    a.add_argument("--pr-body-file", help="PR 描述文本文件；不给就读环境变量 PR_BODY，都没有当未声明")
    a.add_argument("--base-ref", help="PR 的目标分支名（不给就读环境变量 BASE_REF）")
    a.add_argument("--default-branch", help="仓的默认分支名（不给就读环境变量 DEFAULT_BRANCH；都没有算没判完）；base-ref 要等于它")
    a.add_argument("--repo-dir", help="被检查仓的目录（完整克隆，不能是浅克隆或 blob:none）；不给就用当前目录")
    a.add_argument("--out", help="JSON 另写一份到这个文件")
    a.add_argument("--summary", action="store_true", help="写 job summary 和 annotation（在 Actions 里用）")
    a.set_defaults(func=cmd_analyze)
    lb = sub.add_parser("publish", help="按判定 JSON 写 head 提交的 commit status、维护 PR 标签"
                                        "（环境变量 GITHUB_TOKEN、GITHUB_REPOSITORY、PR_NUMBER、HEAD_SHA）")
    lb.add_argument("--result", required=True)
    lb.set_defaults(func=cmd_publish)
    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
