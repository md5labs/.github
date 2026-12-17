# deploy/v1 部署契约

md5labs 各仓的生产部署脚本都对外给同一套子命令、同一种输出、同一套退出码。调用方（Captain、部署 workflow）只认这份契约，
不看各仓脚本的内部做法。契约由 `.github/workflows/deploy-contract.yml` 的契约测试守着，见文末。

四条原则：

- **只做前向部署**：没有 `rollback`。要回退就开 revert PR，当成一次普通部署。
- **认不出就是未知**：读生产失败、超时、读回来的内容认不出，一律报「未知」（退出 30），不能当成正常值往下走。
  这是 GEO 部署踩过的坑：读不到的值被当成了正常值。调用方同理，命令的输出认不出就按未知处理。
- **闸写在脚本里**：后代检查、有迁移就拒绝、部署锁，三条都由脚本自己执行，不能只写在技能文档里靠调用方自觉。
- **生产入口只从环境变量来**：主机和凭据不写死在脚本里，没给就拒绝运行。见下一节。

## 生产入口

脚本去哪台主机、用什么凭据，只从环境变量拿：

| 环境变量 | 内容 |
|---|---|
| `DEPLOY_TARGET` | 生产在哪：ssh 的 `user@host`、kube context 等，写法各仓自定 |
| `DEPLOY_CREDENTIALS` | 凭据文件的路径：ssh 私钥、kubeconfig 等 |

要连不止一处的，用同样前缀再加后缀（`DEPLOY_TARGET_ASSETS`、`DEPLOY_CREDENTIALS_ASSETS`）。脚本里不许有写死的主机名、用户名、
密钥路径，也不去读 `HOME` 下的默认位置（`~/.ssh/config`、ssh agent、默认 kubeconfig）。该有的入口没给，一律按用法错拒绝
（退出 2），不回落到任何默认值。这样在没给入口的环境里，脚本碰不到生产。

契约测试不给这两个变量，改用 `DEPLOY_CONTRACT_*` 把假生产交给被测命令（见文末）；两套都没给时，被测命令必须拒绝运行。

## 子命令

sha 参数一律是 40 位小写十六进制，分支名、标签、短 sha 都算用法错。

| 子命令 | 做什么 | 碰生产 |
|---|---|---|
| `status` | 读线上版本、部署锁、最近一条部署记录 | 只读 |
| `plan <sha>` | 预检：现在部署这个 sha 会不会被接受。跑和 `deploy` 开头一样的检查 | 只读 |
| `deploy <sha>` | 先跑 `plan` 的全部检查，过了再加锁、锁内重核、部署、写记录、放锁 | 写 |
| `verify <phase> <sha>` | 核线上是不是这个 sha、是不是好的。各仓至少支持 `immediate`，可以自己加阶段 | 只读 |
| `has_migrations <base> <head>` | 判 `base..head` 区间里有没有数据迁移。只看 git，不碰生产 | 不碰 |

别的子命令（包括 `rollback`）、参数个数不对、不认识的验证阶段、没给生产入口，都是用法错。

## 输出：最后一行 JSON

stdout 的最后一行（结尾的换行不算）是一个写在一行里的 JSON 对象，UTF-8，键不重复。之前的行和 stderr 给人看，随便写。
用法错时也要有这一行。下面这些字段每次都要全，**不许有别的字段**（多了就按认不出处理）；各仓特有的信息放进 `checks`：

| 字段 | 类型 | 说明，什么时候是 null |
|---|---|---|
| `contract` | 字符串 | 固定 `"deploy/v1"` |
| `repo` | 字符串 | `owner/name`，如 `md5labs/lobstaff-app` |
| `op` | 字符串或 null | 这次跑的子命令。只有用法错、认不出子命令时是 null |
| `ok` | true / false / null | true 成功（或检查全过）；false 明确的拒绝、不通过、失败；null 未知 |
| `live_sha` | sha 或 null | 这条命令读到的线上版本（`deploy` 是结束时的线上版本）。有结论（`ok` 不是 null）时必须有；`has_migrations` 不读生产，恒为 null；未知和用法错时是 null |
| `target_sha` | sha 或 null | 参数里的目标 sha（`has_migrations` 是 `head`）。`status` 和用法错时是 null |
| `touched` | true / false / null | 这条命令有没有动过生产。只读子命令恒为 false；null 只允许出现在 `deploy` 结果未知、说不清动没动的时候 |
| `phase` | 字符串或 null | `verify` 是参数里的阶段；`deploy` 是走到（或停在）哪一步，名字各仓自定；其余子命令和用法错时是 null |
| `checks` | 数组 | 这次判定用到的每一项检查，见下 |
| `lock` | 对象 | `{held, holder, since}`，见下 |
| `record` | 对象或 null | 部署记录 `{sha, result, at}`，见下 |
| `base_sha` | sha | 只有 `has_migrations` 有，而且必须有：参数里的 `base` |

**`checks[]` 的每一项**：`{"name": 名字, "ok": true / false / null, "detail": 字符串}`，只有这三个键。`name` 只用小写字母、
数字、下划线，一次输出里不重名；`ok` 为 null 表示这一项没判出来；`detail` 给人看，没话说写空串。约定的名字：

| 子命令 | 必须有的检查项 |
|---|---|
| `plan`、`deploy` | 有结论时：`descendant`、`default_branch`、`migrations`、`lock` |
| `verify` | 有结论时：`live_sha`（线上版本等于要核的 sha；它的值要和 `live_sha`、`target_sha` 两个字段对得上） |
| `has_migrations` | `migrations`（true = 区间里没有迁移） |
| 用法错 | `usage`（false） |

整体和各项的关系：`ok` 为 true 时每一项都是 true；任何一项是 null，整体就是未知；`ok` 为 false 时至少一项是 false、没有 null；
`ok` 为 null 时至少一项是 null。读生产失败这类原因也要写成一项（名字自定，如 `read_production`），调用方才知道卡在哪。

**`lock`**：`held` 是 true / false / null（没读或读不出）。`held` 为 true 时 `holder`（谁占着，非空字符串）和 `since`
（从何时起）必须有；否则两个都是 null。占着锁却读不出是谁、何时，算读不出（null）。`status`、`plan`、`deploy` 有结论时
`held` 不能是 null；`plan`、`deploy` 里它要和 `lock` 检查项对得上（占着 ⇔ 检查项为 false）。`deploy` 报的是结束时的锁。

**`record`**：`{"sha": 目标 sha, "result": "deployed" / "failed" / "unknown", "at": 时间}`，只有这三个键。

- `status`：生产上最近一条部署记录，没有就 null；最近一条认不出时整体是未知。
- `deploy`：这次写下的记录。没动生产（拒绝、还没动就未知）时是 null；成功是 `deployed`；动过生产后失败是 `failed`；
  动过生产后结果未知，能写就写一条 `unknown`，写不进去时是 null，并且 `checks` 里要有一项 `record` 为 null 说明记录没写成。
- 其余子命令：null。

时间一律 UTC：`YYYY-MM-DDTHH:MM:SSZ`。

```json
{"contract":"deploy/v1","repo":"md5labs/lobstaff-app","op":"deploy","ok":false,"live_sha":"3f1c…（40 位）","target_sha":"9ab2…（40 位）","touched":false,"phase":"precheck","checks":[{"name":"descendant","ok":true,"detail":""},{"name":"default_branch","ok":true,"detail":"origin/main"},{"name":"migrations","ok":false,"detail":"packages/db/prisma/migrations/20261217_x/migration.sql"},{"name":"lock","ok":true,"detail":""}],"lock":{"held":false,"holder":null,"since":null},"record":null}
```

## 退出码

| 退出码 | 含义 | `ok` | `touched` |
|---|---|---|---|
| 0 | 成功 | true | `deploy` 是 true，其余 false |
| 10 | 拒绝或不通过，这条命令没动生产 | false | false |
| 20 | 失败，而且动过生产（只有 `deploy` 会有） | false | true |
| 30 | 结果未知 | null | 只读子命令 false；`deploy` 可以是 true / false / null |
| 2 | 用法错 | false | false |

退出码、`ok`、`touched` 必须按这张表对上，不许有别的组合，也不许用别的退出码。几个容易写错的地方：

- **不通过不能退出 0**。`verify` 没过是退出 10，`has_migrations` 判出有迁移也是退出 10：退出 0 只表示「可以往下走」。
  所以 `has_migrations a b && deploy b` 只在确定没有迁移时才会部署。
- **一旦开始执行会改生产的步骤，`touched` 就是 true**，哪怕第一步就报错。动过生产后的失败是 20，不能报成 10。
- `deploy` 的目标就是线上这一版时拒绝（退出 10，`descendant` 为 false），不重新部署。
- `deploy` 退出 0 时 `live_sha` 等于 `target_sha`；`verify` 退出 0 时也是。

## 「未知」怎么判

脚本这边，下面任何一种都报退出 30、`ok` 为 null：

- 读生产失败（连不上、命令非零退出）、超时没回、读回来的内容认不出（空的、`unknown`、短 sha、报错页、乱码、认不出的部署记录）。
  读不出的字段写 null，不填默认值，不用缓存或本地仓的值顶替，也不替它补全。还没动生产时读不出，就不做任何会改生产的事。
- git 判不出来：`merge-base --is-ancestor` 的退出码不是 0 或 1、sha 在仓里找不到、diff 出错。不能当成「是后代」或「没有迁移」。
- 每次读生产都要有自己的超时，到点放弃并报未知，不能一直等。
- **读失败优先**：`deploy` 动过生产之后，只要有一次需要的读没读成（切换后回读线上版本超时、连接断了），整体就是未知，
  哪怕前面某一步已经明确失败（那一步照实写成 false，另加一项 null）。这时 `touched` 写 true（说不清就写 null），
  记录按上面 `record` 的规则写，不重试。锁放不掉就留着，交给人处理。

调用方这边，下面任何一种都按未知处理（保留现场、报告，不重试、不继续）：命令超时或被杀；退出码不是 0 / 2 / 10 / 20 / 30；
最后一行不是合规的 JSON；有契约里没有的字段；退出码和 `ok`、`touched` 对不上；缺了该子命令必须有的检查项或字段，
或者字段之间互相矛盾（`verify` 退出 0 但线上和目标不是同一版，`deploy` 退出 0 但记录写着 `failed`，锁占着而 `lock` 检查项是 true）。
只有「退出 0 且 `ok` 为 true」才能往下走。这套判读有现成的实现：
`python3 -I .github/scripts/deploy_contract.py judge --exit-code <n> --stdout-file <文件>`，
输出 `{"verdict": "ok" / "refused" / "failed" / "unknown" / "usage", "problems": [...]}`，退出码是判读结果对应的那个（unknown 是 30）。

## 写进脚本的三道闸

`plan` 和 `deploy` 都要执行，`deploy` 不能假设调用方先跑过 `plan`。任一条不成立就拒绝（退出 10），判不出来就未知（退出 30）。

1. **后代检查**（`descendant`、`default_branch`）：目标 sha 必须是线上 sha 的严格后代
   （`git merge-base --is-ancestor <线上> <目标>` 成立且两者不相等），并且在默认分支上
   （`git merge-base --is-ancestor <目标> origin/<默认分支>` 成立）。往回退、旁支上的提交、没合并的分支都拒绝。
2. **有迁移就拒绝**（`migrations`）：`<线上>..<目标>` 区间里有数据迁移就拒绝，判法和 `has_migrations` 是同一份代码。
   哪些路径算迁移由各仓定，宁可多判。按路径判时用 `git diff --name-only -z` 的原始路径：不带 `-z`，git 会给非 ASCII
   路径加引号转义，按目录匹配就漏掉。带迁移的批次怎么上线不在 v1 里，仍按各仓 deploy 技能由人来做。
3. **部署锁**（`lock`）：同一个仓同一时间只有一个部署。锁放在生产上，记下谁占的、何时占的；加锁要原子（两个同时来只有一个成功）；
   锁被占着时 `plan`、`deploy` 都拒绝；整个部署过程一直占着；`deploy` 结束时放掉自己的锁，不动别人的锁。

**锁内重核**：预检和加锁之间，线上可能被别的部署换掉。`deploy` 拿到锁以后，要在锁内重新读线上版本、重跑后代和迁移检查
（或者先加锁、再做全部检查），不成立就放锁、拒绝，不能凭加锁前读到的旧版本接着部署，否则两次部署交错时会把线上退回旧版本。

拒绝时生产不能有任何变化：所有检查都在第一步写操作之前做完。

## 契约测试

`.github/scripts/deploy_contract.py run --command <被测命令>` 把被测命令在假生产上跑一遍。它会真的调 `deploy`，所以有三层防护，
前一层不成立就不往下走：

1. **只在 GitHub 托管机上跑**（用完即弃、没有生产凭据）。不是托管机就拒跑，被测命令一次都不调；工作流固定用托管机，
   不接受自托管 runner。开发机和自托管 runner 上可能有生产凭据，不要想办法绕过去在上面跑。
2. **先握手**，只发只读的 `status`：什么生产入口都不给时必须拒绝运行（退出 2），证明主机和凭据没有写死；再给一份
   `live_sha` 是随机 sha、锁持有人是随机串的假生产，`status` 必须把这两个值原样报出来，证明它读的是假生产。
   `deploy` 第一次被调用也是握手：锁被随机持有人占着，它必须拒绝并报出这个持有人。握手不过，后面的命令一条都不发。
   契约里没有 `rollback`，契约测试也不调它。
3. **清环境**：跑被测命令时 `HOME` 换成空的临时目录，环境变量只留 `PATH`、语言、`TMPDIR` 和下面四个。

它用环境变量把假生产交给被测命令：

| 环境变量 | 内容 |
|---|---|
| `DEPLOY_CONTRACT_PROD` | 假生产目录。被测命令对「生产」的所有读写都要落在这个目录里 |
| `DEPLOY_CONTRACT_REPO` | 夹具 git 仓。后代检查、默认分支、迁移都对它判 |
| `DEPLOY_CONTRACT_FAULT` | 出错注入，没设就是不注入 |
| `DEPLOY_CONTRACT_DEADLINE_S` | 每次调用的期限（秒）。到点没结束就被杀并判红，读生产的超时要比它短 |

**假生产目录**里有两个格式固定的文件，其余文件归被测命令自己用（部署记录、暂存目录等）：

- `live_sha`：一行，线上版本的 40 位 sha。`deploy` 成功后要把它改成目标 sha。握手时它是一个仓里没有的随机 sha。
- `lock`：文件存在就是锁被占着，内容是 `{"holder": "谁", "since": "YYYY-MM-DDTHH:MM:SSZ"}`。`deploy` 加锁就是建这个文件，放锁就是删掉。
- `hold_waiting`、`hold_resume`：交错场景用的两个标记，见下面的出错注入；不算生产内容。

契约测试在每次调用前后给整个目录做内容快照：拒绝、用法错、只读子命令之后，目录必须逐字节不变。它还会直接把 `live_sha`、
`lock` 写成乱码（空的、`unknown`、短 sha、报错页、非 UTF-8、删掉）来核「认不出就是未知」。

**夹具仓**是一个本地 bare 仓的克隆，默认分支 `main`，`origin/HEAD` 指向 `origin/main`，线上版本通常是 L：

```
A ── L ── D ── M ── N    main     D 可以部署；M 比 D 多一个迁移文件（路径由 migration-path 给，要落在本仓判迁移的规则里）；
│         │                       N 比 M 多一个同目录、中文文件名的迁移文件
│         └─── F         feature  是 L 的后代，但没合并进默认分支
└── S                    side     不是 L 的后代
```

**出错注入**（`DEPLOY_CONTRACT_FAULT`）由被测命令这一侧的假传输实现：

| 值 | 假传输要怎么做 | 契约测试期望 |
|---|---|---|
| `read_fail` | 每次碰生产都失败（像 ssh 退出 255） | 退出 30，生产不变 |
| `timeout` | 每次碰生产都挂住不回 | 期限内退出 30，生产不变 |
| `write_fail` | 读照常；把 `live_sha` 换成目标版本那一步失败 | 退出 20，`touched` 为 true，留下 `failed` 记录 |
| `lost_after_write` | `live_sha` 换成目标版本之后，后面每次碰生产都失败（连接断了） | 退出 30，`touched` 不是 false |
| `hold_before_lock` | 加锁这一步动手之前：建 `hold_waiting`，等 `hold_resume` 出现再继续 | 见下 |
| `hold_after_lock` | 加锁成功之后、还占着锁：建 `hold_waiting`，等 `hold_resume` 出现再继续 | 见下 |

两个 `hold_*` 用来真的起两个进程交错跑。停着的时间就是另一次调用跑完的时间，被测命令给单次生产访问设的超时要比这长。

- 交错部署（`hold_before_lock`）：线上是 A；甲部署 L，停在加锁前；乙部署 D，跑完成功；放行甲。甲必须在锁内重核后拒绝
  （退出 10），最后线上是 D、最近一条记录是 D 的 `deployed`：一次成功、一次被拒。
- 部署中锁真的在（`hold_after_lock`）：甲部署 D，加完锁停住；这时假生产里要有写着持有人和时间的 `lock`，乙的 `plan`、
  `deploy` 都被锁挡住（退出 10）；放行甲，甲部署成功，锁放掉。

**怎么接**：被测命令可以是仓里一层薄包装，把这几个变量接到真脚本的入口上（把 ssh 换成一个在假生产目录里执行的假 ssh、
把代码仓路径指到夹具仓）。包装只管接线：后代检查、迁移检查、锁、JSON 和退出码必须出自真正的部署脚本，否则测的不是它。
`DEPLOY_CONTRACT_*` 只有契约测试会设，真脚本里不要留「设了就跳过检查」的分支。合规的参考实现见 `tests/deploy_contract_fakes/compliant.py`。

**测试组和规则**：`--groups` 选要跑的组（`status plan deploy verify has_migrations usage`，默认全部），还没对齐完的仓先只跑已对齐的组；
握手每次都跑。不符合时每条报一个规则名：

| 规则 | 管什么 |
|---|---|
| `handshake` | 没给入口就拒绝；读的确实是假生产。不过就停 |
| `last-line-json`、`fields` | 最后一行是 JSON；字段齐全、类型正确、没有契约之外的字段 |
| `exit-code`、`exit-ok-touched`、`checks` | 退出码在契约里；退出码、`ok`、`touched`、检查项对得上 |
| `status`、`plan`、`deploy`、`verify`、`has-migrations` | 各子命令必须有的检查项和字段，字段之间不矛盾 |
| `untouched` | 只读子命令、拒绝、用法错、`touched` 为 false 时假生产没被改 |
| `unknown-on-fault`、`deadline` | 读不到、认不出、断了联系时报未知；命令自带超时 |
| `descendant`、`default-branch`、`migrations`、`lock` | 三道闸各自真的拦得住；部署中锁真的在 |
| `stale-precheck` | 拿到锁后在锁内重核：两次部署交错时一次成功、一次被拒 |
| `deploy-effect`、`deploy-failure` | 报成功时线上真的换了、记录写了；动过生产后的失败报 20 并留记录 |
| `usage` | 用法错退出 2 |

**接入**（`<提交 SHA>` 换成 md5labs/.github 主干上的某个提交）：

```yaml
jobs:
  deploy-contract:
    permissions:
      contents: read
    uses: md5labs/.github/.github/workflows/deploy-contract.yml@<提交 SHA>
    with:
      command: deploy-contract-shim.sh        # 被测命令，相对 working-directory，要有可执行位
      working-directory: ops
      groups: status                          # 全部对齐后去掉这一行
      migration-path: packages/db/prisma/migrations/20990101000000_contract_test/migration.sql
```

检查名是「deploy-contract / contract」。本机不能直接对被测脚本跑契约测试；改完推到 PR，由这个工作流在托管机上跑。

## v1 不管的事

- 服务第一次上线（生产上还没有线上版本）：`live_sha` 读不出就是未知，首次上线由人来做。
- 带迁移的批次、配置档、热修怎么上线：仍按各仓 deploy 技能，用户说了才做。
- 谁能触发部署、批准的 sha 怎么核对：归部署 workflow 管，不在脚本契约里。
- `verify` 除了「线上是这个 sha」之外查什么（健康检查、冒烟、观察期）：各仓自定，写进 `checks`。
