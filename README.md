# baremetal-radar

用 GitHub Actions 每五分钟查询 Hetzner、Scaleway 和 OVHcloud 的独立服务器库存。Python 3.11+ 标准库完成采集、筛选和状态更新，通过 Telegram Bot 发送中文通知。

## 1. 初始化 GitHub 仓库

1. 在 GitHub 创建名为 `baremetal-radar` 的空仓库，选择 **Public**，先不勾选生成 README、`.gitignore` 或许可证。
2. 在项目目录执行以下命令，将 `YOUR_GITHUB_USERNAME` 替换为仓库所有者的用户名。已有本地仓库时，可从暂存文件的命令继续。若 `origin` 已指向目标仓库，可直接使用最后一条命令推送。

   ```bash
   git init -b main
   git add -- .github .gitignore LICENSE README.md radar.toml radar tests
   git commit -m "Initial baremetal-radar release"
   git remote add origin https://github.com/YOUR_GITHUB_USERNAME/baremetal-radar.git
   git push -u origin main
   ```

3. 在 GitHub 确认默认分支为 `main`。进入 **Actions**，如果看到启用提示，点击 **Enable workflows**。仓库或组织需允许 GitHub 官方的 `actions/checkout` 和 `actions/setup-python`。监控任务的写权限由工作流单独声明，仓库的默认工作流权限可保持只读。
4. `monitor` 首次写入状态时会自动创建 `state` 分支。如果仓库使用分支保护或规则集，请让 `state` 允许 Actions 创建分支并执行 `git push --force-with-lease`。限制可按分支配置。 [GitHub 分支保护](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches#allow-force-pushes)

公开仓库使用标准 Linux Runner，GitHub Actions 运行分钟免费。定时按 UTC 的第 03、08、13 分钟等触发，仅在默认分支运行。GitHub 可能延迟调度，高负载时可能丢弃排队任务。公开仓库超过 60 天无活动时，GitHub 可能停用定时工作流，可在 Actions 页面重新启用。 [GitHub Actions 计费](https://docs.github.com/en/actions/concepts/billing-and-usage) · [schedule 事件](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)

私有仓库先做手动验收时，在 **Settings → Secrets and variables → Actions → Variables** 把仓库变量 `BAREMETAL_RADAR_SCHEDULE` 设为 `paused`。定时事件会跳过监控任务，三个手动模式仍可运行。准备启用定时监控时，删除该变量。 [GitHub Actions 变量](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/use-variables)

## 2. 创建 Telegram Bot 和获取 Chat ID

1. 在 Telegram 打开官方 `@BotFather`，发送 `/newbot`，按提示设置名称和用户名。保存返回的 Bot Token。
2. 打开与新 Bot 的私聊，点 **Start** 或发送 `/start`。使用群聊时，把 Bot 加入目标群并发送 `/start@你的Bot用户名`。使用频道时，将 Bot 加为可发布消息的管理员，再发一条频道消息。
3. 在项目目录用 Python 3.11 或以上版本运行下方命令。按提示输入 Bot Token，终端会隐藏输入。命令调用 Telegram 的 `getUpdates`，仅在本机终端显示候选数字 Chat ID。群聊和频道 ID 的负号也需要复制。

   ```bash
   python -m radar chat-id
   ```

   建议先用新 Bot 的私聊验证，再接入群聊或频道。如果没有候选 ID，发送一条新消息后重试。已绑定 webhook 的 Bot 无法同时使用 `getUpdates`，本项目建议使用独立 Bot。 [Telegram Bot 创建指南](https://core.telegram.org/bots/tutorial#obtain-your-bot-token) · [Telegram getUpdates](https://core.telegram.org/bots/api#getupdates)

## 3. 配置 Secrets 并验证

在仓库 **Settings → Secrets and variables → Actions → New repository secret** 逐个添加。 [GitHub 仓库 Secrets](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/use-secrets#creating-secrets-for-a-repository)

| Secret | 用途 |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | `@BotFather` 返回的 Bot Token |
| `TELEGRAM_CHAT_ID` | 私聊、群聊或频道的数字 ID |
| `SCALEWAY_SECRET_KEY` | Scaleway Elastic Metal 报价接口使用的只读 Secret Key。法国区域的匿名报价请求实测返回 HTTP 401，完整验收三家采集器需要配置此项。 |

Hetzner 和 OVHcloud 使用公开数据源。配置 Scaleway 时，在控制台完成以下步骤。

1. 在 **IAM → Applications** 创建专用应用。 [创建 IAM 应用](https://www.scaleway.com/en/docs/iam/principals/create-application/)
2. 在 **Policies** 创建策略，选择该应用作为主体，在目标项目授予 `ElasticMetalReadOnly`。 [创建 IAM 策略](https://www.scaleway.com/en/docs/iam/policies-permissions/create-policy/) · [Scaleway 权限集](https://www.scaleway.com/en/docs/iam/policies-permissions/permission-sets/#elastic-metal)
3. 在 **API keys** 为该应用生成 API Key，把生成结果中的 **Secret Key** 保存为 GitHub 仓库的 `SCALEWAY_SECRET_KEY`。 [生成 API Key](https://www.scaleway.com/en/docs/iam/credentials/create-api-keys/) · [Scaleway 报价接口认证](https://www.scaleway.com/en/developers/api/elastic-metal/offers)

打开 **Actions → Baremetal Radar → Run workflow**，选择默认分支。

1. 运行 `telegram-test`。收到「【测试通知】Baremetal Radar 的 Telegram 通道已连通。」即验证 Bot 和 Chat ID。HTTP 403 时，检查是否已和 Bot 开启对话、Bot 是否在群内或具备频道发布权限。 [Telegram sendMessage](https://core.telegram.org/bots/api#sendmessage)
2. 运行 `check`。它先跑单元测试，再查询厂商接口，打印各库存状态和筛选条件的计数、未收录的 CPU，以及每个来源最接近达标的几项报价。同一报价有多个问题时会计入多个条件。可填写旧提交的完整 `baseline_sha`，用同一批新采集的报价重放旧 `radar.toml`。这组对比共用当前的报价解析、库存语义和 CPU 名称标准化。这个模式只读取数据。
3. 运行 `monitor`。在日志中确认采集和通知结果，并在仓库分支选择器里找到 `state`。各厂商第一次成功采集时会为当前符合条件的可订购报价生成通知。Telegram 凭据缺失或格式错误时，监控先保存采集状态和待发送通知，再报告配置错误。修正凭据后，下一次监控会处理仍符合条件的待发送通知。

公开仓库的 `state` 分支也公开。Bot Token、Chat ID 和厂商 Secret 请保存到 GitHub Actions 的仓库 Secrets，由工作流传入对应步骤的环境变量。程序调用厂商接口时只读，所有购买入口都由用户自行打开。

## 筛选和厂商接口范围

`radar.toml` 要求 **内存至少 64 GiB、公网带宽至少 1,000 Mbps、至少两块 NVMe 可组成 1,920 GB 的 RAID 0**。带宽按报价所含的公网带宽计算。内存使用二进制 GiB，存储使用十进制 GB（1 GB = 10⁹ 字节）。

设置 `nvme_raid0 = true` 时，`min_nvme_gb` 使用 RAID 0 估算容量。每组容量按最小盘乘以参与盘数计算，并取能组成的最大值。有逐盘字节数据时在最后一步转为 GB。例如两块 960 GB 盘合计 1,920 GB。关闭 RAID 0 后按原始 NVMe 总容量筛选，出厂分区和交付时的 RAID 级别以厂商说明为准。

CPU 型号经过标准化，再从性能库读取 PassMark PerformanceTest V10 单线程分和综合 CPU Mark。两项分数都达到门槛才归入该档，按满足的最高档计算预算。`[filter.cpu_thresholds]` 可调整分档，基础档下限约为桌面 i5-10400 的九成。已知同型号的双路报价采用单颗 CPU 实测评分，规格不足以确定型号时进入待核实名单。`cpu_models` 和 `cpu_contains` 分别用于精确型号和子串匹配，两者可留空。 [PassMark i5-10400 与 Ryzen 7 3700X](https://www.cpubenchmark.net/compare/3737vs3485/Intel-i5-10400-vs-AMD-Ryzen-7-3700X)

三档预算均可在 `[filter.budgets]` 下修改。默认使用 **EUR 未税** 报价。

| CPU 档位 | PassMark 单线程最低 | CPU Mark 最低 | 月租上限 | 安装费上限 | 前三个月上限 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 高性能 `modern` | 3,500 | 26,000 | 250 | 250 | 950 |
| 均衡性能 `value` | 2,500 | 17,000 | 180 | 180 | 675 |
| 基础性能 `legacy` | 2,301 | 10,756 | 100 | 100 | 375 |

前三个月成本按 **标准月租 × 3 + 一次性费用** 估算。默认最多接受 1 个月最低合同期。长期预付和首期促销报价、未知税费口径和条件所需字段缺失都会在诊断里显示。各销售站按原币读取，预算比较使用配置指定的币种，无自动汇率换算。

优先采用厂商提供的原始未税金额。OVHcloud 只给出可读取的含税金额时，使用同一销售站和币种的官方目录税率还原未税价，分别处理月租和安装费。换算记录标注适用税率，前三个月成本也按未税金额计算。税率缺失、口径冲突或安装费无法核实时，相关报价进入诊断。订单税额以账户税务资料和厂商结账页为准。 [OVHcloud 目录税率字段](https://pkg.go.dev/github.com/ovh/sdk-go@v0.8.1/pkg/order#OrderCatalogPublicLocale) · [OVHcloud 账单字段](https://docs.ovhcloud.com/en/guides/account-and-service-management/managing-billing-payments-and-services/invoice-management)

`region_priority` 默认优先德国、法国和荷兰，其次是欧洲其他地区、东京、新加坡和香港。监控保留源站各机房的采集结果，筛选和 Telegram 发送顺序使用这两级地区优先级。`datacenters = []` 表示地区范围内不限具体机房。设 `region_priority = []` 可移除地区条件。

| 厂商 | 采集范围和数据限制 |
| --- | --- |
| Hetzner | 拍卖报价计入所列 IPv4 费用，标准拍卖机无安装费。EX63、AX102 采集基础未税价格和官网可选机房，页面可选只进入诊断。各标准配置的实际库存、交付时间和选配 IPv4 金额以购买页为准。 [Server Auction](https://www.hetzner.com/sb/) · [拍卖 FAQ](https://docs.hetzner.com/robot/general/server-auction-faqs/) · [EX63](https://www.hetzner.com/dedicated-rootserver/ex63/) · [AX102](https://www.hetzner.com/dedicated-rootserver/ax102/) |
| Scaleway | 采集法国、荷兰和波兰六个可用区的 Elastic Metal 标准月付报价。一次性费用取 API 的 `fee`。库存字段来自 Offers API，具体交付时间取决于该配置和机房。 [Offers API](https://www.scaleway.com/en/developers/api/elastic-metal/offers) · [库存说明](https://www.scaleway.com/en/docs/elastic-metal/reference-content/elastic-metal-stock-levels/) · [月付条款](https://www.scaleway.com/en/elastic-metal/) |
| OVHcloud | 默认法国销售站 `FR`。销售站选择定价目录，库存由全球接口按计划、内存、数据盘、系统盘和机房匹配。实测法国目录包含法兰克福和新加坡的 EUR 报价。可用 `subsidiaries = ["FR", "DE", "NL", "SG"]` 替换单一 `subsidiary` 以查看其他市场，同硬件、机房和币种取列表中优先市场。库存接口中的 `1H-low` / `1H-high` 为即时库存，`24H`、`72H` 等表示延迟交付。 [定价目录](https://developers.eu.ovhcloud.com/reference/offers-services/orders/) · [库存 API](https://developers.eu.ovhcloud.com/reference/bare-metal-cloud/dedicated-servers/availability-ordering/) · [独服地区](https://www.ovhcloud.com/en-sg/bare-metal/regions-availability/) |
| 后续供应商 | CPU 性能库已覆盖 Worldstream Ryzen 9 9900X。Worldstream 的起始促销价、标准月租和库存还需分开核实。Worldstream、Cherry Servers、Evolushost、Leaseweb、MEVSPACE、Clouvider 的库存适配器在验证只读来源和价目口径后逐步接入。 [Worldstream 的独立服务器目录](https://www.worldstream.com/en/dedicated-servers/) |

符合筛选条件的报价首次出现、补货或月价下降时，Telegram 会收到通知。消息包含 CPU 档位和跑分、内存、NVMe 原始与 RAID 0 估算容量、公网带宽、标准月租、安装费、前三个月成本、合同期、机房、库存、交付和官网入口。GitHub Pages Dashboard 可以在后续版本读取规范化状态。

## 状态、去重与故障恢复

- `state` 分支只保存 `state.json`，含规范化库存、采集健康和时间、近期报价及库存变化、待发送队列和发送记录。报价或库存变化立即写入，平稳运行时最多约每小时更新一次采集时间。首次采集会为每个厂商建立基线。历史保留至多 30 天，价格记录和库存事件各最多 1,500 条，成功发送记录最多 500 条。
- 每次发布状态都会替换 `state` 分支的独立根提交，限制该分支可达的 Git 历史。旧 Git 对象可能由托管端暂时保留。Actions 串行运行监控任务，推送校验远端分支头，避免覆盖其他写入者的更新。
- 待发送事件先持久化，再分批调用 Telegram。收到 Bot API 的成功响应后记录发送成功。遇到限流时按 Telegram 指定的等待时间重试。网络异常或发送失败时保留待发送事件，交由后续监控处理。待发送报价会随最新库存更新或取消。若 Telegram 已接收消息、连接或 Git 推送随后中断，下一次可能重复发送该批次。
- 厂商连续 3 次采集失败时进入异常状态并生成提醒。采集失败期间保留最后一次正常库存，暂缓该厂商的库存通知。采集恢复后生成恢复提醒。如果异常提醒还在待发送队列，恢复提醒会一并交代异常原因。若 Telegram 同时故障，相关信息可在 GitHub Actions 日志和 `state.json` 中查看。

## 本地测试

```bash
python -m unittest discover -s tests -v
python -m radar check
python -m radar check --provider hetzner
python -m radar check --baseline-config path/to/previous/radar.toml
```

单元测试覆盖三家厂商响应示例、分页和金额转换、筛选、库存事件、消息重试及本地 Git 测试仓库的状态分支。Hetzner 和 OVHcloud 的公开数据源已用于联网验证。Scaleway 的授权采集、真实 Telegram 送达和远程状态分支更新可用上述 Actions 模式继续验收。
