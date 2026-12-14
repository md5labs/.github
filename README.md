# md5labs/.github

md5labs 组织共用的 PR 模板、可复用工作流和它们的判断脚本。脚本只用 Python 标准库，测试在 `tests/`：

```sh
python3 -m unittest discover -s tests
```

| 工作流 | 做什么 | 判断逻辑 |
|---|---|---|
| `.github/workflows/pr-evidence.yml` | 核 PR 描述里的目标和验收清单，[spec] 条目单独真跑 | `.github/scripts/pr_evidence.py` |
| `.github/workflows/security.yml` | gitleaks / osv-scanner / zizmor / 新依赖闸 | `.github/scripts/security_checks.py` |
| `.github/workflows/admission.yml` | 自动部署准入 + 防改测试 | `.github/scripts/admission.py` |

每个工作流文件开头的注释写了完整规则；本仓自己的 PR 用 `.github/workflows/self-check.yml` 跑 admission 和 security。

## 自动部署准入（admission）

PR 合并后能不能自动部署，由机器从 diff 判定，不靠作者自报。另外「干活的不能改判它的东西」：PR 改动或删除已有测试、
跳过测试、降低阈值、改已上线的迁移的，判「削弱测试」，不准自动合并也不准自动部署。

### 判定

比 PR 的 base 和 head（按 merge-base 算净改动），出一份 JSON（job summary 里有同样内容，artifact 名 `admission`）：

```json
{
  "tier": "auto",
  "reasons": [],
  "weakens_tests": false,
  "weakening": [],
  "complete": true,
  "base": "<base sha>", "head": "<head sha>", "merge_base": "<sha>", "changed_files": 3
}
```

下面任一条成立就是 `manual`，`reasons` 里逐条写明：

- 碰了高风险路径（计费、支付、权限、删除等，`high_risk_globs`）或部署相关文件（部署脚本、容器和 k8s 清单、Caddy、`.env.example`、CI 配置等，`deploy_globs`）；
- 新增迁移（`migration_globs`）；
- 削弱测试（见下表）；
- 已有测试文件挪了目录（同目录改名、扩展名和文件名规则都没变的不算）；
- 已有测试文件里有测试用例的名字消失、但用例数没少（多半是改名：Python `def test_*`、Go `func Test*`、JS `it` / `test` / `specify('名字')`）；
- 测试运行器配置有新增、改动或删除：pytest.ini、.pytest.ini、pytest.toml、.pytest.toml、conftest.py、jest / vitest / playwright / mocha / karma 等的配置文件、.coveragerc 等整文件算；vite.config.* 新旧任一版有 `test:` 段就整文件算；pyproject.toml 既比 pytest、coverage、tox 相关节的原文，又用 tomllib 比 `tool.*` 下以 pytest / coverage / tox 开头的键（含 `tool.pytest_env` 这类）的值，任一有变就算（解析不了当改了），setup.cfg / tox.ini 只看 pytest、coverage、tox 的节，package.json 只看 jest / vitest / mocha 等键和名字带 test / spec / e2e 的 scripts；
- 改了准入策略 `.github/deploy-policy.yml` 本身，或该仓策略里 `manual_only: true`；
- PR 描述里「风险档 / 迁移 / 新环境变量」三项有一项找不到（当未声明）；风险档声明为「高」（第三档）或认不出（只认 无 / 低 / 中 / 高 / 文档类，低、中、文档类放行，真实风险仍以 diff 判定为准）；迁移、新环境变量不是「无」。认得 `风险档：无`、`- **迁移**: 无`、表格 `| 新环境变量 | 无 |`、标题下一行写「无」等写法，HTML 注释里的不算；
- 没判完：git 出错、base 在本地取不到（浅克隆）、策略文件写错。此时 job 红，不报绿。

削弱测试（`weakening` 每条 `{file, kind, detail}`）：

| kind | 什么时候算 |
|---|---|
| `test_deleted` | base 里已有的测试文件被删、被挪出测试路径、改了扩展名，或改名后不再匹配测试文件名规则（如 `test_*.py` 改成 `checks.py`） |
| `test_modified_assertion_removed` | 已有测试文件里断言总数变少（注释掉也算）；改测试名、挪位置、加测试不算 |
| `test_case_removed` | 已有测试文件里被收集的测试函数 / 用例变少（Python `def test*`、JS `it(` / `test(`、Go `func Test*`、Rust `#[test]`、`@Test` 等） |
| `skip_added` | 已有测试文件或测试配置里跳过标记变多：pytest 的 skip / skipif / xfail、unittest.skip、`it.skip`、`xit`、`.only`、Go 的 `t.Skip`、Rust 的 `#[ignore]`、`collect_ignore`、`--deselect` / `--ignore` 等；新增的 conftest.py 也查；测试配置（含新增的）里决定收集 / 选择范围的行（`testpaths`、`python_files`、pytest 的 `-k` / `-m`、`--ignore` / `--deselect`、jest 的 `testMatch` / `testPathIgnorePatterns`、vitest 等配置的 `include` / `exclude` 等）有新增或改动也算 |
| `threshold_lowered` | 测试文件和测试配置（pyproject、pytest.ini、package.json、jest / vitest 配置、Makefile、CI 工作流等）里覆盖率阈值（`fail_under`、`--cov-fail-under`、jest 的 lines / branches 等）、`threshold` 这类「下限」数字变小；覆盖率阈值整个删掉也算。超时不算（调小更严，调大是放宽上限） |
| `migration_modified` | base 里已有的迁移文件被改、被删、被挪走 |

新增测试文件、新增测试函数不算削弱。

### 标签和红绿

- commit status：判定写成 PR head 提交上的 status，context `admission`，description 开头是 `auto` 或 `manual`（削弱测试再加 `weakens-tests`，没判完加 `incomplete`，这两种 state 是 failure）。推进器按要部署的那个提交核对它，不只看标签。
- **消费方（推进器等）不能只看 context 和 description**：有 `statuses: write` 的任何人或工作流都能往同一个提交写一条同名 status。核对时至少要求 status 的 `creator.login` 是 `github-actions[bot]`、`target_url` 指向调用本工作流的那个仓的 Actions run（`https://github.com/<仓>/actions/runs/<run id>`），再用这个 run id 查到 run 确实是调用方的 admission 工作流、`head_sha` 就是要部署的提交；更稳的做法是下载该 run 的 artifact `admission`，核对 JSON 里的 `head` 等于要部署的提交、`tier` 是 `auto`、`complete` 为 true、`weakens_tests` 为 false。squash 合并会生成新提交，要先从合并提交找回 PR 和它最后的 head。
- PR 标签：`deploy:auto` 或 `deploy:manual`，削弱测试另加 `weakens-tests`；标签不存在时自动建，不该有的自动去掉。打标签前重新取 PR，head 已经不是这次判定的提交就不动标签；同一个 PR 的旧运行会被取消。
- 削弱测试、或没判完时 job 红；只是 `deploy:manual` 不红。这项检查要不要进各仓的 gate，由各仓自己定。
- 只用 `GITHUB_TOKEN`，权限 `contents: read` + `pull-requests: write`（标签）+ `statuses: write`（commit status）；脚本按本工作流自己的提交取，PR 改不了判它的脚本。

### 准入策略 `.github/deploy-policy.yml`（可选）

从 PR 的 base 提交里读，PR 改不了判它自己的规则；没有这个文件就全用默认值（见 `admission.py` 的 `DEFAULT_POLICY`）。
写了的键整个替换默认值，没写的用默认值：

```yaml
manual_only: false          # true：这个仓永不自动部署
high_risk_globs:            # 计费、支付、权限、删除等
  - "*billing*"
  - "src/auth/**"
migration_globs: [migrations, alembic]
deploy_globs: ["deploy*", k8s, "Caddyfile*", ".env*", ".github/workflows/**"]
test_globs: [tests, "test_*.py", "*.test.*"]
```

路径匹配：不带 `/` 的式子匹配路径里任一段（目录名或文件名），像 .gitignore；带 `/` 的从仓根匹配整条路径，
`*` 和 `?` 不跨 `/`，`**` 跨任意层。不分大小写。以 `*` 开头的值要加引号。只支持上面这几种 YAML 写法，写错了判定会红。

### 接入

在仓里加 `.github/workflows/admission.yml`（`<提交 SHA>` 换成 md5labs/.github 主干上的某个提交）：

```yaml
name: admission

on:
  pull_request:
    # 带 edited：三项声明在 PR 描述里，改描述要重跑
    types: [opened, edited, synchronize, reopened, ready_for_review]

permissions:
  contents: read

concurrency:
  group: admission-${{ github.event.pull_request.number }}
  cancel-in-progress: true

jobs:
  admission:
    permissions:
      contents: read
      pull-requests: write # 打准入标签
      statuses: write # 把判定写成 head 提交的 commit status
    uses: md5labs/.github/.github/workflows/admission.yml@<提交 SHA>
    with:
      runs-on: '"ubuntu-latest"' # 和本仓 CI 一样的 runner 标签（JSON 字符串）
```

检查名是「admission / admission」。PR 模板里加上三项（风险档写 无 / 低 / 中 / 高，迁移和新环境变量不是「无」就写清是什么）：

```markdown
风险档：无
迁移：无
新环境变量：无
```

本地也能跑（在被检查仓的根目录）：

```sh
python3 path/to/admission.py analyze --base origin/main --head HEAD --pr-body-file pr.md
```

退出码：0 判完、没有削弱；1 有削弱；2 没判完。
