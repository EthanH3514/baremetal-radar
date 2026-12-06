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

    def send(self, message):
        payload = {
            "chat_id": self.chat_id, "text": message, "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }
        for attempt in range(3):
            try:
                result = telegram_request(self.token, "sendMessage", payload)
                if not isinstance(result, dict) or type(result.get("message_id")) is not int:
                    raise RequestFailed("Telegram 响应缺少消息 ID")
                return
            except RequestFailed as error:
                delay = error.retry_after if error.retry_after is not None else 2**attempt
                # A 429 explicitly rejects the send. Ambiguous outcomes are retried on the next run.
                if attempt == 2 or error.status != 429 or delay > 8:
                    raise
                time.sleep(delay)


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
