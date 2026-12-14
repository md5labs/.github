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
- 改了准入策略 `.github/deploy-policy.yml` 本身，或该仓策略里 `manual_only: true`；
- PR 描述里「风险档 / 迁移 / 新环境变量」三项有一项不是「无」，或找不到（当未声明）。认得 `风险档：无`、`- **迁移**: 无`、表格 `| 新环境变量 | 无 |`、标题下一行写「无」等写法，HTML 注释里的不算；
- 没判完：git 出错、base 在本地取不到（浅克隆）、策略文件写错。此时 job 红，不报绿。

削弱测试（`weakening` 每条 `{file, kind, detail}`）：

| kind | 什么时候算 |
|---|---|
| `test_deleted` | base 里已有的测试文件被删，或被挪出测试路径 |
| `test_modified_assertion_removed` | 已有测试文件里断言总数变少（注释掉也算）；改测试名、挪位置、加测试不算 |
| `skip_added` | 已有测试文件或测试配置里跳过标记变多：pytest 的 skip / skipif / xfail、unittest.skip、`it.skip`、`xit`、`.only`、Go 的 `t.Skip`、Rust 的 `#[ignore]`、`collect_ignore`、`--deselect` / `--ignore` 等；新增的 conftest.py 也查 |
| `threshold_lowered` | 测试文件和测试配置（pyproject、pytest.ini、package.json、jest / vitest 配置、Makefile、CI 工作流等）里覆盖率阈值（`fail_under`、`--cov-fail-under`、jest 的 lines / branches 等）、`threshold`、超时阈值的数字变小；覆盖率阈值整个删掉也算 |
| `migration_modified` | base 里已有的迁移文件被改、被删、被挪走 |

新增测试文件、新增测试函数不算削弱。

### 标签和红绿

- PR 标签：`deploy:auto` 或 `deploy:manual`，削弱测试另加 `weakens-tests`；标签不存在时自动建，不该有的自动去掉。
- 削弱测试、或没判完时 job 红；只是 `deploy:manual` 不红。这项检查要不要进各仓的 gate，由各仓自己定。
- 只用 `GITHUB_TOKEN`，权限 `contents: read` + `pull-requests: write`；脚本按本工作流自己的提交取，PR 改不了判它的脚本。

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
    uses: md5labs/.github/.github/workflows/admission.yml@<提交 SHA>
    with:
      runs-on: '"ubuntu-latest"' # 和本仓 CI 一样的 runner 标签（JSON 字符串）
```

检查名是「admission / admission」。PR 模板里加上三项（不是「无」就写清是什么）：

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
