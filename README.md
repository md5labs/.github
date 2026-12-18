# md5labs/.github

md5labs 组织共用的 PR 模板、可复用工作流和它们的判断脚本。脚本只用 Python 标准库，测试在 `tests/`：

```sh
python3 -m unittest discover -s tests
```

| 工作流 | 做什么 | 判断逻辑 |
|---|---|---|
| `.github/workflows/security.yml` | gitleaks / osv-scanner / zizmor / 新依赖闸 | `.github/scripts/security_checks.py` |
| `.github/workflows/deploy-contract.yml` | deploy/v1 部署契约测试（契约全文见 `docs/deploy-v1.md`） | `.github/scripts/deploy_contract.py` |

每个工作流文件开头的注释写了完整规则和调用写法。本仓自己的 PR 用 `.github/workflows/self-check.yml` 把上面每个工作流都调一遍，
`tests/test_self_check.py` 核这张表、self-check 和实际的工作流文件对得上。

## 速度指标

`scripts/speed_metrics.py` 算各 Captain 每日汇总开头的三个数（口径见组织规则「写代码与 CI」里的「速度」一条），
只读：gh 只发 GET，Capy API 只发 GET。在本仓仓根跑：

```sh
keybox run CAPY_API_KEY -- python3 scripts/speed_metrics.py --repo md5labs/<仓> --label <Capy 仓库标签>
# 近 7 天：ready→合并中位数 1.4h（n=12）· CI 推送→gate p50 22m / p90 48m（n=30）· 昨日开单 3 / 关单 5
```

| 参数 | 说明 |
|---|---|
| `--repo md5labs/<仓>` | 必填 |
| `--label <标签>` | Capy 仓库标签（lobstaff / soarank / hermes / geo / voice / infra）；不给就不算开单 / 关单 |
| `--days 7` | 窗口天数 |
| `--exclude-pr 12,34` | 要等用户的高风险 PR，不算进 ready→合并 |
| `--json` | 输出 JSON：每条样本、Dependabot / 上游同步各几条、每类被剔掉的 run、gh 调用次数 |
| `--now <ISO 时间>` | 固定当前时间，测试用 |

- ready→合并：窗口内合并进默认分支的 PR，起点是合并前最后一次转 ready（没有就用创建时间），终点合并时间，取中位数。
- CI 推送→gate：窗口内 PR 上带 `gate` job 的 run，起点 run 创建时间，终点第一次 `gate` 完成时间（含排队；重跑过的取第 1 次 attempt），
  p50 / p90 用最近秩法。只算跑完的 CI：第 1 次 attempt 在当前时间之前跑完且没被取消；剔掉 PR 当时是 draft 的、
  `gate` 被取消或没出结果的。
- 昨日开单 / 关单：北京时间前一天 00:00–24:00，带标签的 Capy issue 新建数，和那天从未关闭进入 Done / Canceled 的单数
  （按 issue 时间线算，之后又重开的照算）。没有 `CAPY_API_KEY` 时这一项是「不可用」，其余照常，退出码 0。
- gh 失败、分页读到上限还没完时退出码 1，不输出残缺的数。一个仓一次约 50–150 次 gh 调用、一两分钟（JSON 里的 `gh_calls`）。
