import argparse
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
from .http import RequestFailed
from .model import AVAILABLE, PROVIDERS, load_config
from .state import DELIVERY_LIMIT, StateBranch, now_utc, provider_failed, should_save, trim_history, update_inventory
from .telegram import Telegram, batches, telegram_request


def collect(config, only=None):
    filters, zones, subsidiary = config
    jobs = {
        "hetzner": (providers.hetzner, filters.currency),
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
    matched = sum(offer.stock in AVAILABLE and filters.matches(offer) for offer in offers.values())
    print(f"{name}：已解析 {len(offers)} 项，可订购 {available} 项，符合条件且可订购 {matched} 项", flush=True)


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


def check(config, provider):
    all_ok = True
    for name, offers, error in collect(config, provider):
        report(name, offers, error, config[0])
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
    args = parser.parse_args()
    if args.provider and args.command != "check":
        parser.error("--provider 只能与 check 一起使用")
    try:
        if args.command == "test-telegram":
            Telegram().send("【测试通知】Baremetal Radar 的 Telegram 通道已连通。")
            print("Telegram 已确认测试通知。")
            return 0
        if args.command == "chat-id":
            return chat_ids()
        config = load_config(args.config)
        return check(config, args.provider) if args.command == "check" else run_monitor(config)
    except (RequestFailed, RuntimeError) as error:
        print(str(error), file=sys.stderr)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, SubprocessError):
        print("运行失败，请检查配置文件、Git state 分支或 API 响应格式。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
