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
2. 运行 `check`。它先跑单元测试，再调用三家真实接口。每家单独打印解析数量、可订购数量和符合条件数量。零匹配可以是正常结果，采集错误会使任务失败。此模式不发 Telegram，也不更新状态。
3. 运行 `monitor`。在日志中确认采集和通知结果，并在仓库分支选择器里找到 `state`。各厂商第一次成功采集时会为当前符合条件的可订购报价生成通知。Telegram 凭据缺失或格式错误时，监控先保存采集状态和待发送通知，再报告配置错误。修正凭据后，下一次监控会处理仍符合条件的待发送通知。

公开仓库的 `state` 分支也公开。Bot Token、Chat ID 和厂商 Secret 请保存到 GitHub Actions 的仓库 Secrets，由工作流传入对应步骤的环境变量。程序调用厂商接口时只读，所有购买入口都由用户自行打开。

## 筛选和厂商接口范围

`radar.toml` 的当前条件是 **未税月价 ≤ 200 EUR、内存 ≥ 64 GiB、至少两块 NVMe 可组成 ≥ 1,920 GB 的 RAID 0、CPU 性能接近或超过桌面 i5-10400**。安装费单独显示，月价采用源站公布的未税价格，未换算汇率。

设置 `nvme_raid0 = true` 时，`min_nvme_gb` 使用 RAID 0 估算容量。每组容量按最小盘乘以参与盘数计算，并取能组成的最大值。例如两块 960 GB 盘合计 1,920 GB。报价需提供可识别的独立盘容量，厂商预设的 RAID 级别以购买页为准。

`cpu_models` 是已核对的 CPU 型号白名单。以 i5-10400 的 PassMark 单线程和多线程表现为参照，两项均约达到基准的九成即可入围。型号代码忽略大小写，按完整型号匹配。`cpu_contains` 可提供额外的型号子串条件。`datacenters` 留空时涵盖所有已采集机房。各项筛选条件须同时满足。 [PassMark i5-10400 基准](https://www.cpubenchmark.net/cpu.php?id=3737)

| 厂商 | 第一版采集范围和数据限制 |
| --- | --- |
| Hetzner | 采集 Server Auction 拍卖报价。同一硬件配置和机房取当期最低月价，计入源站列出的 IPv4 费用。通知链接包含拍卖编号，交付时间采用厂商公布的通常 1 个工作日内，拍卖无最低合约期。 [Server Auction](https://www.hetzner.com/sb/) · [拍卖 FAQ](https://docs.hetzner.com/robot/general/server-auction-faqs/) · [拍卖合同说明](https://www.hetzner.com/blog/refurbished-servers-how-the-hetzner-server-auction-works/) |
| Scaleway | 采集 Elastic Metal 标准月付报价，默认覆盖 API 列出的六个可用区。显示库存级别、核心数、线程数及源站提供的 CPU 基准信息。一次性费用取 API 的 `fee`，各订单的交付时间可在控制台确认。 [Offers API](https://www.scaleway.com/en/developers/api/elastic-metal/offers) · [库存说明](https://www.scaleway.com/en/docs/elastic-metal/reference-content/elastic-metal-stock-levels/) |
| OVHcloud | 默认法国站 `FR`，覆盖 Eco 报价与 Bare Metal 默认配置。按计划、内存、数据盘、系统盘和机房关联库存与所选站点目录，优先采用匹配的机房报价。若库存接口返回交付等待时间，通知会显示相应时长。GPU 定制配置和结账时的合同选项在此版本范围之外。 [定价目录](https://developers.eu.ovhcloud.com/reference/offers-services/orders/) · [库存 API](https://developers.eu.ovhcloud.com/reference/bare-metal-cloud/dedicated-servers/availability-ordering/) |

符合筛选条件的报价首次出现、补货或月价下降时，Telegram 会收到通知。消息含厂商、型号、CPU 型号和可得的性能数据、内存、NVMe、月价、安装费、合同信息、机房、库存、交付和官网入口。字段缺失时显示「未公开」。厂商评分采用原始口径。GitHub Pages Dashboard 可以在后续版本读取规范化状态。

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
```

单元测试覆盖三家厂商响应示例、分页和金额转换、筛选、库存事件、消息重试及本地 Git 测试仓库的状态分支。Hetzner 和 OVHcloud 的公开数据源已用于联网验证。Scaleway 的授权采集、真实 Telegram 送达和远程状态分支更新可用上述 Actions 模式继续验收。
