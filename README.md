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
