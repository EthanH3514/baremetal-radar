from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
import subprocess

from .cpu import lookup_cpu
from .model import AVAILABLE, PROVIDERS, UNCONFIRMED, datacenter_region


FAILURE_THRESHOLD = 3
HISTORY_DAYS = 30
HISTORY_LIMIT = 1500
DELIVERY_LIMIT = 500
STATE_REF = "refs/heads/state"


def now_utc():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_state():
    return {
        "version": 1, "providers": {}, "inventory": {}, "prices": [], "events": [],
        "pending": {}, "sent": [], "sequence": 0, "telegram_retry_at": None,
    }


def parse_state(data):
    value = json.loads(data)
    if not isinstance(value, dict) or any(
        key not in value or type(value[key]) is not type(example)
        for key, example in new_state().items() if key != "telegram_retry_at"
    ) or value["version"] != 1 or "telegram_retry_at" not in value:
        raise ValueError("invalid state schema")
    retry_at = value["telegram_retry_at"]
    if retry_at is not None:
        if not isinstance(retry_at, str):
            raise ValueError("invalid Telegram retry time")
        parsed = datetime.fromisoformat(retry_at)
        if parsed.utcoffset() != timedelta(0):
            raise ValueError("invalid Telegram retry time")
        value["telegram_retry_at"] = parsed.isoformat()
    query_ids = value.get("telegram_query_ids", [])
    if not isinstance(query_ids, list) or any(type(update_id) is not int or update_id < 0 for update_id in query_ids):
        raise ValueError("invalid Telegram query IDs")
    status_id = value.get("telegram_status_message_id")
    if status_id is not None and (type(status_id) is not int or status_id <= 0):
        raise ValueError("invalid Telegram status message ID")
    return value


class StateBranch:
    def __init__(self, cwd=None):
        self.cwd = cwd
        self.head = ""
        self.saved = None

    def git(self, *args, data=None, allowed=(0,)):
        process = subprocess.run(
            ["git", *args], cwd=self.cwd, input=data, capture_output=True, timeout=25,
        )
        if process.returncode not in allowed:
            raise RuntimeError(f"state 分支操作失败（git {args[0]}，退出码 {process.returncode}）")
        return process.stdout

    def load(self):
        remote = self.git("ls-remote", "--exit-code", "origin", STATE_REF, allowed=(0, 2))
        if not remote:
            return new_state()
        self.git("fetch", "--no-tags", "--depth=1", "origin", STATE_REF)
        self.head = self.git("rev-parse", "FETCH_HEAD").decode().strip()
        self.saved = self.git("show", f"{self.head}:state.json")
        return parse_state(self.saved)

    def save(self, state):
        snapshot = json.dumps(state, sort_keys=True, ensure_ascii=False, separators=(",", ":")) + "\n"
        data = snapshot.encode("utf-8", errors="backslashreplace")
        if data == self.saved:
            return
        blob = self.git("hash-object", "-w", "--stdin", data=data).strip()
        tree = self.git("mktree", data=b"100644 blob " + blob + b"\tstate.json\n").decode().strip()
        commit = self.git(
            "-c", "user.name=github-actions[bot]", "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
            "commit-tree", tree, "-m", "Update inventory state",
        ).decode().strip()
        # An independent root keeps the branch's reachable Git history bounded.
        self.git("push", f"--force-with-lease={STATE_REF}:{self.head}", "origin", f"{commit}:{STATE_REF}")
        self.head, self.saved = commit, data


def enqueue(state, provider, key, kind, timestamp, **details):
    state["sequence"] += 1
    state["pending"][key] = {
        "id": state["sequence"], "provider": provider, "kind": kind, "at": timestamp, **details,
    }


def provider_failed(state, provider, reason, timestamp):
    health = state["providers"].setdefault(provider, {"failures": 0, "last_success": None})
    failures = health["failures"]
    health.update(last_attempt=timestamp, failures=min(failures + 1, FAILURE_THRESHOLD), error=reason)
    if failures == FAILURE_THRESHOLD - 1:
        key = f"health:{provider}"
        previous = state["pending"].get(key)
        if previous:
            state["pending"][f"{key}:{previous['id']}"] = previous
        enqueue(state, provider, key, "incident", timestamp, reason=reason)


def update_inventory(state, provider, offers, filters, timestamp):
    health = state["providers"].get(provider, {})
    first_success = not health.get("last_success")
    if health.get("failures") == FAILURE_THRESHOLD:
        key = f"health:{provider}"
        pending = state["pending"].get(key)
        reason = pending["reason"] if pending else health["error"]
        enqueue(state, provider, key, "recovered", timestamp, reason=reason)
    old = state["inventory"].get(provider, {})
    current = {}
    for offer_id, offer in sorted(offers.items()):
        priority = filters.priority_for(offer.datacenter)
        if priority is None:
            continue
        row = asdict(offer)
        row["nvme_drives_gb"] = list(offer.nvme_drives_gb)
        row["nvme_drives_bytes"] = list(offer.nvme_drives_bytes)
        row["nvme_raid0_gb"] = offer.nvme_raid0_gb
        row["first_three_months_cents"] = offer.first_three_months_cents
        profile = lookup_cpu(offer.cpu)
        tier = filters.cpu_tier(profile)
        row["cpu_profile"] = {**asdict(profile), "tier": tier} if tier else None
        row["region"] = datacenter_region(offer.datacenter)
        row["region_priority"] = priority
        reasons = filters.rejection_reasons(offer)
        row["filter_rejection"] = next(iter(reasons), None)
        row["eligible"] = not reasons
        previous = old.get(offer_id)
        if previous:
            if row["stock"] in UNCONFIRMED:
                row["last_known_stock"] = previous.get("last_known_stock", previous["stock"])
            if reasons and all(reason.endswith("_unknown") for reason in reasons):
                row["last_known_eligible"] = previous.get("last_known_eligible", previous["eligible"])
            if offer.monthly_cents is None and same_price_basis(previous, row):
                row["last_known_monthly"] = previous.get("last_known_monthly", previous["monthly_cents"])
        current[offer_id] = row
        update_offer(state, provider, previous, row, timestamp, first_success)

    for offer_id in sorted(old.keys() - current.keys()):
        previous = old[offer_id]
        state["pending"].pop(f"{provider}:{offer_id}", None)
        if filters.priority_for(previous["datacenter"]) is None:
            continue
        missing = previous.get("missing_since", timestamp)
        if datetime.fromisoformat(timestamp) - datetime.fromisoformat(missing) < timedelta(days=HISTORY_DAYS):
            current[offer_id] = {**previous, "stock": "unlisted", "missing_since": missing}
            current[offer_id].pop("last_known_stock", None)
        if previous["stock"] != "unlisted":
            state["events"].append({"at": timestamp, "provider": provider, "offer": offer_id,
                                    "from": previous["stock"], "to": "unlisted"})

    state["inventory"][provider] = current
    state["providers"][provider] = {"last_attempt": timestamp, "last_success": timestamp, "failures": 0, "error": None}


def same_price_basis(previous, row):
    return (previous["currency"] == row["currency"] and previous.get("tax") == row.get("tax")
            and previous.get("market") == row.get("market")
            and previous.get("standard_monthly", True) and row.get("standard_monthly", True))


def update_offer(state, provider, previous, row, timestamp, first_success):
    offer_id = row["id"]
    key = f"{provider}:{offer_id}"
    old_stock = previous["stock"] if previous else None
    known_stock = previous.get("last_known_stock", old_stock) if previous else None
    amount_keys = ("monthly_cents", "setup_cents", "currency")
    prices = {field: row[field] for field in amount_keys}
    if row["monthly_cents"] is not None and (previous is None or any(previous[field] != prices[field] for field in amount_keys)):
        state["prices"].append({"at": timestamp, "provider": provider, "offer": offer_id, **prices})
    if old_stock != row["stock"]:
        state["events"].append({"at": timestamp, "provider": provider, "offer": offer_id,
                                "from": old_stock, "to": row["stock"]})

    stock = row["stock"]
    if (stock not in AVAILABLE and stock not in UNCONFIRMED) or (
        not row["eligible"] and not row.get("last_known_eligible")
    ):
        state["pending"].pop(key, None)
        return
    if not row["eligible"] or (stock in UNCONFIRMED and known_stock not in AVAILABLE):
        return

    pending = state["pending"].get(key)
    comparable = previous is not None and same_price_basis(previous, row)
    before = previous.get("last_known_monthly", previous["monthly_cents"]) if comparable else None
    if pending and pending["kind"] != "cheaper":
        return  # The queued notice uses the latest inventory at send time.
    if first_success:
        kind = "initial"
    elif previous is None or not previous.get("last_known_eligible", previous["eligible"]):
        kind = "new"
    elif known_stock not in AVAILABLE:
        kind = "restock" if known_stock in {"unavailable", "unlisted", "coming_soon"} else "new"
    elif before is not None and row["monthly_cents"] < before:
        kind = "cheaper"
    else:
        if pending and (not comparable or row["monthly_cents"] >= pending["previous_cents"]):
            state["pending"].pop(key)
        return
    if kind == "cheaper" and pending:
        before = max(before, pending["previous_cents"])
    enqueue(state, provider, key, kind, timestamp, offer=offer_id, previous_cents=before)


def trim_history(state, timestamp):
    cutoff = (datetime.fromisoformat(timestamp) - timedelta(days=HISTORY_DAYS)).isoformat()
    for key, limit in (("prices", HISTORY_LIMIT), ("events", HISTORY_LIMIT), ("sent", DELIVERY_LIMIT)):
        state[key] = [row for row in state[key] if row["at"] >= cutoff][-limit:]
    previous_health = sorted(
        ((key, notice) for key, notice in state["pending"].items()
         if key.startswith(f"health:{notice['provider']}:")),
        key=lambda item: item[1]["id"],
    )
    for key, _ in previous_health[:-DELIVERY_LIMIT]:
        del state["pending"][key]
    for key, notice in previous_health[-DELIVERY_LIMIT:]:
        if notice["at"] < cutoff:
            del state["pending"][key]


def should_save(previous, current, timestamp):
    if any(previous.get(key) != current[key] for key in current if key != "providers"):
        return True
    for provider in PROVIDERS:
        before = previous["providers"].get(provider, {})
        after = current["providers"].get(provider, {})
        if any(before.get(key) != after.get(key) for key in ("failures", "error")):
            return True
        last = before.get("last_attempt")
        if last and datetime.fromisoformat(timestamp) - datetime.fromisoformat(last) >= timedelta(hours=1):
            return True
    return False
