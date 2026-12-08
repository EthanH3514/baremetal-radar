from datetime import datetime, timezone
from html import escape, unescape
import os
import re
import time
from urllib.parse import urlsplit

from .http import RequestFailed, json_request
from .model import AVAILABLE, PROVIDERS, REGIONS, STOCK_TEXT, TIER_NAMES


OFFER_EVENTS = {"initial": "首次扫描", "new": "新增符合条件", "restock": "补货", "cheaper": "价格下降"}
STOCK_MARKERS = {"available": "🟢", "low": "🟡", "orderable": "🕒"}
MESSAGE_LIMIT = 3800
HTML_BYTES_LIMIT = 32768
FIELD_LIMIT = 200
BATCH_SEPARATOR = "\n\n──────────\n\n"
QUERY_LIMIT = 3
UPDATE_TYPES = ("message", "channel_post")


def telegram_request(token, method, payload):
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise RequestFailed("TELEGRAM_BOT_TOKEN 缺失或格式不正确")
    response = json_request(f"https://api.telegram.org/bot{token}/{method}", body=payload)
    if not isinstance(response, dict) or response.get("ok") is not True or "result" not in response:
        raise RequestFailed("Telegram 未确认请求成功")
    return response["result"]


class Telegram:
    def __init__(self):
        self.token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        self.chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", self.token):
            raise RequestFailed("请配置有效的 TELEGRAM_BOT_TOKEN")
        if not re.fullmatch(r"-?[0-9]+", self.chat_id) or int(self.chat_id) == 0:
            raise RequestFailed("请配置数字格式的 TELEGRAM_CHAT_ID")

    def _message_payload(self, message):
        return {
            "chat_id": self.chat_id, "text": message, "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }

    def send(self, message):
        payload = self._message_payload(message)
        for attempt in range(3):
            try:
                result = telegram_request(self.token, "sendMessage", payload)
                message_id = result.get("message_id") if isinstance(result, dict) else None
                if type(message_id) is not int or message_id <= 0:
                    raise RequestFailed("Telegram 响应缺少有效的消息 ID")
                return message_id
            except RequestFailed as error:
                delay = error.retry_after if error.retry_after is not None else 2**attempt
                # A 429 explicitly rejects the send. Ambiguous outcomes are retried on the next run.
                if attempt == 2 or error.status != 429 or delay > 8:
                    raise
                time.sleep(delay)

    def edit(self, message_id, message):
        payload = {**self._message_payload(message), "message_id": message_id}
        result = telegram_request(self.token, "editMessageText", payload)
        edited_id = result.get("message_id") if isinstance(result, dict) else None
        if type(edited_id) is not int or edited_id != message_id:
            raise RequestFailed("Telegram 未确认编辑目标消息")

    def pin(self, message_id):
        result = telegram_request(self.token, "pinChatMessage", {
            "chat_id": self.chat_id, "message_id": message_id, "disable_notification": True,
        })
        if result is not True:
            raise RequestFailed("Telegram 未确认置顶消息")

    def check_requests(self):
        updates = telegram_request(self.token, "getUpdates", {"allowed_updates": list(UPDATE_TYPES), "timeout": 0})
        if not isinstance(updates, list) or any(
            not isinstance(update, dict) or type(update.get("update_id")) is not int or update["update_id"] < 0
            for update in updates
        ):
            raise RequestFailed("Telegram 返回了无法读取的更新")
        if not updates:
            return None, []

        chat_id = int(self.chat_id)
        username = None
        matches = []
        for update in updates:
            message = update.get("message") or update.get("channel_post") or {}
            sender_chat = (message.get("chat") or {}).get("id")
            if type(sender_chat) is not int or sender_chat != chat_id:
                continue
            command = re.fullmatch(r"/check(?:@([a-z0-9_]+))?", (message.get("text") or "").strip(), re.IGNORECASE)
            if command is None:
                continue
            addressed_to = command[1]
            if addressed_to:
                if username is None:
                    bot = telegram_request(self.token, "getMe", {})
                    username = bot.get("username") if isinstance(bot, dict) else None
                    if not isinstance(username, str):
                        raise RequestFailed("Telegram 未返回 Bot 用户名")
                if addressed_to.casefold() != username.casefold():
                    continue
            matches.append(update["update_id"])
        return max(update["update_id"] for update in updates) + 1, matches

    def acknowledge(self, offset):
        telegram_request(self.token, "getUpdates", {
            "offset": offset, "allowed_updates": list(UPDATE_TYPES), "limit": 1, "timeout": 0,
        })


def money(value, currency):
    return f"{value // 100}.{value % 100:02d} {currency or '币种未公开'}" if value is not None else "未公开"


def field_text(value):
    encoded = " ".join(str(value).split()).encode("utf-16-le", errors="replace")
    if len(encoded) > 2 * FIELD_LIMIT:
        text = encoded[:2 * (FIELD_LIMIT - 1)].decode("utf-16-le", errors="ignore") + "…"
    else:
        text = encoded.decode("utf-16-le")
    return escape(text, quote=False)


def storefront_link(url):
    fallback = "官方报价链接暂缺"
    if not isinstance(url, str):
        return fallback
    try:
        parsed = urlsplit(url)
        link = f'<a href="{escape(url)}">查看官方报价 ↗</a>'
        size = len(link.encode("utf-8"))
    except ValueError:
        return fallback
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or any(character.isspace() or ord(character) < 32 for character in url)):
        return fallback
    # Leave room for the rest of a standalone notice under Telegram's raw HTML limit.
    return link if size <= HTML_BYTES_LIMIT // 4 else fallback


def message_size(text):
    visible = unescape(re.sub(r"<[^>]+>", "", text))
    return len(visible.encode("utf-16-le")) // 2


def query_summary(results, filters, *, checked_at=None):
    matches = []
    coverage = []
    successful = 0
    for provider, offers, error in results:
        name = PROVIDERS[provider]
        if error:
            coverage.append(f"{name} · 采集失败")
            continue
        successful += 1
        eligible = [offer for offer in offers.values() if offer.stock in AVAILABLE and filters.matches(offer)]
        coverage.append(f"{name} · {len(eligible)} 项")
        matches.extend((name, offer) for offer in eligible)

    if checked_at is None:
        lines = ["🔎 <b>当前库存查询</b>"]
    else:
        scanned_at = datetime.fromisoformat(checked_at).astimezone(timezone.utc)
        lines = ["🔎 <b>最近库存</b>", f"最近扫描 {scanned_at:%Y-%m-%d %H:%M:%S} UTC"]
    if matches:
        lines.append(f"符合当前筛选且可订购 · <b>{len(matches)} 项</b>")
    elif not successful:
        lines.append("本次厂商采集均未完成，当前库存待确认。")
    elif successful < len(results):
        lines.append("本次成功采集的来源暂无匹配报价，部分来源未能完成采集。")
    else:
        lines.append("当前没有符合筛选条件的可订购报价。")
    lines.extend(("", *coverage))
    matches.sort(key=lambda item: (
        filters.priority_for(item[1].datacenter), item[1].monthly_cents, item[0], item[1].model, item[1].datacenter,
    ))
    for name, offer in matches[:QUERY_LIMIT]:
        lines.extend((
            "", f"<b>{field_text(name)} · {field_text(offer.model)}</b>",
            f"{field_text(money(offer.monthly_cents, offer.currency))}/月 · "
            f"{field_text(offer.datacenter)} · {STOCK_TEXT[offer.stock]}",
            storefront_link(offer.url),
        ))
    if len(matches) > QUERY_LIMIT:
        lines.extend(("", f"按地区优先级和月租展示前 {QUERY_LIMIT} 项。"))
    return "\n".join(lines)


def notification_text(state, notice):
    provider = notice["provider"]
    name = PROVIDERS[provider]
    kind = notice["kind"]
    if kind == "incident":
        return (f"⚠️ <b>监控异常</b> · {name}\n连续 3 次采集失败，已保留最近库存。"
                f"\n原因：{field_text(notice['reason'])}\n{field_text(notice['at'])}")
    if kind == "recovered":
        return (f"✅ <b>监控恢复</b> · {name}\n已恢复采集并更新库存。"
                f"\n此前异常：{field_text(notice['reason'])}\n{field_text(notice['at'])}")

    if state["providers"][provider]["failures"]:
        return None
    offer = state["inventory"][provider][notice["offer"]]
    if offer["stock"] not in AVAILABLE or not offer["eligible"]:
        return None
    currency = offer["currency"]
    price = field_text(money(offer["monthly_cents"], currency))
    if kind == "cheaper":
        price = f"{field_text(money(notice['previous_cents'], currency))} → {price}"
    ram = f"{field_text(offer['ram_gib'])} GiB" if offer["ram_gib"] is not None else "未公开"
    nvme = f"{field_text(offer['nvme_gb'])} GB" if offer["nvme_gb"] is not None else "未公开"
    storage = f"内存 {ram} · NVMe {nvme}"
    if offer.get("nvme_raid0_gb"):
        storage += f" · RAID 0 估算：{field_text(offer['nvme_raid0_gb'])} GB"
    performance = offer['cpu_performance'] or '厂商未公开'
    if profile := offer.get("cpu_profile"):
        tier = TIER_NAMES[profile["tier"]]
        performance = f"{tier} · PassMark 单核 {profile['single_core']} / 多核 {profile['multi_core']}"
    bandwidth = offer.get("bandwidth_mbps")
    bandwidth = f"{field_text(bandwidth)} Mbps" if bandwidth is not None else "未公开"
    total = field_text(money(offer.get("first_three_months_cents"), currency))
    contract = offer.get("min_contract_months")
    terms = f"最低 {contract} 个月" if contract else "无固定最低合约期"
    if contract is None:
        terms = offer['contract'] or '未公开，以结账页为准'
    region = REGIONS.get(offer.get("region"))
    site = f"{region} · {offer['datacenter']}" if region else offer["datacenter"]
    if offer.get("market"):
        site += f" · 销售站 {offer['market']}"
    tax = " · ".join(filter(None, (offer["tax"] or "税费待确认", offer.get("tax_note"))))
    stock = offer["stock"]
    return "\n".join((
        f"{STOCK_MARKERS[stock]} <b>{OFFER_EVENTS[kind]}</b> · {name}",
        f"<b>{field_text(offer['model'])}</b>",
        f"{STOCK_TEXT[stock]} · {field_text(site)}",
        "",
        f"<b>{price}/月</b> · {field_text(tax)}",
        f"安装费：{field_text(money(offer['setup_cents'], currency))} · 前三个月预估：{total}",
        "",
        f"<b>硬件</b> · {field_text(offer['cpu'])}",
        field_text(performance),
        storage,
        f"公网带宽：{bandwidth}",
        "",
        f"<b>订购</b> · {field_text(terms)}",
        f"预计交付：{field_text(offer['delivery'] or '厂商未公开')}",
        storefront_link(offer["url"]),
    ))


def batches(state):
    parts = []
    keys = []
    size = raw_size = 0
    separator_bytes = len(BATCH_SEPARATOR.encode("utf-8"))

    def priority(item):
        notice = item[1]
        if "offer" not in notice:
            return -1, notice["id"]
        row = state["inventory"][notice["provider"]][notice["offer"]]
        rank = row.get("region_priority")
        return rank if rank is not None else 2, notice["id"]

    pending = sorted(state["pending"].items(), key=priority)
    for key, notice in pending:
        text = notification_text(state, notice)
        if text is None:
            continue
        length = message_size(text)
        raw_length = len(text.encode("utf-8"))
        if parts and (size + length + len(BATCH_SEPARATOR) > MESSAGE_LIMIT
                      or raw_size + raw_length + separator_bytes > HTML_BYTES_LIMIT):
            yield keys, BATCH_SEPARATOR.join(parts)
            parts, keys, size, raw_size = [], [], 0, 0
        parts.append(text)
        keys.append(key)
        size += length + (len(BATCH_SEPARATOR) if len(parts) > 1 else 0)
        raw_size += raw_length + (separator_bytes if len(parts) > 1 else 0)
    if parts:
        yield keys, BATCH_SEPARATOR.join(parts)
