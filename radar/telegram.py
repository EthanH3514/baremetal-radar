import os
import re
import time

from .http import RequestFailed, json_request
from .model import AVAILABLE, PROVIDERS, REGIONS, STOCK_TEXT, TIER_NAMES


OFFER_EVENTS = {"initial": "首次扫描", "new": "新增符合条件", "restock": "补货", "cheaper": "价格下降"}
MESSAGE_LIMIT = 3800
FIELD_LIMIT = 256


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
        payload = {"chat_id": self.chat_id, "text": message, "link_preview_options": {"is_disabled": True}}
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
    encoded = str(value).encode("utf-16-le", errors="replace")
    if len(encoded) <= 2 * FIELD_LIMIT:
        return encoded.decode("utf-16-le")
    return encoded[:2 * (FIELD_LIMIT - 1)].decode("utf-16-le", errors="ignore") + "…"


def notification_text(state, notice):
    provider = notice["provider"]
    name = PROVIDERS[provider]
    kind = notice["kind"]
    if kind == "incident":
        return f"【监控异常】{name} · {notice['at']}\n连续 3 次采集失败，已保留最近库存。\n原因：{field_text(notice['reason'])}"
    if kind == "recovered":
        return (f"【监控恢复】{name} · {notice['at']}\n"
                f"此前连续至少 3 次采集失败（{field_text(notice['reason'])}）。已恢复采集并更新库存。")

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
    if offer.get("nvme_raid0_gb"):
        nvme += f" · RAID 0 估算：{field_text(offer['nvme_raid0_gb'])} GB"
    performance = offer['cpu_performance'] or '厂商未公开'
    if profile := offer.get("cpu_profile"):
        tier = TIER_NAMES[profile["tier"]]
        performance = f"{tier} · PassMark 单核 {profile['single_core']} / 多核 {profile['multi_core']}"
    bandwidth = offer.get("bandwidth_mbps")
    bandwidth = f"{bandwidth} Mbps" if bandwidth is not None else "未公开"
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
    return "\n".join((
        f"【{OFFER_EVENTS[kind]}】{name} · {field_text(offer['model'])}",
        f"CPU：{field_text(offer['cpu'])} · 性能：{field_text(performance)}",
        f"内存：{ram} · NVMe：{nvme}",
        f"公网带宽：{bandwidth}",
        f"价格：{price}/月（{field_text(tax)}） · 安装费：{field_text(money(offer['setup_cents'], currency))}",
        f"前三个月预估：{total} · 合同期限：{field_text(terms)} · 机房：{field_text(site)}",
        f"库存：{STOCK_TEXT[offer['stock']]} · 预计交付：{field_text(offer['delivery'] or '厂商未公开')}",
        f"官方购买入口：{field_text(offer['url'])}",
    ))


def batches(state):
    parts = []
    keys = []
    size = 0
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
        length = len(text.encode("utf-16-le")) // 2
        if parts and size + length + 2 > MESSAGE_LIMIT:
            yield keys, "\n\n".join(parts)
            parts, keys, size = [], [], 0
        parts.append(text)
        keys.append(key)
        size += length + (2 if len(parts) > 1 else 0)
    if parts:
        yield keys, "\n\n".join(parts)
