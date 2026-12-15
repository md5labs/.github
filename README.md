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
- PR 的目标分支不是默认分支（工作流里自动传 `base.ref` 和仓的默认分支名）；
- 没判完：git 出错、base 在本地取不到（浅克隆）、树里有的文件内容读不到（`blob:none` 克隆取不到、对象库坏了）、策略文件写错。此时 job 红，不报绿。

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

- commit status：判定写成 PR head 提交上的 status，context `admission`，description 开头是 `auto` 或 `manual`（削弱测试再加 `weakens-tests`，没判完加 `incomplete`，这两种 state 是 failure）。
- PR 标签：`deploy:auto` 或 `deploy:manual`，削弱测试另加 `weakens-tests`；标签不存在时自动建，不该有的自动去掉。判定不是 auto 时（含判定没跑、结果读不到）先摘 `deploy:auto` 再写 status 和别的标签，摘不掉就判红；打标签前重新取 PR，head 已经不是这次判定的提交就不动标签。
- 削弱测试、或没判完时 job 红；只是 `deploy:manual` 不红。这项检查要不要进各仓的 gate，由各仓自己定。
- 只用 `GITHUB_TOKEN`，权限 `contents: read` + `pull-requests: write`（标签）+ `statuses: write`（commit status）；脚本按本工作流自己的提交取，PR 改不了判它的脚本。

### 消费方（推进器等）：PR 上的结果只是提示

PR 上的 status、标签、artifact **都不能当部署依据**：`pull_request` 事件跑的是 PR head 里的调用文件，PR 可以把它改成不调本工作流、自己用 `statuses: write` 写一条 `admission=success "auto"`，再传一份手写的 artifact，creator 照样是 `github-actions[bot]`。

部署前的最终判定，推进器必须在可信环境里自己做：

1. 用默认分支上的代码（或钉死的本仓提交）里的 `admission.py`，不跑 PR 里的任何工作流、脚本；
2. 被检查仓用完整克隆（不能是浅克隆或 `--filter=blob:none`），`--repo-dir` 指仓根或仓里任一子目录都行；
3. 对要部署的提交重跑 `analyze`：`--base` 是上次已部署的提交（推进器自己记录的生产版本；首次接入时用这次推送前的默认分支提交，即 push 事件的 `before`），`--head` 是要部署的默认分支提交，这样 squash、merge、rebase 三种合并方式都覆盖；先核 `git merge-base --is-ancestor <base> <head>`，不成立（历史被改写、生产上跑的是不在默认分支上的提交）一律人工部署；`--base-ref` / `--default-branch` 都写默认分支名（`--default-branch` 必须给，不给算没判完）；`--pr-body-file` 用这批 PR 合并时的描述，多个 PR 一起部署时每个描述各跑一遍，任一次不是 auto 就人工部署；
4. 只认 `tier == "auto"`、`complete == true`、`weakens_tests == false`、退出码 0；另外核 PR 的目标分支就是默认分支（JSON 里的 `base_ref` 等于 `default_branch`；目标分支不是默认分支的 PR 一律判 manual）。

```sh
git -C /path/to/repo fetch origin
python3 -I /path/to/trusted/admission.py analyze \
  --repo-dir /path/to/repo \
  --base <上次已部署的提交> --head <要部署的默认分支提交> \
  --base-ref main --default-branch main \
  --pr-body-file pr-body.md --out admission.json
```

`analyze` 只用标准库和本地 git，不需要 Actions 环境变量、令牌或网络。退出码：0 判完、没有削弱；1 有削弱；2 没判完（这时 JSON 里 `complete` 为 false，一律当 manual）。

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

本地或推进器怎么跑 `analyze` 见上面「消费方」一节。

## 安全检查（security）

规则全文在 `.github/workflows/security.yml` 开头的注释里。这里只写各仓要自己写的文件。

### zizmor 豁免 `.github/security-exemptions.toml`（可选）

zizmor 不认行内 `# zizmor: ignore`，也不认 `zizmor.yml` 里的 ignore 规则（这两样 PR 自己就能写）。确实要保留的写法
（比如 `workflow_run` / `issue_comment` 触发的工作流照标准安全写法写了、仍被 `dangerous-triggers` 报出来），写进仓里的
`.github/security-exemptions.toml`（只认这一个路径），每条写清理由：

```toml
[[zizmor]]
rule = "dangerous-triggers"            # zizmor 的规则名（报告里的 ident）
file = ".github/workflows/deploy.yml"  # 从仓根起的路径
reason = "只读上一个工作流的 artifact，不检出、不执行 PR 的代码；令牌只有 contents: read"
```

- 只放行列出的（规则, 文件）这一对：同一文件里别的规则、别的文件里的同一规则照常判。
- `rule`、`file`、`reason` 三项都必填、不能为空，不许有别的键；缺项、写错格式的条目不生效，而且这一条本身判红（error annotation 指向豁免文件）。
- 读哪一版：全量 / 定时读默认分支上的版本（手动在别的分支上跑也一样）；PR 和推送读 base 的版本，PR 自己加或改的豁免在这个 PR 上不算数，合进默认分支后才生效。
- 放行了几条、每条命中几处写在 summary 的 zizmor 一节里；命中 0 处的条目说明已经用不上，可以删掉。
- 判红的发现在私有仓上总是写 error annotation（文件:行、规则），不受 `summary-detail` 影响；可见性先看事件里的
  `repository.private`，定时事件没有就用 job 令牌查仓库 API。公开仓（含查不到可见性的）的 annotation 谁都看得到，
  位置等于告诉外人哪个工作流可被利用，仍按 `summary-detail`：false 时全量模式只在 summary 写规则和数量。
