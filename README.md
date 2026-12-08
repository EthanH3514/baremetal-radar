# baremetal-radar

[English](README.en.md)

监控 Hetzner、Scaleway 和 OVHcloud 的欧洲独立服务器。符合筛选条件的报价首次出现、补货或降价时，项目通过 Telegram 发送中文通知。可以在本机检查报价，也可以交给 GitHub Actions 定时运行。

## 快速开始

使用 Python 3.11 或以上版本。项目只用 Python 标准库，克隆后即可试用。

```bash
git clone https://github.com/EthanH3514/baremetal-radar.git
cd baremetal-radar
python -m radar check --provider hetzner
```

这个命令会读取 Hetzner 拍卖报价，打印库存状态、入围数量和最接近达标的报价。也可以改用 `--provider hetzner_standard` 查看 EX63 与 AX102，或改用 `--provider ovhcloud` 查看 OVHcloud。完整检查 `python -m radar check` 需要在环境中提供 `SCALEWAY_SECRET_KEY`。`check` 只读取数据。

## 配置筛选条件

在 [radar.toml](radar.toml) 中修改地区、硬件和预算。以下是默认配置。

- **地区**　德国优先，接着是法国、荷兰和其他已识别的德国邻国，随后是欧洲其他已识别地区。`datacenters = []` 表示在这个范围内不限具体机房。
- **硬件**　至少 64 GiB 内存、随报价包含的 1 Gbps 公网带宽，以及至少两块 NVMe 组成的 1,920 GB RAID 0 估算容量。关闭 `nvme_raid0` 后按 NVMe 原始总容量筛选。
- **合同**　最低合同期最多一个月。预算按 EUR 未税常规月租比较，前三个月成本为三个月月租加一次性安装或开通费。

CPU 同时达到该档的 PassMark 单线程分和 CPU Mark 门槛后，使用满足的最高档预算。在 `[filter.cpu_thresholds]` 调整跑分门槛，在 `[filter.budgets]` 调整预算。缺少跑分或关键报价字段的配置会列在诊断里。

| CPU 档位 | 单线程最低 | CPU Mark 最低 | 月租上限 | 安装费上限 | 前三个月上限 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 高性能 `modern` | 3,500 | 26,000 | €250 | €250 | €950 |
| 均衡性能 `value` | 2,500 | 17,000 | €180 | €180 | €675 |
| 基础性能 `legacy` | 2,301 | 10,756 | €100 | €100 | €375 |

厂商提供原始未税价时优先采用。OVHcloud 的含税报价可以在同销售站、同币种的目录税率得到确认时换算为未税价。Telegram 会标注换算项目，实际账单以厂商结账页为准。

### 厂商与库存

| 厂商 | 覆盖范围 |
| --- | --- |
| Hetzner | 采集拍卖库存和价格。EX63、AX102 的官网可选机房会出现在诊断里，页面可选状态本身不触发库存通知。 |
| Scaleway | 采集巴黎、阿姆斯特丹和华沙六个可用区的 Elastic Metal 月付报价，需要只读密钥。 |
| OVHcloud | 使用法国销售站 `FR` 的 EUR 报价，按实际机房匹配 Eco 和 Bare Metal 库存。厂商给出交付等待时间的报价会标为延迟交付。 |

## 用 GitHub Actions 接收 Telegram 通知

在你有写权限的 GitHub 仓库中部署本项目。准备期间，在 **Settings → Secrets and variables → Actions → Variables** 将 `BAREMETAL_RADAR_SCHEDULE` 设为 `paused`，手动模式仍可运行。按提示启用 Actions。

### 创建 Bot

1. 在 Telegram 联系官方 `@BotFather`，发送 `/newbot`，保存返回的 Token。
2. 打开新 Bot 的私聊并发送 `/start`。用于群聊时先邀请 Bot。用于频道时授予 Bot 发布消息的权限，再发一条频道消息。
3. 在本机项目目录运行 `python -m radar chat-id`，按提示输入 Token，复制对应的数字 Chat ID，包括群聊或频道 ID 的负号。[Telegram Bot 创建指南](https://core.telegram.org/bots/tutorial#obtain-your-bot-token) · [获取更新](https://core.telegram.org/bots/api#getupdates)

### 保存凭据并运行

在 **Settings → Secrets and variables → Actions → Secrets** 创建以下仓库 Secrets。[GitHub Secrets 设置](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/use-secrets#creating-secrets-for-a-repository)

| Secret | 使用的值 |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | `@BotFather` 返回的 Bot Token |
| `TELEGRAM_CHAT_ID` | 接收通知的数字 Chat ID |
| `SCALEWAY_SECRET_KEY` | 专用 Scaleway IAM 应用的 Secret Key，目标项目授予 `ElasticMetalReadOnly` |

如需创建 Scaleway 凭据，先建立 IAM 应用并授予只读权限，再生成该应用的 API Key，复制返回的 **Secret Key**。[创建 IAM 应用](https://www.scaleway.com/en/docs/iam/principals/create-application/) · [权限集](https://www.scaleway.com/en/docs/iam/policies-permissions/permission-sets/#elastic-metal) · [生成 API Key](https://www.scaleway.com/en/docs/iam/credentials/create-api-keys/)

打开 **Actions → Baremetal Radar → Run workflow**，选择仓库默认分支，再按顺序运行以下模式。

| 模式 | 用途 |
| --- | --- |
| `telegram-test` | 发送一条测试消息，确认 Bot 可以发到目标会话。 |
| `check` | 运行单元测试并读取三家厂商报价，查看入围数量和未达标原因。 |
| `telegram-check` | 立即提交一次只读库存查询，把结果发到配置好的 Telegram 会话。 |
| `telegram-status` | 创建并置顶「最近库存」卡片，或立即刷新已创建的卡片。 |
| `monitor` | 更新 `state` 分支并发送库存通知。各厂商首次成功采集时，会通知当前入围的可订购报价。 |

验证完成后，删除 `BAREMETAL_RADAR_SCHEDULE` 变量即可启用每五分钟一次的监控。需要暂停时，把它设回 `paused`。GitHub 会在默认分支执行定时工作流。[GitHub 定时工作流](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)

### 主动查询库存

想随时查看上一次结果，在 **Actions → Baremetal Radar → Run workflow** 运行一次 `telegram-status`。Bot 会置顶一张带扫描时间的「最近库存」卡片，后续监控会更新同一条消息。在群聊或频道使用置顶功能时，请给 Bot 相应的权限。[Telegram 置顶消息](https://core.telegram.org/bots/api#pinchatmessage)

在配置好的 Telegram 会话发送 `/check`。在群聊中，可以发送 `/check@你的Bot用户名`。下一次监控任务会读取命令，并用同一轮扫描回复各厂商的入围数量和按地区、月租排序的前三项。库存无变化也会回复。

Telegram 命令随监控任务读取，等待时间取决于 GitHub 调度。需要跳过定时等待时，在 **Actions → Baremetal Radar → Run workflow** 选择 `telegram-check`。请使用专用 Bot，`/check` 轮询需要 Bot 未设置 webhook。[Telegram 获取更新](https://core.telegram.org/bots/api#getupdates)

## 状态、隐私和测试

`state` 分支保存库存、价格变动和通知记录。**公开仓库的 `state` 和 Actions 日志也会公开。** 如果希望运行数据保持私有，请用私有仓库运行监控，并将密钥留在 GitHub Secrets。使用分支规则时，允许监控任务在 `state` 分支创建提交和使用 `--force-with-lease` 更新它。

通知发送失败时会在后续监控中重试。厂商连续三次采集失败后会发出异常提醒，并保留最近一次成功采集的库存。

运行本地测试只需要 Python 和 Git。

```bash
python -m unittest discover -s tests -v
```

项目代码采用 [MIT 许可证](LICENSE)。厂商报价和第三方基准数据适用各自的数据使用条款。[PassMark 数据使用条款](https://www.passmark.com/services/market-analysis.php)
