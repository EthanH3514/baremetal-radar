from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
import re
import tomllib

from .cpu import CPU_TIERS, classify_cpu, lookup_cpu, normalize_cpu


AVAILABLE = {"available", "low", "orderable"}
UNCONFIRMED = {"unknown", "selectable"}
PROVIDERS = {"hetzner": "Hetzner 拍卖", "hetzner_standard": "Hetzner 标准机型",
             "scaleway": "Scaleway", "ovhcloud": "OVHcloud"}
TIER_NAMES = {"modern": "高性能", "value": "均衡性能", "legacy": "基础性能"}
REGIONS = {
    "de": "德国", "fr": "法国", "nl": "荷兰", "de_neighbors": "其他德国邻国", "europe": "欧洲其他地区",
    "tokyo": "东京", "singapore": "新加坡", "hong_kong": "香港",
}
REGION_PREFIXES = {
    "de": ("de-", "fsn", "nbg", "fra", "lim"),
    "fr": ("fr-", "gra", "rbx", "sbg", "eu-west-par", "par"),
    "nl": ("nl-", "ams"),
    "de_neighbors": ("pl-", "waw", "at-", "be-", "ch-", "cz-", "dk-", "lu-"),
    "europe": ("fi-", "hel", "gb-", "uk-", "lon", "eri", "it-", "mil", "eu-south-mil",
               "es-", "pt-", "se-", "no-", "ie-", "gr-"),
    "tokyo": ("tyo", "nrt", "jp-tyo", "ap-northeast-tyo", "tokyo"),
    "singapore": ("sgp", "sg-", "ap-southeast-sgp", "singapore"),
    "hong_kong": ("hkg", "hk-", "ap-east-hkg", "hong-kong"),
}
STOCK_TEXT = {
    "available": "有库存", "low": "少量库存", "orderable": "可订购，需等待交付",
    "selectable": "页面可选，库存待确认", "unavailable": "缺货",
    "coming_soon": "即将上架", "unknown": "库存待确认",
}


def datacenter_region(datacenter: str) -> str | None:
    code = datacenter.casefold().replace("_", "-")
    return next((region for region, sites in REGION_PREFIXES.items() if code == region or code.startswith(sites)), None)


@dataclass(frozen=True)
class Offer:
    id: str
    model: str
    cpu: str
    ram_gib: int | None
    nvme_gb: int | None
    monthly_cents: int | None
    currency: str | None
    setup_cents: int | None
    contract: str | None
    datacenter: str
    stock: str
    delivery: str | None
    url: str
    cpu_performance: str | None = None
    tax: str | None = "未税"
    nvme_drives_gb: tuple[int, ...] = ()
    bandwidth_mbps: int | None = None
    min_contract_months: int | None = None
    standard_monthly: bool = True
    source: str | None = None
    market: str | None = None
    nvme_drives_bytes: tuple[int, ...] = ()
    tax_note: str | None = None

    @property
    def nvme_raid0_gb(self) -> int | None:
        scale = 1_000_000_000 if self.nvme_drives_bytes else 1
        capacities = self.nvme_drives_bytes or self.nvme_drives_gb
        drives = sorted((size for size in capacities if size > 0), reverse=True)
        # A stripe set uses the smallest member's capacity on every selected drive.
        return max((count * size // scale for count, size in enumerate(drives[1:], start=2)), default=None)

    @property
    def first_three_months_cents(self) -> int | None:
        if not self.standard_monthly or self.setup_cents is None or self.monthly_cents is None:
            return None
        return 3 * self.monthly_cents + self.setup_cents


def cents(value):
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("invalid monetary value")
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("invalid monetary value") from None
    if not number.is_finite() or not 0 <= number <= 1_000_000:
        raise ValueError("invalid monetary value")
    return int((number * 100).to_integral_value(rounding=ROUND_HALF_UP))


@dataclass(frozen=True)
class TierBudget:
    max_monthly_cents: int
    max_setup_cents: int | None = None
    max_three_months_cents: int | None = None


@dataclass(frozen=True)
class Filters:
    currency: str
    max_monthly_cents: int | None
    min_ram_gib: int
    min_nvme_gb: int
    cpu_contains: tuple[str, ...]
    datacenters: tuple[str, ...]
    nvme_raid0: bool = False
    cpu_models: tuple[str, ...] = ()
    min_bandwidth_mbps: int = 0
    max_contract_months: int | None = None
    min_single_core: int = 0
    min_multi_core: int = 0
    budgets: dict[str, TierBudget] | None = None
    cpu_thresholds: dict[str, tuple[int, int]] | None = None
    region_priority: tuple[tuple[str, ...], ...] = ()
    require_net_price: bool = False

    @property
    def uses_cpu_database(self) -> bool:
        return bool(self.budgets or self.cpu_thresholds or self.min_single_core or self.min_multi_core)

    def cpu_tier(self, profile) -> str | None:
        if profile is None:
            return None
        if self.cpu_thresholds is not None:
            return classify_cpu(profile.single_core, profile.multi_core, self.cpu_thresholds)
        if profile.single_core >= self.min_single_core and profile.multi_core >= self.min_multi_core:
            return profile.tier
        return None

    def priority_for(self, datacenter: str) -> int | None:
        if not self.region_priority:
            return 0
        region = datacenter_region(datacenter)
        # Keep older configs that group all of these neighboring countries under EUROPE.
        tags = {region, "europe"} if region == "de_neighbors" else {region}
        return next((index for index, group in enumerate(self.region_priority) if tags.intersection(group)), None)

    def budget_for(self, tier: str | None) -> TierBudget | None:
        if not self.budgets:
            return None
        if tier is not None:
            return self.budgets[tier]
        # Without a CPU tier, only report costs that exceed every tier's cap.
        budgets = self.budgets.values()
        setup = [budget.max_setup_cents for budget in budgets]
        total = [budget.max_three_months_cents for budget in budgets]
        return TierBudget(max(budget.max_monthly_cents for budget in budgets),
                          max(setup) if None not in setup else None,
                          max(total) if None not in total else None)

    def rejection_reasons(self, offer: Offer) -> tuple[str, ...]:
        reasons = []
        if offer.currency is None:
            reasons.append("currency_unknown")
        elif offer.currency != self.currency:
            reasons.append("currency")
        if self.datacenters and offer.datacenter.casefold() not in self.datacenters:
            reasons.append("datacenter")
        if self.priority_for(offer.datacenter) is None:
            reasons.append("region")
        if self.min_ram_gib and offer.ram_gib is None:
            reasons.append("ram_unknown")
        elif offer.ram_gib is not None and offer.ram_gib < self.min_ram_gib:
            reasons.append("ram")
        storage = offer.nvme_raid0_gb if self.nvme_raid0 else offer.nvme_gb
        if storage is None and (self.min_nvme_gb or self.nvme_raid0):
            unknown = offer.nvme_gb is None or (
                offer.nvme_gb > 0 and not (offer.nvme_drives_gb or offer.nvme_drives_bytes)
            )
            reasons.append("storage_unknown" if unknown else "storage")
        elif storage is not None and storage < self.min_nvme_gb:
            reasons.append("storage")
        if self.min_bandwidth_mbps:
            if offer.bandwidth_mbps is None:
                reasons.append("bandwidth_unknown")
            elif offer.bandwidth_mbps < self.min_bandwidth_mbps:
                reasons.append("bandwidth")
        if self.cpu_contains:
            name = offer.cpu.casefold()
            normalized = normalize_cpu(offer.cpu) if self.uses_cpu_database else name
            if not any(term in name or term in normalized for term in self.cpu_contains):
                reasons.append("cpu_contains")
        if self.cpu_models:
            matcher = matches_cpu_model if self.uses_cpu_database else legacy_cpu_model_match
            if not matcher(offer.cpu, self.cpu_models):
                reasons.append("cpu_model")

        profile = lookup_cpu(offer.cpu) if self.uses_cpu_database else None
        tier = self.cpu_tier(profile)
        if self.uses_cpu_database and profile is None:
            reasons.append("cpu_unknown")
        elif profile and tier is None:
            reasons.append("cpu_performance")
        nonstandard = (self.budgets or self.max_contract_months is not None) and not offer.standard_monthly
        if nonstandard:
            reasons.append("nonstandard_price")
        if self.require_net_price and offer.tax != "未税":
            reasons.append("tax_unknown" if offer.tax is None else "tax")
        if self.max_contract_months is not None:
            if offer.min_contract_months is None:
                reasons.append("contract_unknown")
            elif offer.min_contract_months > self.max_contract_months:
                reasons.append("contract")

        budget = self.budget_for(tier)
        monthly_limit = budget.max_monthly_cents if budget else self.max_monthly_cents
        comparable_price = (offer.currency == self.currency and not nonstandard
                            and (not self.require_net_price or offer.tax == "未税"))
        if offer.monthly_cents is None:
            reasons.append("monthly_unknown")
        elif comparable_price and monthly_limit is not None and offer.monthly_cents > monthly_limit:
            reasons.append(f"monthly_{tier}" if budget and tier else "monthly")
        if budget and (budget.max_setup_cents is not None or budget.max_three_months_cents is not None):
            if offer.setup_cents is None:
                reasons.append("setup_unknown")
            elif comparable_price and budget.max_setup_cents is not None and offer.setup_cents > budget.max_setup_cents:
                reasons.append("setup")
            total = offer.first_three_months_cents
            if (comparable_price and total is not None and budget.max_three_months_cents is not None
                    and total > budget.max_three_months_cents):
                reasons.append("three_months")
        return tuple(reasons)

    def rejection_reason(self, offer: Offer) -> str | None:
        return next(iter(self.rejection_reasons(offer)), None)

    def matches(self, offer: Offer) -> bool:
        return self.rejection_reason(offer) is None


def matches_cpu_model(cpu, models):
    candidate = normalize_cpu(cpu)
    return any(normalize_cpu(model) == candidate for model in models)


def legacy_cpu_model_match(cpu, models):
    candidate = " " + " ".join(re.findall(r"[a-z0-9]+", cpu.casefold())) + " "
    return any(f" {model.casefold().replace('-', ' ')} " in candidate for model in models)


def string_list(value):
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise ValueError("expected an array of non-empty strings")
    return tuple(dict.fromkeys(item.strip().casefold() for item in value))


def nonnegative_int(value, field):
    if type(value) is not int or value < 0:
        raise ValueError(f"{field} must be a non-negative integer")
    return value


def load_budgets(raw):
    if not isinstance(raw, dict) or set(raw) != set(CPU_TIERS):
        raise ValueError("budgets must define modern, value and legacy tiers")
    budgets = {}
    for tier in CPU_TIERS:
        row = raw[tier]
        monthly = cents(row["max_monthly"])
        if monthly is None:
            raise ValueError("each tier requires a monthly budget")
        budgets[tier] = TierBudget(monthly, cents(row.get("max_setup_fee")), cents(row.get("max_first_three_months")))
    return budgets


def load_cpu_thresholds(raw):
    if not isinstance(raw, dict) or set(raw) != set(CPU_TIERS):
        raise ValueError("cpu_thresholds must define modern, value and legacy")
    thresholds = {}
    previous = None
    for tier in CPU_TIERS:
        row = raw[tier]
        scores = tuple(nonnegative_int(row[field], field) for field in ("single", "multi"))
        if min(scores) == 0 or (previous and any(score >= upper for score, upper in zip(scores, previous))):
            raise ValueError("CPU thresholds must strictly increase on both scales from legacy to modern")
        thresholds[tier] = previous = scores
    return thresholds


def load_region_priority(raw):
    if not isinstance(raw, list):
        raise ValueError("region_priority must be an array of region groups")
    groups = tuple(string_list(group) for group in raw)
    flat = [region for group in groups for region in group]
    if any(not group for group in groups) or len(flat) != len(set(flat)) or not set(flat) <= REGIONS.keys():
        raise ValueError("invalid region priority groups")
    return groups


def load_config(path: Path):
    with path.open("rb") as file:
        raw = tomllib.load(file)
    rules = raw["filter"]
    limits = tuple(nonnegative_int(rules[field], field) for field in ("min_ram_gib", "min_nvme_gb"))
    currency = rules["currency"].upper()
    if len(currency) != 3 or not currency.isascii() or not currency.isalpha():
        raise ValueError("invalid currency")
    budgets = load_budgets(rules["budgets"]) if "budgets" in rules else None
    max_monthly = cents(rules.get("max_monthly"))
    if budgets is not None and max_monthly is not None:
        raise ValueError("configure tier budgets or a single monthly limit, not both")
    if budgets is None and max_monthly is None:
        raise ValueError("configure tier budgets or a maximum monthly cost")
    nvme_raid0 = rules.get("nvme_raid0", False)
    if type(nvme_raid0) is not bool:
        raise ValueError("nvme_raid0 must be a boolean")
    thresholds = load_cpu_thresholds(rules["cpu_thresholds"]) if "cpu_thresholds" in rules else None
    if thresholds and ("min_single_core" in rules or "min_multi_core" in rules):
        raise ValueError("configure cpu_thresholds or a single CPU minimum")
    require_net = rules.get("require_net_price", False)
    if type(require_net) is not bool:
        raise ValueError("require_net_price must be a boolean")
    cpu_models = string_list(rules.get("cpu_models", []))
    if budgets is not None or thresholds or rules.get("min_single_core") or rules.get("min_multi_core"):
        if any(not normalize_cpu(model).strip(" +") for model in cpu_models):
            raise ValueError("cpu_models must contain recognizable model names")
    elif any(not re.fullmatch(r"[a-z0-9]+(?:[ -][a-z0-9]+)*", model) for model in cpu_models):
        raise ValueError("cpu_models must contain model names with spaces or hyphens between tokens")
    max_contract = rules.get("max_contract_months")
    if max_contract is not None:
        max_contract = nonnegative_int(max_contract, "max_contract_months")
    filters = Filters(
        currency, max_monthly, *limits,
        string_list(rules.get("cpu_contains", [])), string_list(rules.get("datacenters", [])),
        nvme_raid0=nvme_raid0, cpu_models=cpu_models,
        min_bandwidth_mbps=nonnegative_int(rules.get("min_bandwidth_mbps", 0), "min_bandwidth_mbps"),
        max_contract_months=max_contract,
        min_single_core=nonnegative_int(rules.get("min_single_core", 0), "min_single_core"),
        min_multi_core=nonnegative_int(rules.get("min_multi_core", 0), "min_multi_core"),
        budgets=budgets, cpu_thresholds=thresholds,
        region_priority=load_region_priority(rules.get("region_priority", [])), require_net_price=require_net,
    )
    zones = string_list(raw["scaleway"]["zones"])
    supported_zones = {"fr-par-1", "fr-par-2", "nl-ams-1", "nl-ams-2", "pl-waw-2", "pl-waw-3"}
    ovh = raw["ovhcloud"]
    if "subsidiaries" in ovh:
        if "subsidiary" in ovh:
            raise ValueError("configure subsidiary or subsidiaries")
        subsidiary = tuple(code.upper() for code in string_list(ovh["subsidiaries"]))
        markets = subsidiary
    else:
        subsidiary = ovh["subsidiary"].strip().upper()
        markets = (subsidiary,)
    if not zones or not set(zones) <= supported_zones:
        raise ValueError("invalid Scaleway zones")
    if not markets or any(not (2 <= len(code) <= 4 and code.isascii() and code.isalpha()) for code in markets):
        raise ValueError("invalid OVHcloud subsidiary")
    return filters, zones, subsidiary
