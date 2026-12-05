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
from .model import AVAILABLE, PROVIDERS, load_config
from .state import DELIVERY_LIMIT, StateBranch, now_utc, provider_failed, should_save, trim_history, update_inventory
from .telegram import Telegram, batches, money, telegram_request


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


def report(provider, offers, error, filters):
    name = PROVIDERS[provider]
    if error:
        print(f"{name}：采集失败（{error}）", file=sys.stderr, flush=True)
        return
    available = sum(offer.stock in AVAILABLE for offer in offers.values())
    matched = [offer for offer in offers.values() if offer.stock in AVAILABLE and filters.matches(offer)]
    print(f"{name}：已解析 {len(offers)} 项，可订购 {available} 项，符合条件且可订购 {len(matched)} 项", flush=True)
    if provider == "ovhcloud" and matched:
        models = Counter(offer.model for offer in matched)
        print(f"{name} 符合条件型号：" + "、".join(f"{model}×{count}" for model, count in sorted(models.items())),
              flush=True)
    unverified = sum(offer.stock == "unknown" and filters.matches(offer) for offer in offers.values())
    if unverified:
        print(f"{name}：{unverified} 项符合筛选条件，库存待确认", flush=True)
    if provider == "hetzner_standard":
        first_quotes = {}
        for offer in sorted(offers.values(), key=lambda row: (row.monthly_cents, row.datacenter)):
            first_quotes.setdefault(offer.model, offer)
        for offer in first_quotes.values():
            profile = lookup_cpu(offer.cpu)
            reason = filters.rejection_reason(offer) or "eligible"
            print(f"标准报价 {offer.model} · {offer.datacenter}：{money(offer.monthly_cents, offer.currency)}/月，"
                  f"安装费 {money(offer.setup_cents, offer.currency)}，"
                  f"CPU {profile.model if profile else offer.cpu}，筛选={reason}，库存={offer.stock}", flush=True)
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
            if error.retry_after:
                state["telegram_retry_at"] = (
                    datetime.fromisoformat(now_utc()) + timedelta(seconds=error.retry_after)
                ).isoformat()
                store.save(state)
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


def run_monitor(config):
    store = StateBranch()
    state = store.load()
    previous = deepcopy(state)
    filters = config[0]
    timestamp = now_utc()
    all_ok = True
    for provider, offers, error in collect(config):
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
    notifications_ok = deliver(store, state, Telegram())
    return 0 if all_ok and notifications_ok else 1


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
    parser.add_argument("command", choices=("run", "check", "test-telegram", "chat-id"))
    parser.add_argument("--config", type=Path, default=Path("radar.toml"))
    parser.add_argument("--provider", choices=PROVIDERS)
    parser.add_argument("--baseline-config", type=Path)
    args = parser.parse_args()
    if (args.provider or args.baseline_config) and args.command != "check":
        parser.error("--provider 和 --baseline-config 只能与 check 一起使用")
    try:
        if args.command == "test-telegram":
            Telegram().send("【测试通知】Baremetal Radar 的 Telegram 通道已连通。")
            print("Telegram 已确认测试通知。")
            return 0
        if args.command == "chat-id":
            return chat_ids()
        config = load_config(args.config)
        if args.command == "check":
            baseline = load_config(args.baseline_config)[0] if args.baseline_config else None
            return check(config, args.provider, baseline)
        return run_monitor(config)
    except (RequestFailed, RuntimeError) as error:
        print(str(error), file=sys.stderr)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, SubprocessError):
        print("运行失败，请检查配置文件、Git state 分支或 API 响应格式。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
