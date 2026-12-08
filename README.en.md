# baremetal-radar

[简体中文](README.md)

Baremetal Radar tracks European dedicated server offers from Hetzner, Scaleway, and OVHcloud. It filters offers by hardware, location, and total cost, then sends Chinese-language Telegram alerts when matching offers become orderable, return to stock, or drop in monthly price. Run a check locally or schedule monitoring with GitHub Actions.

## Quick start

Use Python 3.11 or later. Everything runs on the Python standard library. You can check the Hetzner Server Auction without credentials.

```bash
git clone https://github.com/EthanH3514/baremetal-radar.git
cd baremetal-radar
python -m radar check --provider hetzner
```

`check` prints a read-only report in Chinese with stock counts, filter results, and offers that came close to matching. Use `--provider hetzner_standard` to check EX63 and AX102, or `--provider ovhcloud` to check OVHcloud. To check all sources with `python -m radar check`, set `SCALEWAY_SECRET_KEY` in your environment.

## Default filters

Edit [radar.toml](radar.toml) to set your hardware, location, and budget requirements.

- At least **64 GiB RAM** and **1,000 Mbps** of included public bandwidth.
- At least **1,920 GB** of estimated RAID 0 capacity across two or more NVMe drives. Two 960 GB drives meet the requirement. Set `nvme_raid0 = false` to filter by total raw NVMe capacity.
- A minimum contract term of **one month or less**. Budgets use standard monthly prices in **EUR before tax**. The first three months cost three times the monthly price plus the one-time setup fee. Prices in other currencies stay in their original currency.

CPU tiers use PassMark single-thread scores and overall CPU Mark. Each CPU uses the budget for the highest tier whose two minimum scores it meets. Adjust the scores under `[filter.cpu_thresholds]` and the price caps under `[filter.budgets]`. The check report flags unrecognized CPUs and missing quote fields.

| CPU tier | Min. single-thread score | Min. CPU Mark | Max. monthly price | Max. setup fee | Max. first three months |
| --- | ---: | ---: | ---: | ---: | ---: |
| `modern` | 3,500 | 26,000 | €250 | €250 | €950 |
| `value` | 2,500 | 17,000 | €180 | €180 | €675 |
| `legacy` | 2,301 | 10,756 | €100 | €100 | €375 |

Baremetal Radar uses pre-tax prices when providers supply them. For tax-inclusive OVHcloud quotes, it can calculate the pre-tax amount using the catalog rate for the same storefront and currency. Telegram alerts identify prices converted this way. Check the provider's checkout page for the final price.

The default `region_priority` covers recognized European locations. Germany comes first, followed by its neighbors, including France and the Netherlands, then other European locations. Use `datacenters` to narrow the check to specific sites. Set `region_priority = []` to remove the region filter.

### Provider coverage and stock

| Provider | Coverage and settings |
| --- | --- |
| Hetzner | Server Auction and standard EX63 and AX102 models. A location shown as selectable on the standard product pages appears in the check report as unconfirmed stock. Alerts require an orderable stock status. |
| Scaleway | Elastic Metal monthly offers across six zones in France, the Netherlands, and Poland. Choose among them with `[scaleway].zones`. |
| OVHcloud | Prices use the French storefront (`FR`) by default. Use `subsidiary` for a single storefront or `subsidiaries = ["FR", "DE", "NL"]` for multiple storefronts under `[ovhcloud]`. `region_priority` controls which physical datacenters are included. Offers marked orderable can have a delivery wait. |

## GitHub Actions and Telegram

1. Set `BAREMETAL_RADAR_SCHEDULE` to `paused` under **Settings → Secrets and variables → Actions → Variables** while you set up monitoring. Then enable workflows in the repository's **Actions** tab. Manual runs stay available while the schedule is paused. [GitHub Actions variables](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/use-variables)
2. Create a bot by sending `/newbot` to `@BotFather`. Open the new bot's chat and send `/start`. For a group, add the bot and send `/start@your_bot_username`. For a channel, make the bot an administrator with permission to post, then publish a channel message. [Telegram bot setup](https://core.telegram.org/bots/tutorial#obtain-your-bot-token)
3. Run `python -m radar chat-id` from the repository root. The prompt hides the bot token as you type it. Copy the numeric chat ID, including any minus sign. The lookup works with bots that have no active webhook. [Telegram getUpdates](https://core.telegram.org/bots/api#getupdates)
4. Add the following repository secrets under **Settings → Secrets and variables → Actions → Secrets**. [GitHub Actions secrets](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/use-secrets#creating-secrets-for-a-repository)

   | Secret | Value |
   | --- | --- |
   | `TELEGRAM_BOT_TOKEN` | The token from `@BotFather` |
   | `TELEGRAM_CHAT_ID` | The numeric chat, group, or channel ID |
   | `SCALEWAY_SECRET_KEY` | The Secret Key of a Scaleway IAM application with `ElasticMetalReadOnly` on the target project. [Create an IAM application](https://www.scaleway.com/en/docs/iam/principals/create-application/) · [Scaleway permissions](https://www.scaleway.com/en/docs/iam/policies-permissions/permission-sets/#elastic-metal) · [Create an API key](https://www.scaleway.com/en/docs/iam/credentials/create-api-keys/) |

5. Open **Actions → Baremetal Radar → Run workflow**, choose the default branch, and run the modes in this order.

   | Mode | What it does |
   | --- | --- |
   | `telegram-test` | Sends a test message to verify the bot and chat ID. |
   | `check` | Runs the unit tests and prints a read-only report from the provider APIs. |
   | `telegram-check` | Starts a read-only inventory check on demand and sends the report to the configured Telegram chat. |
   | `telegram-status` | Creates and pins a latest inventory card, or refreshes the existing card on demand. |
   | `monitor` | Updates the `state` branch and sends alerts. The first successful poll for each source can alert on offers that already match. |

Once you've verified the setup, delete `BAREMETAL_RADAR_SCHEDULE` to start scheduled monitoring every five minutes on the default branch. Set it back to `paused` to pause the schedule again. [GitHub schedule behavior](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)

### Check stock on demand

To see the last scan whenever you open Telegram, run `telegram-status` once from **Actions → Baremetal Radar → Run workflow**. The bot pins an inventory card with the scan time and edits that message after subsequent scans. Give the bot permission to pin messages when using this feature in a group or channel. [Telegram pinned messages](https://core.telegram.org/bots/api#pinchatmessage)

Send `/check` in the configured Telegram chat. In a group, use `/check@YourBotUsername`. The next inventory run reads the command and reports the number of matches per provider and up to three offers, ordered by preferred location and monthly price. You get a reply even when inventory stays the same.

Telegram commands wait for the next monitoring run. To request a check directly, choose `telegram-check` from **Actions → Baremetal Radar → Run workflow**. Use a dedicated bot with its webhook unset so the monitor can poll for commands. [Telegram getUpdates](https://core.telegram.org/bots/api#getupdates)

## Data and privacy

The monitor creates a `state` branch with `state.json` for inventory, recent price and stock changes, provider health, and notification records. In a public repository, the `state` branch is public and any signed-in GitHub user can view the Actions logs. Use a private repository to keep the monitoring data private and store credentials in Actions secrets. [GitHub Actions logs](https://docs.github.com/en/actions/how-tos/monitor-workflows/use-workflow-run-logs)

If branch rules apply to `state`, allow the monitor to create the branch and update it with `--force-with-lease`. [GitHub branch protection](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/about-protected-branches#allow-force-pushes)

The monitor retries failed Telegram deliveries in later runs. If a provider check fails three times in a row, it sends an alert and keeps the last successful inventory snapshot.

Provider requests are read-only. Alerts link to the provider's site, where you can verify the final price and place an order.

## Local tests

The local tests require Python and Git.

```bash
python -m unittest discover -s tests -v
```

The project code uses the MIT license. Provider offers and third-party benchmark data are subject to their respective terms. [MIT license](LICENSE) · [PassMark data terms](https://www.passmark.com/services/market-analysis.php)
