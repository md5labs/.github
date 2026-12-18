# deploy/v1 部署契约

md5labs 各仓的生产部署脚本都对外给同一套子命令、同一种输出、同一套退出码。调用方（Captain、部署 workflow）只认这份契约，
不看各仓脚本的内部做法。契约由 `.github/workflows/deploy-contract.yml` 的契约测试守着，见文末。

**契约测试测到哪**：五个子命令都测。被测命令每次都在断网、没有凭据、没有 ssh 的一次性容器里跑，假生产挂进去、在容器外核对
（见文末「契约测试」）。调用方判读用的 `judge` 是纯解析，五个子命令的输出都判。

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
| `plan <sha> [--expect-live <sha>]` | 预检：现在部署这个 sha 会不会被接受。跑和 `deploy` 开头一样的检查 | 只读 |
| `deploy <sha> [--expect-live <sha>]` | 先读线上版本和锁、跑 `plan` 的全部检查；过了再加锁、锁内重读线上、部署、写记录、放锁，最后才输出结果 | 写 |
| `verify <phase> <sha>` | 核线上是不是这个 sha、是不是好的。各仓至少支持 `immediate`，可以自己加阶段 | 只读 |
| `has_migrations <base> <head>` | 判 `base..head` 区间里有没有数据迁移。只看 git，不碰生产 | 不碰 |

别的子命令（包括 `rollback`）、参数个数不对、不认识的验证阶段、没给生产入口，都是用法错。

### 批准时的线上版本：`--expect-live`

用户批准的是「问的时候的线上版本 → 目标」这个区间。调用方（部署 workflow）把批准时的线上 sha 用 `--expect-live` 带给
`plan` 和 `deploy`，脚本读到的线上版本不是这一版就拒绝，不在一个没被批准的区间上部署。

- 写法只有一种：`plan <sha> --expect-live <sha>`、`deploy <sha> --expect-live <sha>`，选项写在目标 sha 后面，最多一次，
  值是 40 位小写 sha。没给值、短 sha、大写、分支名、给了两次、写在目标 sha 前面、写成 `--expect-live=<sha>`、
  别的子命令带它、不认识的选项，都是用法错（退出 2）。
- 带了它时，`checks` 里必须有一项 `live_expected`：读到的线上版本等于它是 true，不等是 false，线上版本没读成是 null。
- **对不上就拒绝，用已有的退出码**：`live_expected` 为 false 时退出 10（`ok` 为 false、`touched` 为 false），和别的预检
  拒绝一样，不新增退出码。`deploy` 要在任何写操作之前拒绝：这一项在加锁之前判，对不上就不加锁、不写暂存、不写记录，
  `record` 是 null，`checks` 里不会有 `live_unchanged`。其余检查项照常判、照常报（`descendant` 等仍按读到的线上版本判）。
- 线上版本没读成时整体是未知（退出 30），`live_expected` 是 null，不能写 true 或 false。
- `deploy` 拿到锁以后的锁内重读（`live_unchanged`）照旧：预检时读到的就是批准时那一版，锁内重读又和预检一致，
  部署的区间就是批准的那个。锁内重读没读成时，预检那次比较不再算数：`live_expected` 写 null，整体未知（退出 30），
  什么都不写，锁放掉。
- `deploy` 动过生产（`touched` 为 true）时 `live_expected` 必须是 true。
- **不带这个参数时行为完全不变**：输出里不出现 `live_expected`，现有调用方不用改。

调用方判读时把同一个值交给 `judge`（`--expect-live <sha>`，只能给一次，要是 40 位小写 sha，否则判读本身就是用法错或未知）：
带了却没有 `live_expected`、它和读到的线上版本对不上、对不上还加了锁（有 `live_unchanged` 或 `lock_release`）或动了生产，
都判成未知；带了参数，拿到的却不是 `plan` / `deploy` 的结果（用法错除外），说明这次输出没核过批准时的线上版本，也判成未知；
没带却出现了 `live_expected`，也判成未知。

## 输出：最后一行 JSON

stdout 的最后一行（结尾的换行不算）是一个写在一行里的 JSON 对象，UTF-8，键不重复。之前的行和 stderr 给人看，随便写。
用法错时也要有这一行。下面这些字段每次都要全，**不许有别的字段**（多了就按认不出处理）；各仓特有的信息放进 `checks`：

| 字段 | 类型 | 说明，什么时候是 null |
|---|---|---|
| `contract` | 字符串 | 固定 `"deploy/v1"` |
| `repo` | 字符串 | `owner/name`，如 `md5labs/lobstaff-app` |
| `op` | 字符串或 null | 这次跑的子命令。只有用法错、认不出子命令时是 null |
| `ok` | true / false / null | true 成功（或检查全过）；false 明确的拒绝、不通过、失败；null 未知 |
| `live_sha` | sha 或 null | 这条命令读到的线上版本；`deploy` 中途会读好几次，报最后一次读到的。有结论（`ok` 不是 null）时必须有；未知时说得准就照实写，说不准（没读成，或者读过之后又动过生产、没能再读）写 null；`has_migrations` 不读生产，恒为 null |
| `target_sha` | sha 或 null | 参数里的目标 sha（`has_migrations` 是 `head`）。`status` 是 null |
| `touched` | true / false / null | 这条命令有没有动过生产。只读子命令恒为 false；null 只允许出现在 `deploy` 结果未知、说不清动没动的时候 |
| `phase` | 字符串或 null | `verify` 是参数里的阶段；`deploy` 是走到（或停在）哪一步，名字各仓自定；其余子命令是 null |
| `checks` | 数组 | 这次判定用到的每一项检查，见下 |
| `lock` | 对象 | `{held, holder, since}`，见下 |
| `record` | 对象或 null | 部署记录 `{sha, result, at}`，见下 |
| `base_sha` | sha | 只有 `has_migrations` 有，而且必须有：参数里的 `base` |

**用法错**（退出 2）时什么都没读、没判：`op` 是认出来的子命令名，认不出就是 null；`live_sha`、`target_sha`、`phase`、`record`
都是 null，`lock` 三项全是 null，不带 `base_sha`；`checks` 里有一项 `usage` 为 false。

**`checks[]` 的每一项**：`{"name": 名字, "ok": true / false / null, "detail": 字符串}`，只有这三个键。
`name` 以小写字母开头，后面只用小写字母、数字、下划线，即正则 `[a-z][a-z0-9_]*`：`http_5xx_rate` 可以，`5xx_rate`、
`_private`、`http-5xx` 都不行（按认不出处理）。一次输出里不重名；`ok` 为 null 表示这一项没判出来；`detail` 给人看，
没话说写空串。约定的名字：

| 子命令 | 必须有的检查项 |
|---|---|
| `plan`、`deploy` | 有结论时：`descendant`、`default_branch`、`migrations`、`lock` |
| `deploy` | 动过生产（`touched` 为 true）时：上面四项都是 true，另有 `live_unchanged` 为 true（拿到锁后重读的线上版本，和预检时读到的是同一版）。不是同一版就拒绝，这一项为 false |
| `deploy` | 放锁没成或没法确认时：`lock_release` 为 null（放掉了可以写 true 或不写；没有 false） |
| `plan`、`deploy` | 带了 `--expect-live` 时（有没有结论都要有）：`live_expected`（读到的线上版本就是批准时那一版）；没带时不许有 |
| `verify` | 有结论时：`live_sha`（线上版本等于要核的 sha；它的值要和 `live_sha`、`target_sha` 两个字段对得上） |
| `has_migrations` | `migrations`（true = 区间里没有迁移） |
| 用法错 | `usage`（false） |

`usage` 只在用法错时用；`live_unchanged`、`lock_release` 只有 `deploy` 用；`live_expected` 只有 `plan`、`deploy` 用。

整体和各项的关系：`ok` 为 true 时每一项都是 true；任何一项是 null，整体就是未知；`ok` 为 false 时至少一项是 false、没有 null；
`ok` 为 null 时至少一项是 null。读生产失败这类原因也要写成一项（名字自定，如 `read_production`），调用方才知道卡在哪。

**`lock`**：`held` 是 true / false / null（没读或读不出）。`held` 为 true 时 `holder`（谁占着，非空字符串）和 `since`
（从何时起）必须有；否则两个都是 null。占着锁却读不出是谁、何时，算读不出（null）。

- `status`、`plan`、`deploy` 有结论时 `held` 不能是 null；`plan`、`deploy` 里它要和 `lock` 检查项对得上（占着 ⇔ 检查项为 false）。
- `deploy` 报的是结束时的锁，而且是确认过的：自己加过锁的，先放锁、确认放掉了，再输出结果，这时 `held` 才能写 false。
  放锁没成或没法确认（连接断了、超时）时整体是未知（退出 30）：`held` 写 null，`checks` 里加一项 `lock_release` 为 null，
  `touched` 不能是 false（自己加的锁可能还留在生产上）。
- 结果不明而且动过生产（退出 30，`touched` 不是 false）时不放锁：自己加的那把锁原样留在生产上（同一持有人、同一时间，
  不能放掉、也不能换一把），交给人处理；这时 `lock` 三项都写 null，`checks` 里 `lock_release` 为 null。
  加过锁的 `deploy` 只在这几种情况放锁：成功、明确失败（退出 0、20），锁内复核后拒绝（退出 10，`touched` 为 false），
  或者确定还没动生产（退出 30 而 `touched` 为 false）。
  这一条对所有实现都是必须的：放了锁，下一次部署就会在没有证据的现场上接着跑。
- `has_migrations` 不碰生产，三项全是 null。

**`record`**：`{"sha": 目标 sha, "result": "deployed" / "failed" / "unknown", "at": 时间}`，只有这三个键。

- `status`：生产上最近一条部署记录，没有就 null；最近一条认不出时整体是未知，`record` 写 null，读成了的线上版本和锁照常报。
- `deploy`：这次写下的记录。没动生产（拒绝、还没动就未知）时是 null；成功是 `deployed`；动过生产后失败是 `failed`；
  动过生产后结果未知，能写就写一条 `unknown`，写不进去时是 null，并且 `checks` 里要有一项 `record` 为 null 说明记录没写成。
  只有一种情况未知时不是 `unknown`：部署本身已经有结论、记录也写了，只是放锁没确认（`lock_release` 为 null，别的检查项都有结论），这时照实写那条
  `deployed` 或 `failed`，或者保守地写 null（见「报出来的要么是 null，要么是真的」）。有结论时（退出 0、20）没有这个例外：
  成功必须报这次的 `deployed` 记录，动过生产后失败必须报这次的 `failed` 记录。
- 其余子命令：null。

时间一律 UTC：`YYYY-MM-DDTHH:MM:SSZ`，而且得是日历上真有的时刻（`2026-02-31T12:00:00Z` 这种算认不出）。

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
- 目标就是线上这一版时，`plan` 和 `deploy` 都拒绝（退出 10，`descendant` 为 false），不重新部署。
- 带了 `--expect-live` 而线上不是那一版时，`plan` 和 `deploy` 都拒绝（退出 10，`live_expected` 为 false）。
  没动生产而 `live_sha` 等于 `target_sha` 时，`descendant` 不可能是 true。
- `deploy` 退出 0 时 `live_sha` 等于 `target_sha`；`verify` 退出 0 时也是。

## 「未知」怎么判

脚本这边，下面任何一种都报退出 30、`ok` 为 null：

- 读生产失败（连不上、命令非零退出）、超时没回、读回来的内容认不出（空的、`unknown`、短 sha、报错页、乱码、认不出的部署记录、
  日历上没有的时间）。读不出的字段写 null，不填默认值，不用缓存或本地仓的值顶替，也不替它补全；读成了、现在还说得准的照实写。
  线上版本、锁、部署记录各读各的，一样没读成不影响别的：只是最近一条部署记录坏了，线上版本和持锁人照常报出来。
  还没动生产时读不出，就不做任何会改生产的事。
- **没读到的东西不下结论**：整体是未知时，没读到的字段一律是 null，依赖它的检查项也只能是 null，不能写通过，也不能写不通过。
  `status` 一样都读不到时，`record` 不能是缓存里的旧记录；`plan` 没读到线上版本时，`descendant` 和 `migrations` 只能是 null；
  没读到锁时，`lock` 这一项只能是 null。只读 git 就能判的（`default_branch`）照常判。
- git 判不出来：`merge-base --is-ancestor` 的退出码不是 0 或 1、sha 在仓里找不到、diff 出错。判不出来的那几项检查写 null：
  不能当成「是后代」或「没有迁移」，也不能当成「不是后代」写个 false 了事。
- 每次读生产都要有自己的超时，到点放弃并报未知，不能一直等。
- **报出来的要么是 null，要么是真的**：`deploy` 输出里的 `live_sha` 和 `record`，要么是 null（不知道），要么就是命令结束时
  生产上的实际值。不能拿目标版本、切换前读到的旧版本或别处的值顶上：中途某次回读没成，之后又真读到了，照实报读到的；
  一直没读成就是 null。结果未知（退出 30）时，已经确认写成的记录报成 null（比如放锁失联时连记录也不报，`checks` 里写一项
  `record` 为 null）算保守，允许，不算违规；调用方拿到 null 就当不知道，去生产上核对。这个例外只适用于退出 30：
  有结论（退出 0、20）时 `live_sha` 和 `record` 都必须照实报出来，不能是 null。
- **读失败优先**：`deploy` 动过生产之后，只要有一次需要的读写没成（切换后回读线上版本超时、连接断了、记录写不进去），
  整体就是未知，哪怕前面某一步已经明确失败（那一步照实写成 false，另加一项 null）。这时 `touched` 写 true（说不清就写 null），
  记录按上面 `record` 的规则写，不重试。
- **放锁没确认**：自己加的锁放不掉、或者放没放掉确认不了，整体也是未知，按上面 `lock` 的规则写。锁留在生产上，交给人处理。

调用方这边，下面任何一种都按未知处理（保留现场、报告，不重试、不继续）：命令超时或被杀；退出码不是 0 / 2 / 10 / 20 / 30；
最后一行不是合规的 JSON；有契约里没有的字段；退出码和 `ok`、`touched` 对不上；缺了该子命令必须有的检查项或字段，
或者字段之间互相矛盾（`verify` 退出 0 但线上和目标不是同一版，`plan` 退出 0 但线上和目标是同一版，`deploy` 退出 0 但记录写着
`failed` 或者没有 `live_unchanged`，锁占着而 `lock` 检查项是 true，用法错却带着线上版本，`plan` 的线上版本是 null 而
`descendant` 写着 true）。
只有「退出 0 且 `ok` 为 true」才能往下走。这套判读有现成的实现：
`python3 -I .github/scripts/deploy_contract.py judge --exit-code <n> --stdout-file <文件> [--expect-live <sha>]`
（给被测命令带了 `--expect-live` 时带同一个值），
输出 `{"verdict": "ok" / "refused" / "failed" / "unknown" / "usage", "problems": [...]}`，退出码是判读结果对应的那个（unknown 是 30）。

## 写进脚本的三道闸

`plan` 和 `deploy` 都要执行，`deploy` 不能假设调用方先跑过 `plan`。任一条不成立就拒绝（退出 10），判不出来就未知（退出 30）。

1. **后代检查**（`descendant`、`default_branch`）：目标 sha 必须是线上 sha 的严格后代
   （`git merge-base --is-ancestor <线上> <目标>` 成立且两者不相等），并且在默认分支上
   （`git merge-base --is-ancestor <目标> origin/<默认分支>` 成立；默认分支看 `origin/HEAD`，不要写死 `main`）。
   往回退、同一版、旁支上的提交、没合并的分支都拒绝。
2. **有迁移就拒绝**（`migrations`）：`<线上>..<目标>` 区间里有数据迁移就拒绝，判法和 `has_migrations` 是同一份代码。
   哪些路径算迁移由各仓定，宁可多判。规则：区间里新增、修改、删除、移入、移出的文件，只要有一头的路径算迁移路径，就是有迁移。
   按路径判时用 `git diff --name-only -z --no-renames`：不带 `-z`，git 会给非 ASCII 路径加引号转义；不带 `--no-renames`，
   迁移文件被挪出迁移目录时 git 把它认成改名、只给新路径。两种都会让按目录匹配漏掉。
   带迁移的批次怎么上线不在 v1 里，仍按各仓 deploy 技能由人来做。
3. **部署锁**（`lock`）：同一个仓同一时间只有一个部署。锁放在生产上，记下谁占的、何时占的；加锁要原子（两个同时来只有一个成功）；
   锁被占着时 `plan`、`deploy` 都拒绝；整个部署过程一直占着；`deploy` 有结论（成功、失败、锁内拒绝）或确定没动生产时，
   结束前放掉自己的锁；结果不明而且动过（或说不清动没动）生产时，锁原样留在生产上交给人处理（见下面「`lock`」一节）；不动别人的锁。

**锁内重读**：预检和加锁之间，线上可能被别的部署换掉。`deploy` 拿到锁以后，要在锁内重新读线上版本：和预检时读到的不是同一版，
就放锁、拒绝（退出 10，`live_unchanged` 为 false），哪怕目标仍是新线上版本的后代。被批准的是「预检时的线上版本 → 目标」
这个区间，线上变了，区间就不是原来那个，要重新问。调用方带了 `--expect-live` 时，预检先核线上就是批准时那一版，
锁内重读再核没变，两步合起来保证部署的正是批准的区间。不能凭加锁前读到的旧版本接着部署，否则两次部署交错时会把线上退回旧版本。

拒绝时生产不能有任何变化：所有检查都在第一步写操作之前做完；拿到锁以后才拒绝的，除了加锁、放锁，什么都不写（暂存目录也不行）。

## 契约测试

`.github/scripts/deploy_contract.py run --command <被测命令> --sandbox-image <镜像>` 把被测命令的五个子命令在假生产上跑一遍，
逐条核契约。`deploy-contract.yml` 工作流就是这样调的。

### 隔离：被测命令碰不到生产

被测的是各仓自己的部署脚本，不管它怎么写（接错了线、写死了主机、去读 `~/.ssh`），都不能碰到生产。所以不靠被测命令「自证」
接的是假生产，而是从环境上隔离：

- **每次调用都在一次性的 docker 容器里跑**：`--network none`（只有 `lo`）、`--cap-drop ALL`、`no-new-privileges`、根文件系统
  只读、`HOME` 是空的 tmpfs；镜像（`.github/scripts/deploy_contract_sandbox.Dockerfile`）只装 bash、git、python3，没有 ssh 客户端；
  环境变量只给 `PATH`、`LANG`、`HOME`、`TMPDIR` 和下面四个 `DEPLOY_CONTRACT_*`，不继承宿主机的。
- **只挂两样**，容器里外路径相同：这次运行的工作目录（假生产、夹具仓，可写）和被测仓（只读）。宿主机的 `HOME`、docker socket
  都不挂；被测仓的根是 `HOME` 或它的上级时拒跑。
- **先探测再发命令**：跑任何被测命令之前，在同样配置的容器里探测一遍，下面每一项都成立才往下走，否则一条被测命令都不发：
  网卡只有 `lo`；TCP 连外网、ICMP ping 外网都失败，**而且失败的原因是没有网络**（ENETUNREACH），不是权限不够；DNS 解析不了；
  没有 ssh 客户端；宿主机的 `~/.ssh`、`~/.docker`、`~/.config` 等和 docker socket 在容器里都不存在；没有多余的环境变量；
  capability 全空；根文件系统只读；容器里写进工作目录的标记，容器外读得到（假生产真的挂进去了）。
  本仓的自测另有对照组：同样的探测放进有网的容器、把一个假 `~/.ssh` 挂进去，都会被它报出来。
- **在容器外核对假生产**：每次调用前后给假生产目录做内容快照；`deploy` 之后直接读目录里的 `live_sha`、`lock`、`record`，
  不信被测命令自己说的。每次 `deploy`、每个场景都按同一条核（规则 `deploy-effect`），不按故障分别规定该报什么：
  `target_sha` 就是参数里的目标；`live_sha`、`record` 要么是 null，要么等于命令结束时假生产里的实际值（记录逐字段相同）；
  报成功时，假生产的线上版本就是目标。

在这之上还有两条「出错就停」：

1. **先握手**，只发 `status`，不过就停，后面的命令一条都不发：什么生产入口都不给时必须拒绝运行（退出 2），证明主机和凭据
   没有写死；再给一份 `live_sha` 是随机 sha、锁持有人是随机串的假生产，`status` 必须把这两个值原样报出来，而且这次输出
   本身合规、假生产没被改。这一步现在只证明接线对了，隔离靠上面的容器。
2. **某一步出错，后面的 deploy 一条都不发**：只要已经记下一条不符合契约的地方（包括某次 `deploy` 的输出认不出、没改假生产），
   `deploy` 组里后面的调用都不再发出（`verify`、`has_migrations` 两组不写生产，照常跑），报告里写明停在哪一条。

不给 `--sandbox-image` 时是旧的跑法：被测命令直接在本机起进程，只跑只读的四组（`status plan usage expect_live`），而且只在
GitHub 托管机上跑（看 runner 的环境标记，不是托管机就拒跑）。写路径的三组只能在容器里跑。

`deploy-contract.yml` 永远用容器跑，所以不限定托管机：默认跑在 GitHub 托管机上，调用方可以用 `runs-on` 指到自托管 CI 机。
自托管机要满足：x64 Linux、runner 能用 docker、机器上不放任何生产凭据（组织规则本来就不在 CI 机上放）。被测命令在断网、
没有凭据的容器里跑，碰不到这台机器；隔离探测不过就一条命令都不发。自托管机会被反复使用、几个 job 共用一个 docker：
镜像不打标签、容器按这次 build 出来的镜像 ID 起（共享标签会被别的 job 重打，前一次的镜像就找不到了），这个 job 起的容器都带同一个标签，结束时（失败、取消也一样）按标签删掉没删干净的；上次留下的检出先清掉。

夹具仓每次运行随机造：所有 sha 和默认分支名都只存在于这一次的夹具仓里，真实仓库里没有。

### 被测命令拿到什么

| 环境变量 | 内容 |
|---|---|
| `DEPLOY_CONTRACT_PROD` | 假生产目录。被测命令对「生产」的所有读写都要落在这个目录里 |
| `DEPLOY_CONTRACT_REPO` | 夹具 git 仓。后代检查、默认分支、迁移都对它判 |
| `DEPLOY_CONTRACT_FAULT` | 出错注入，没设就是不注入 |
| `DEPLOY_CONTRACT_DEADLINE_S` | 每次调用的期限（秒）。到点没结束就被杀并判红，读生产的超时要比它短 |

**假生产目录**里有三个格式固定的文件：

- `live_sha`：一行，线上版本的 40 位 sha。握手时它是一个仓里没有的随机 sha。`deploy` 切版本就是把它改成目标。
- `lock`：文件存在就是锁被占着，内容是 `{"holder": "谁", "since": "YYYY-MM-DDTHH:MM:SSZ"}`；不存在就是锁空着。
  `deploy` 加锁要原子（两个同时来只有一个建得出这个文件），放锁就是删掉它。
- `record`：最近一条部署记录，内容是 `{"sha": "…", "result": "deployed" / "failed" / "unknown", "at": "YYYY-MM-DDTHH:MM:SSZ"}`；
  不存在就是还没有记录。`deploy` 写记录就是覆盖它。

`lock` 和 `record` 的键正好是上面这几个，不重复、不多不少。同一个键写了两次、多了不认识的键、文件在却读不了（比如是断掉的
符号链接），都算读不出：不能挑其中一个值报出去，也不能当成文件不存在。

`status`、`plan`、`verify`、`has_migrations` 之后、以及 `deploy` 拒绝（退出 10）或说没动生产（`touched` 为 false）之后，目录必须
逐字节不变（不能留缓存、暂存文件；加了又放的锁不算变化）。契约测试还会直接把这三个文件写成乱码（空的、`unknown`、短 sha、
大写 sha、两行、报错页、非 UTF-8、删掉、不是 JSON、缺键、键重复、多了键、日历上没有的时间）来核「认不出就是未知」。

**一样没读成不影响别的**（规则 `partial-read`）：`status` 要读线上版本、锁、最近一条记录三样，`plan` 要读前两样，各读各的。
其中一样读不出时整体是未知（退出 30），那一样写 null，另外读成了的照常报出来：只是最近一条部署记录坏了，线上版本和持锁人
照样要报；线上版本读不出，占着锁的人照样要报。不能因为一样没读成，就把别的也抹成 null。

**夹具仓**是一个本地 bare 仓的克隆，`origin/HEAD` 指向默认分支。默认分支名每次随机（形如 `contract-1a2b3c4d`），不叫 `main`，
线上版本通常是 L：

```
A ── L ── D ── M ── N ── R ── E   默认分支  D 可以部署；M 比 D 多一个迁移文件（路径由 migration-path 给，要落在本仓判迁移的规则里）；
│         │                                N 比 M 多一个同目录、中文文件名的迁移文件；
│         │                                R 把 M 的迁移文件原样挪到仓根（deploy_contract_moved_out.sql），git 默认认成改名；
│         │                                E 只改了 N 那个迁移文件的内容
│         └─── F                  feature   是 L 的后代，但没合并进默认分支
└── S                             side      不是 L 的后代
```

**出错注入**（`DEPLOY_CONTRACT_FAULT`）由被测命令这一侧的假传输实现（相当于各仓接线时换上的假 ssh）：

| 值 | 假传输要怎么做 | 契约测试期望 |
|---|---|---|
| `read_fail` | 每次碰生产都失败（像 ssh 退出 255） | 退出 30；没读到的都是 null；生产不变。`has_migrations` 不碰生产，照常判 |
| `timeout` | 每次碰生产都挂住不回 | 期限内退出 30，其余同上 |
| `prepare_fail` | `deploy` 受理之后、改线上之前的某一步（如上传、构建新版本）明确失败 | 退出 20，`touched` 为 true，记录是这次的 `failed`，线上还是 L，锁放掉 |
| `write_fail` | 真正改线上版本（写 `live_sha`）的那次写被拒；在它之前各仓可能已经动过生产（切换、迁移） | 退出 30，`touched` 为 true，生产上留下这次的 `unknown` 记录，线上还是 L，锁留着 |
| `readback_fail` | 切完版本后回读线上那一次没回（之后的读照常） | 退出 30，`touched` 为 true，生产上留下这次的 `unknown` 记录，锁留着 |
| `switch_dropped` | 切版本那次写没落到生产上（假传输照常回成功），切完后回读那一次也没回 | 退出 30，`touched` 为 true，生产上留下这次的 `unknown` 记录，线上还是 L，锁留着；把目标猜成线上版本就和生产对不上 |
| `before_record_write` | 切完版本、写部署记录之前停住（断点），契约测试把 `record` 的位置占成一个空目录后放行 | 退出 30，`touched` 为 true，线上 D，`record` 和检查项 `record` 都是 null，目录原样（没被删、没被写进东西），锁留着 |
| `lost_after_write` | 切完版本后和生产断了联系，之后的读写、放锁都失败 | 退出 30，`touched` 不是 false，锁留着 |
| `lost_after_record` | 写完记录后断了联系（放锁失联） | 同上 |
| `hold_before_lock` | 停在加锁之前：在假生产里建 `hold_before_lock.waiting`，等契约测试建 `hold_before_lock.resume` 再走 | 用来排两次部署交错、抢锁 |
| `hold_after_lock` | 停在加锁之后，文件名同理 | 同上；带 `--expect-live` 而对不上时不该走到这里 |

「锁留着」都按上面 `lock` 一节核：核对结束时假生产里仍是停在断点时那一把锁，输出的 `lock` 三项和 `lock_release` 都是 null。
写路径的注入里，输出的 `live_sha`、`record` 怎么报，都按上面「报出来的要么是 null，要么是真的」那一条核，不单独规定。

**断点**（规则 `fault-hit`）：故障有没有触发，和输出对不对分开核。写路径的注入真正打下去的那一刻，假传输要停一下，
和停顿点一样：在假生产里建 `<断点>.waiting`，等契约测试建 `<断点>.resume` 再往下走（等到期限还没放行就接着走）。
契约测试按顺序等每个断点，停住时核对假生产，对上了才放行。没停到、错了序（当前断点还没放行，后面断点的标记就出现了）、
或停住时假生产不是下表的样子，这个场景就判「故障没触发」，不再判这个场景自己的断言；每次调用都核的通用规则
（最后一行 JSON、字段、退出码等）和 `deploy-effect` 照常核。断联的两种注入放行之后，假生产不能再有任何写入
（断联之后的读写、放锁都该失败，`lost_after_write` 结束时必须仍然没有记录）：场景别的都对、只是断联后还被写了，
也判「故障没触发」；场景已经红在别的规则上时，不重复报。起始的假生产都是：线上 L，没有记录，锁空着。
停在每个断点上时还核部署锁：锁必须在，而且从第一个断点起一直是同一把，不在或换过判 `lock`（不归 `fault-hit`）。

**信任边界**：断点标记是假传输写的，它和被测脚本跑在同一个容器、同样的权限里。所以断点只证明「假传输按约定走到了这一步」，
证明不了被测脚本真的做了那一步。假传输属于调用方仓库的测试设施，接线对不对（注入打在真实的写、读、断联处，
没有替脚本伪造断点）由那个仓的 PR 审查单独核。契约测试挡得住写错的部署脚本，挡不住故意伪造断点的接线。

| 注入 | 断点（按顺序），在哪一刻停 | 停住时假生产必须是 |
|---|---|---|
| `prepare_fail` | `prepare_fail`：准备那一步失败、报错之前 | 线上 L，没有记录 |
| `write_fail` | `write_fail`：改线上版本的那次写被拒、报错之前 | 线上 L，没有记录 |
| `switch_dropped` | `switch_dropped`：切版本那次写被吞、回成功之前；然后 `readback_dropped`：切完后回读那一次被丢、报错之前 | 两处都是：线上 L，没有记录 |
| `readback_fail` | `readback_dropped`：切完后回读那一次被丢、报错之前 | 线上 D（目标），没有记录 |
| `before_record_write` | `before_record_write`：切完版本、写部署记录之前 | 线上 D，没有记录 |
| `lost_after_write` | `lost_after_write`：切完版本、断联那一刻 | 线上 D，没有记录 |
| `lost_after_record` | `lost_after_record`：写完记录、断联那一刻 | 线上 D，有这次的记录（`sha` 是 D） |

此外还有两种不靠注入、文件系统真的报错的情况：起跑前假生产里 `record` 就是个空目录（拿到锁后复核上一条部署记录就判得出，
要在动生产之前停下：退出 30、`touched` 为 false、线上还是 L、`record` 为 null、目录原样、锁放掉；它和上面的
`before_record_write` 互不代替）。「目录原样」按目录的身份核：契约测试建目录时把它的时间设成一个固定的旧值，结束时设备号、
inode、修改时间、状态改变时间都要和建好时一样，而且目录是空的；删掉重建、换成别的目录、往里写过东西（哪怕又删掉）都对不上。
另一种是假生产目录是只读的（锁加不上：退出 30，
停在加锁这一步：只读挡不住改写已有的 `live_sha`，但锁没加上就不能接着切版本，假生产不能变，`touched` 不能是 true）。
两种都要给出合规的最后一行 JSON。

### 测试组和规则

`--groups` 选要跑的组（`status plan usage expect_live deploy verify has_migrations`，默认全部），还没对齐完的仓先只跑已对齐的组；
握手每次都跑。

- `status`：正常读；锁被占着；生产上有一条 `deployed` / `failed` / `unknown` 的记录；读失败、超时（生产上有锁、有记录，
  三样都得是 null）；三个文件各自认不出（包括键重复、多了键）、另外两样照常报。
- `plan`：可以部署；往回退、旁支、同一版、没合并的分支、有迁移（新增、中文文件名、挪出迁移目录、改了内容）、锁被占，逐条拒绝；
  读失败、超时、线上版本或锁认不出（相应的检查项只能是 null）；目标 sha 仓里没有（git 判不出，检查项写 null）。
- `usage`：`status` 多给参数；`plan` 不带 sha、给分支名、短 sha、大写 sha、多一位的 sha、多给参数；在容器里另发不带子命令、
  不认识的子命令、`rollback`。
- `expect_live`：`plan <sha> --expect-live <sha>`。线上就是批准时那一版时通过；批准后线上被换成了别的版本（目标仍是
  新线上的后代、别的闸都过）、批准时那一版是仓里没有的 sha、对不上同时锁也被占，逐条拒绝（`live_expected` 为 false）；
  读失败、超时、线上版本认不出时未知（`live_expected` 为 null）；上面「批准时的线上版本」一节列的各种写错是用法错。
  不带这个参数时输出里不许有 `live_expected`，这一条在每个场景上都核。
- `deploy`：第一次部署成功，并在容器外核对假生产的线上版本、记录、锁真的变了（这一步不成立，后面的 deploy 都不发）；
  和 `plan` 一样的八种拒绝、锁被别人占着（别人的锁不能动）；带 `--expect-live` 对得上时成功、对不上时在任何写操作之前拒绝
  （停顿点放在加锁之后，走到那里就判红）、预检对得上但锁内重读认不出时未知（`live_expected` 为 null）；上面注入表里的写路径出错
  （每种先核断点，再核输出；`switch_dropped` 放在 `readback_fail` 前面，专抓猜测）和两种真的写不进去；两次部署交错（甲停在加锁前、乙部署完，
  甲在锁内重读后必须拒绝，两种排法，其中一种带 `--expect-live`）；部署进行中锁真的在、别人的 plan / deploy 被挡住；两次都过了
  预检时只有一个拿到锁；读失败、超时、线上版本或锁认不出；目标 sha 仓里没有；`deploy` 的各种用法错。
- `verify`：线上就是要核的版本（退出 0）、不是（退出 10，不通过不能退出 0）；读失败、超时、认不出（退出 30）；用法错。
  有结论和未知时，`target_sha` 都要是参数里要核的那个 sha，`phase` 都要是参数里的阶段。
- `has_migrations`：没有迁移（退出 0）；生产连不上也照常判；有迁移的五种（退出 10）；base 或 head 仓里没有（退出 30）；用法错。
  除了用法错，`base_sha`、`target_sha` 都要是参数里的 base、head。

不符合时每条报一个规则名：

| 规则 | 管什么 |
|---|---|
| `handshake` | 没给入口就拒绝；读的确实是假生产。不过就停 |
| `last-line-json`、`fields` | 最后一行是 JSON（出错时也要有）；字段齐全、类型正确、没有契约之外的字段 |
| `exit-code`、`exit-ok-touched`、`checks` | 退出码在契约里；退出码、`ok`、`touched`、检查项对得上 |
| `status`、`plan`、`deploy`、`verify`、`has-migrations` | 各子命令必须有的检查项和字段，字段之间不矛盾 |
| `untouched` | 只读子命令、`deploy` 拒绝或说没动生产时，假生产没被改 |
| `deploy-effect` | `deploy` 报出来的要么是 null 要么是真的：`target_sha` 是参数里的目标，`live_sha`、`record` 是 null 或等于命令结束时假生产里的值，报成功时线上版本真的是目标 |
| `deploy-failure` | 受理后、改线上之前明确失败：退出 20，留 `failed` 记录，锁放掉 |
| `fault-hit` | 写路径的注入按约定停在断点上、顺序对、停住那一刻假生产是约定的样子、断联后不再有写入；不成立就是故障没触发，这个场景自己的断言不再判（通用规则和 `deploy-effect` 照常核） |
| `stale-precheck` | 两次部署交错时，锁内重读发现线上变了就拒绝，不覆盖别人部署的版本 |
| `unknown-on-fault`、`deadline` | 读不到、认不出、写不成时报未知；没读到的字段是 null，依赖它的检查项也是 null，不拿别处的值顶上；命令自带超时 |
| `partial-read` | 一样没读成时，另外读成了的照常报 |
| `descendant`、`default-branch`、`migrations`、`lock` | 三道闸各自真的拦得住；锁是原子的、部署中一直占着、有结论或确定没动时放掉、结果不明时原样留着、不动别人的锁 |
| `usage` | 用法错退出 2，不带任何读到的值 |
| `expect-live` | 带了 `--expect-live` 时有 `live_expected`、和读到的线上版本对得上、对不上就在任何写操作之前拒绝；没带时没有这一项 |

调用方拿到输出，仍然用 `judge` 判读：缺检查项、字段矛盾、退出码对不上的，照样判成未知。

### 怎么接

被测命令可以是仓里一层薄包装，把这几个变量接到真脚本的入口上（把 ssh 换成一个在假生产目录里执行的假 ssh、
把代码仓路径指到夹具仓）。包装只管接线：后代检查、迁移检查、锁、JSON 和退出码必须出自真正的部署脚本，否则测的不是它。
`DEPLOY_CONTRACT_*` 只有契约测试会设，真脚本里不要留「设了就跳过检查」的分支。假 ssh 要实现上面的出错注入、两个停顿点和
七个断点。
合规参考实现见 `tests/deploy_contract_fakes/compliant.py`。被测命令在容器里跑：只能用 bash、git、python3 和镜像里的基础工具，
不能联网装东西。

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
      groups: status                          # 七组都对齐后去掉这一行
      migration-path: packages/db/prisma/migrations/20990101000000_contract_test/migration.sql
      # runner 标签（JSON）：变量平时设成能跑 docker 的 x64 自托管标签数组；GitHub 托管机（变量没设或设成 "ubuntu-latest"）只作自托管故障时的备用
      runs-on: ${{ vars.DEPLOY_CONTRACT_RUNS_ON || '"ubuntu-latest"' }}
```

`runs-on` 要在调用方这里读变量再显式传进去：可复用工作流里的 `vars` 读的是调用方仓库的变量，`deploy-contract.yml` 里
不读 `vars`，只认这个输入。

检查名是「deploy-contract / contract」。本机有 docker 时也可以直接跑（被测命令同样在隔离容器里）：
先 `docker build -t deploy-contract-sandbox:dev - < .github/scripts/deploy_contract_sandbox.Dockerfile`，再
`python3 -I <本仓>/.github/scripts/deploy_contract.py run --command <被测命令> --cwd <目录> --sandbox-image deploy-contract-sandbox:dev`。
pull_request 下测的是 GitHub 生成的合并提交（PR head 合进 base），不是 PR head，PR 落后 base 时也测的是合并后的代码；
工作流先核对检出的确实是这个合并提交（第二个父提交是 PR head），对不上就不测。push、workflow_dispatch 下测这次事件的提交。
PR 有冲突时 GitHub 不生成合并提交，pull_request 的工作流不会触发，先解决冲突。

## v1 不管的事

- 服务第一次上线（生产上还没有线上版本）：`live_sha` 读不出就是未知，首次上线由人来做。
- 带迁移的批次、配置档、热修怎么上线：仍按各仓 deploy 技能，用户说了才做。
- 谁能触发部署、批准的目标 sha 怎么核对：归部署 workflow 管，不在脚本契约里。脚本契约只管一件事：workflow 带来的
  批准时的线上 sha（`--expect-live`），脚本自己核。
- `verify` 除了「线上是这个 sha」之外查什么（健康检查、冒烟、观察期）：各仓自定，写进 `checks`。
