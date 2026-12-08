import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta
from getpass import getpass
from itertools import islice
import os
from pathlib import Path
from subprocess import SubprocessError
import sys
import time

from . import providers
from .cpu import lookup_cpu, normalize_cpu
from .hetzner_regular import hetzner_regular
from .http import RequestFailed
from .model import AVAILABLE, PROVIDERS, REGIONS, STOCK_TEXT, datacenter_region, load_config
from .state import DELIVERY_LIMIT, StateBranch, now_utc, provider_failed, should_save, trim_history, update_inventory
from .telegram import Telegram, batches, money, query_summary, telegram_request


FILTER_TEXT = {
    "region": "地区范围", "datacenter": "指定机房", "currency": "币种", "currency_unknown": "币种待确认",
    "ram": "内存", "ram_unknown": "内存待确认", "storage": "NVMe 容量",
    "storage_unknown": "NVMe 规格待确认", "bandwidth": "公网带宽", "bandwidth_unknown": "公网带宽待确认",
    "cpu_unknown": "CPU 待收录", "cpu_performance": "CPU 跑分", "cpu_contains": "CPU 模糊匹配",
    "cpu_model": "CPU 精确匹配", "nonstandard_price": "非常规月价", "tax": "税费口径",
    "tax_unknown": "税费待确认", "contract": "最低合同期", "contract_unknown": "最低合同期待确认",
    "monthly": "月租", "monthly_modern": "高性能档月租", "monthly_value": "均衡档月租",
    "monthly_legacy": "基础档月租", "monthly_unknown": "月租待确认", "setup": "安装费",
    "setup_unknown": "安装费待确认", "three_months": "前三个月成本", "stock_selectable": "页面可选，库存待确认",
}


def collect(config, only=None):
    filters, zones, subsidiary = config
    jobs = {
        "hetzner": (providers.hetzner, filters.currency),
        "hetzner_standard": (hetzner_regular, filters.currency),
        "scaleway": (providers.scaleway, zones, os.environ.get("SCALEWAY_SECRET_KEY", "").strip()),
        "ovhcloud": (providers.ovhcloud, subsidiary),
    }
    if only:
        jobs = {only: jobs[only]}
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = {key: pool.submit(fn, *args) for key, (fn, *args) in jobs.items()}
        for key, future in futures.items():
            try:
                offers = future.result()
            except RequestFailed as error:
                yield key, None, str(error)
            except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
                yield key, None, "厂商返回了无法解析的报价结构"
            else:
                yield key, offers, None


def near_misses(assessed, filters, limit=3):
    candidates = []
    for offer, reasons in assessed:
        if not reasons or set(reasons) & {"region", "datacenter", "currency", "currency_unknown"}:
            continue
        profile = lookup_cpu(offer.cpu)
        tier = filters.cpu_tier(profile)
        budget = filters.budget_for(tier)
        storage = offer.nvme_raid0_gb if filters.nvme_raid0 else offer.nvme_gb
        minimums = {
            "ram": (offer.ram_gib, filters.min_ram_gib),
            "storage": (storage, filters.min_nvme_gb),
            "bandwidth": (offer.bandwidth_mbps, filters.min_bandwidth_mbps),
        }
        maximums = {
            "contract": (offer.min_contract_months, filters.max_contract_months),
            "monthly": (offer.monthly_cents, filters.max_monthly_cents),
        }
        if budget:
            maximums.update({
                f"monthly_{tier}" if tier else "monthly": (offer.monthly_cents, budget.max_monthly_cents),
                "setup": (offer.setup_cents, budget.max_setup_cents),
                "three_months": (offer.first_three_months_cents, budget.max_three_months_cents),
            })
        gap = 0.0
        for reason in reasons:
            if reason in minimums:
                actual, required = minimums[reason]
                actual = actual if actual is not None else 0  # A known single disk cannot form RAID 0.
                gap += (required - actual) / max(required, 1)
            elif reason in maximums:
                actual, cap = maximums[reason]
                gap += (actual - cap) / max(cap, 1)
            elif reason == "cpu_performance":
                floors = filters.cpu_thresholds["legacy"] if filters.cpu_thresholds else (
                    filters.min_single_core, filters.min_multi_core
                )
                gap += max((floor - score) / max(floor, 1)
                           for floor, score in zip(floors, (profile.single_core, profile.multi_core)))
            else:
                gap += 1
        price_rank = offer.monthly_cents if offer.monthly_cents is not None else float("inf")
        rank = (filters.priority_for(offer.datacenter), len(reasons), gap, price_rank, offer.model, offer.datacenter)
        candidates.append((rank, offer, reasons))
    shown = set()
    for _, offer, reasons in sorted(candidates, key=lambda item: item[0]):
        group = (offer.model, offer.cpu, offer.monthly_cents, reasons)
        if group not in shown:
            shown.add(group)
            yield offer, reasons
        if len(shown) == limit:
            break


def report(provider, offers, error, filters):
    name = PROVIDERS[provider]
    if error:
        print(f"{name}：采集失败（{error}）", file=sys.stderr, flush=True)
        return
    offers = {oid: offer for oid, offer in offers.items() if filters.priority_for(offer.datacenter) is not None}
    stocks = Counter(offer.stock for offer in offers.values())
    assessed = [(offer, filters.rejection_reasons(offer)) for offer in offers.values()
                if offer.stock in AVAILABLE or offer.stock == "selectable"]
    matched = [offer for offer, reasons in assessed if offer.stock in AVAILABLE and not reasons]
    totals = "、".join(f"{label} {stocks[code]}" for code, label in STOCK_TEXT.items() if stocks[code])
    print(f"{name}：地区范围内 {len(offers)} 项，符合条件且可订购 {len(matched)} 项（{totals or '无报价'}）",
          flush=True)
    vat_adjusted = sum(offer.tax_note is not None for offer in offers.values())
    if vat_adjusted:
        print(f"{name}：{vat_adjusted} 项报价按官网目录税率换算为未税金额", flush=True)
    screened = Counter(reason for _, reasons in assessed for reason in reasons)
    if assessed:
        totals = "、".join(f"{FILTER_TEXT[reason]}={count}" for reason, count in screened.most_common())
        print(f"{name}：筛选诊断 {len(assessed)} 项（可订购或页面可选，单项可同时触发多个条件）"
              f"，{totals or '均满足配置条件'}", flush=True)
    by_region = Counter(datacenter_region(offer.datacenter) for offer in matched)
    if by_region:
        print(f"{name} 符合条件地区：" + "、".join(
            f"{label}×{by_region[region]}" for region, label in REGIONS.items() if by_region[region]
        ) + (f"、其他×{by_region[None]}" if by_region[None] else ""), flush=True)
    if provider == "ovhcloud" and matched:
        models = Counter(offer.model for offer in matched)
        print(f"{name} 符合条件型号：" + "、".join(f"{model}×{count}" for model, count in sorted(models.items())),
              flush=True)
    unverified = sum(offer.stock == "selectable" and not reasons for offer, reasons in assessed)
    unverified += sum(offer.stock == "unknown" and filters.matches(offer) for offer in offers.values())
    if unverified:
        print(f"{name}：{unverified} 项符合筛选条件，库存待确认", flush=True)
    candidates = ((offer, (*reasons, "stock_selectable") if offer.stock == "selectable" else reasons)
                  for offer, reasons in assessed)
    for offer, reasons in near_misses(candidates, filters):
        profile = lookup_cpu(offer.cpu)
        cpu = profile.model if profile else offer.cpu
        storage = offer.nvme_raid0_gb if filters.nvme_raid0 else offer.nvme_gb
        ram = f"{offer.ram_gib} GiB" if offer.ram_gib is not None else "内存待确认"
        disk = f"{'RAID 0' if filters.nvme_raid0 else 'NVMe'} {storage} GB" if storage is not None else "容量未确认"
        if storage is None and "storage" in reasons:
            disk = f"NVMe {offer.nvme_gb} GB，无法组成 RAID 0"
        bandwidth = f"{offer.bandwidth_mbps} Mbps" if offer.bandwidth_mbps is not None else "带宽待确认"
        term = f"最低 {offer.min_contract_months} 个月" if offer.min_contract_months is not None else "合同期待确认"
        labels = "、".join(FILTER_TEXT[reason] for reason in reasons)
        tax = " · ".join(filter(None, (offer.tax or "税费待确认", offer.tax_note)))
        print(f"{name} 接近达标 {offer.model} · {offer.datacenter} · {cpu}："
              f"{money(offer.monthly_cents, offer.currency)}/月（{tax}），"
              f"安装费 {money(offer.setup_cents, offer.currency)}，"
              f"前三个月 {money(offer.first_three_months_cents, offer.currency)}，"
              f"{ram} · {disk} · {bandwidth} · {term}，{STOCK_TEXT.get(offer.stock, offer.stock)}，"
              f"差距（{labels}）", flush=True)
    if filters.uses_cpu_database:
        unknown = Counter(normalize_cpu(offer.cpu) or "未知型号" for offer in offers.values() if lookup_cpu(offer.cpu) is None)
        if unknown:
            models = "、".join(f"{model}×{count}" for model, count in sorted(unknown.items()))
            print(f"{name}：CPU 性能库未收录 {len(unknown)} 种，共 {sum(unknown.values())} 项（{models}）", flush=True)


def compare_filters(offers, before, after):
    available = {oid: offer for oid, offer in offers.items() if offer.stock in AVAILABLE}
    previous = {oid for oid, offer in available.items() if before.matches(offer)}
    reasons = {oid: after.rejection_reason(offer) for oid, offer in available.items()}
    current = {oid for oid, reason in reasons.items() if reason is None}
    removed = previous - current
    return {
        "before": len(previous), "after": len(current), "kept": len(previous & current),
        "added": len(current - previous), "removed": len(removed),
        "removed_reasons": dict(sorted(Counter(reasons[oid] for oid in removed).items())),
    }


def record_telegram_retry(store, state, error):
    if error.retry_after:
        state["telegram_retry_at"] = (
            datetime.fromisoformat(now_utc()) + timedelta(seconds=error.retry_after)
        ).isoformat()
        store.save(state)


def deliver(store, state, telegram):
    retry_at = state["telegram_retry_at"]
    for index, (keys, text) in enumerate(islice(batches(state), 10)):
        if index == 0 and retry_at and retry_at > now_utc():
            print(f"Telegram 限流，最早重试时间 {retry_at}", file=sys.stderr)
            return False
        if index:
            time.sleep(1.1)
        try:
            telegram.send(text)
        except RequestFailed as error:
            record_telegram_retry(store, state, error)
            print(f"Telegram 发送失败（{error}），待发送通知已保留。", file=sys.stderr)
            return False
        timestamp = now_utc()
        for key in keys:
            notice = state["pending"].pop(key)
            state["sent"].append({"at": timestamp, "id": notice["id"], "provider": notice["provider"],
                                  "kind": notice["kind"], "offer": notice.get("offer")})
        state["sent"] = state["sent"][-DELIVERY_LIMIT:]
        state["telegram_retry_at"] = None
        store.save(state)
        print(f"Telegram 已确认发送 {len(keys)} 条事件。", flush=True)
    if state["pending"]:
        print(f"待发送事件 {len(state['pending'])} 条，将在后续监控中处理。", flush=True)
    return True


def reply_to_checks(store, state, telegram, results, filters):
    retry_at = state["telegram_retry_at"]
    if retry_at and retry_at > now_utc():
        return True
    try:
        offset, commands = telegram.check_requests()
    except RequestFailed as error:
        print(f"读取 Telegram 查询命令失败（{error}）。", file=sys.stderr)
        return True
    if offset is None:
        return True
    answered = state.get("telegram_query_ids", [])
    if set(commands).difference(answered):
        try:
            telegram.send(query_summary(results, filters))
        except RequestFailed as error:
            record_telegram_retry(store, state, error)
            print(f"Telegram 查询回复失败（{error}），命令留待后续处理。", file=sys.stderr)
            return False
        state["telegram_query_ids"] = list(dict.fromkeys(answered + commands))[-100:]
        store.save(state)
        print("Telegram 已确认发送库存查询结果。", flush=True)
    try:
        telegram.acknowledge(offset)
    except RequestFailed as error:
        print(f"确认 Telegram 更新失败（{error}），下次会重新确认。", file=sys.stderr)
    return True


def run_monitor(config, *, poll_telegram=False):
    store = StateBranch()
    state = store.load()
    previous = deepcopy(state)
    filters = config[0]
    timestamp = now_utc()
    all_ok = True
    results = []
    for provider, offers, error in collect(config):
        results.append((provider, offers, error))
        report(provider, offers, error, filters)
        timestamp = now_utc()
        if error:
            provider_failed(state, provider, error, timestamp)
            all_ok = False
        else:
            update_inventory(state, provider, offers, filters, timestamp)
    trim_history(state, timestamp)
    if state["telegram_retry_at"] and state["telegram_retry_at"] <= timestamp:
        state["telegram_retry_at"] = None
    if should_save(previous, state, timestamp):
        store.save(state)
    telegram = Telegram()
    notifications_ok = deliver(store, state, telegram)
    if poll_telegram and notifications_ok:
        notifications_ok = reply_to_checks(store, state, telegram, results, filters)
    if notifications_ok and (message_id := state.get("telegram_status_message_id")):
        try:
            telegram.edit(message_id, query_summary(results, filters, checked_at=timestamp))
        except RequestFailed as error:
            print(f"Telegram 库存卡片更新失败（{error}）。", file=sys.stderr)
    return 0 if all_ok and notifications_ok else 1


def telegram_check(config):
    telegram = Telegram()
    results = list(collect(config))
    for provider, offers, error in results:
        report(provider, offers, error, config[0])
    telegram.send(query_summary(results, config[0]))
    print("Telegram 已确认发送库存查询结果。", flush=True)
    return int(any(error for _, _, error in results))


def telegram_status(config):
    store = StateBranch()
    state = store.load()
    telegram = Telegram()
    results = list(collect(config))
    summary = query_summary(results, config[0], checked_at=now_utc())
    message_id = state.get("telegram_status_message_id")
    if message_id is not None:
        try:
            telegram.edit(message_id, summary)
        except RequestFailed as error:
            if error.status != 400:
                raise
            message_id = None
    if message_id is None:
        message_id = telegram.send(summary)
        state["telegram_status_message_id"] = message_id
        store.save(state)
    telegram.pin(message_id)
    print("Telegram 已确认置顶最近库存卡片。", flush=True)
    return int(any(error for _, _, error in results))


def check(config, provider, baseline=None):
    all_ok = True
    for name, offers, error in collect(config, provider):
        report(name, offers, error, config[0])
        if baseline is not None and offers is not None:
            change = compare_filters(offers, baseline, config[0])
            print(f"规则对比 {name}：旧 {change['before']}，新 {change['after']}，"
                  f"保留 {change['kept']}，新增 {change['added']}，移除 {change['removed']}", flush=True)
            if change["removed_reasons"]:
                counts = "、".join(f"{reason}={count}" for reason, count in change["removed_reasons"].items())
                print(f"移除原因 {name}：{counts}", flush=True)
        all_ok = all_ok and error is None
    return 0 if all_ok else 1


def chat_ids():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip() or getpass("Telegram Bot Token: ").strip()
    updates = telegram_request(token, "getUpdates", {"allowed_updates": ["message", "channel_post", "my_chat_member"]})
    ids = set()
    for item in updates:
        for key in ("message", "channel_post", "my_chat_member"):
            chat = item.get(key, {}).get("chat", {})
            if type(chat.get("id")) is int:
                ids.add(chat["id"])
    for chat_id in sorted(ids):
        print(chat_id)
    if not ids:
        print("暂无 Chat ID。给 Bot 发送 /start 后重试。", file=sys.stderr)
    return 0 if ids else 1


def main():
    parser = argparse.ArgumentParser(description="Baremetal Radar")
    parser.add_argument("command", choices=("run", "check", "telegram-check", "telegram-status", "test-telegram", "chat-id"))
    parser.add_argument("--config", type=Path, default=Path("radar.toml"))
    parser.add_argument("--provider", choices=PROVIDERS)
    parser.add_argument("--baseline-config", type=Path)
    parser.add_argument("--poll-telegram", action="store_true", help="read /check messages during an inventory run")
    args = parser.parse_args()
    if (args.provider or args.baseline_config) and args.command != "check":
        parser.error("--provider 和 --baseline-config 只能与 check 一起使用")
    if args.poll_telegram and args.command != "run":
        parser.error("--poll-telegram 只能与 run 一起使用")
    try:
        if args.command == "test-telegram":
            Telegram().send("✅ <b>Telegram 已连通</b>\nBaremetal Radar 会在库存或价格有符合条件的变化时通知你。")
            print("Telegram 已确认测试通知。")
            return 0
        if args.command == "chat-id":
            return chat_ids()
        config = load_config(args.config)
        if args.command == "check":
            baseline = load_config(args.baseline_config)[0] if args.baseline_config else None
            return check(config, args.provider, baseline)
        if args.command == "telegram-check":
            return telegram_check(config)
        if args.command == "telegram-status":
            return telegram_status(config)
        return run_monitor(config, poll_telegram=args.poll_telegram)
    except (RequestFailed, RuntimeError) as error:
        print(str(error), file=sys.stderr)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, SubprocessError):
        print("运行失败，请检查配置文件、Git state 分支或 API 响应格式。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
