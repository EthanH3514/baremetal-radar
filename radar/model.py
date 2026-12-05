from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
import re
import tomllib


AVAILABLE = {"available", "low", "orderable"}
PROVIDERS = {"hetzner": "Hetzner", "scaleway": "Scaleway", "ovhcloud": "OVHcloud"}


@dataclass(frozen=True)
class Offer:
    id: str
    model: str
    cpu: str
    ram_gib: int
    nvme_gb: int
    monthly_cents: int
    currency: str
    setup_cents: int | None
    contract: str | None
    datacenter: str
    stock: str
    delivery: str | None
    url: str
    cpu_performance: str | None = None
    tax: str = "未税"
    nvme_drives_gb: tuple[int, ...] = ()

    @property
    def nvme_raid0_gb(self) -> int | None:
        drives = sorted((size for size in self.nvme_drives_gb if size > 0), reverse=True)
        # A stripe set uses the smallest member's capacity on every selected drive.
        return max((count * size for count, size in enumerate(drives[1:], start=2)), default=None)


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
class Filters:
    currency: str
    max_monthly_cents: int
    min_ram_gib: int
    min_nvme_gb: int
    cpu_contains: tuple[str, ...]
    datacenters: tuple[str, ...]
    nvme_raid0: bool = False
    cpu_models: tuple[str, ...] = ()

    def matches(self, offer):
        storage = offer.nvme_raid0_gb if self.nvme_raid0 else offer.nvme_gb
        return (
            offer.currency == self.currency
            and offer.monthly_cents <= self.max_monthly_cents
            and offer.ram_gib >= self.min_ram_gib
            and storage is not None
            and storage >= self.min_nvme_gb
            and (not self.cpu_contains or any(term in offer.cpu.casefold() for term in self.cpu_contains))
            and (not self.cpu_models or matches_cpu_model(offer.cpu, self.cpu_models))
            and (not self.datacenters or offer.datacenter.casefold() in self.datacenters)
        )


def matches_cpu_model(cpu, models):
    candidate = " " + " ".join(re.findall(r"[a-z0-9]+", cpu.casefold())) + " "
    return any(f" {model.casefold().replace('-', ' ')} " in candidate for model in models)


def string_list(value):
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise ValueError("expected an array of non-empty strings")
    return tuple(dict.fromkeys(item.strip().casefold() for item in value))


def load_config(path: Path):
    with path.open("rb") as file:
        raw = tomllib.load(file)
    rules = raw["filter"]
    limits = (rules["min_ram_gib"], rules["min_nvme_gb"])
    if any(type(value) is not int or value < 0 for value in limits):
        raise ValueError("hardware limits must be non-negative integers")
    currency = rules["currency"].upper()
    max_monthly = cents(rules["max_monthly"])
    if len(currency) != 3 or not currency.isascii() or not currency.isalpha() or max_monthly is None:
        raise ValueError("invalid currency or max_monthly")
    nvme_raid0 = rules.get("nvme_raid0", False)
    if type(nvme_raid0) is not bool:
        raise ValueError("nvme_raid0 must be a boolean")
    cpu_models = string_list(rules.get("cpu_models", []))
    if any(not re.fullmatch(r"[a-z0-9]+(?:[ -][a-z0-9]+)*", model) for model in cpu_models):
        raise ValueError("cpu_models must contain model names with spaces or hyphens between tokens")
    filters = Filters(
        currency, max_monthly, *limits,
        string_list(rules["cpu_contains"]), string_list(rules["datacenters"]),
        nvme_raid0=nvme_raid0, cpu_models=cpu_models,
    )
    zones = string_list(raw["scaleway"]["zones"])
    supported_zones = {"fr-par-1", "fr-par-2", "nl-ams-1", "nl-ams-2", "pl-waw-2", "pl-waw-3"}
    subsidiary = raw["ovhcloud"]["subsidiary"].strip().upper()
    if not zones or not set(zones) <= supported_zones:
        raise ValueError("invalid Scaleway zones")
    if not (2 <= len(subsidiary) <= 4 and subsidiary.isascii() and subsidiary.isalpha()):
        raise ValueError("invalid OVHcloud subsidiary")
    return filters, zones, subsidiary
