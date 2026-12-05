from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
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

    def matches(self, offer):
        return (
            offer.currency == self.currency
            and offer.monthly_cents <= self.max_monthly_cents
            and offer.ram_gib >= self.min_ram_gib
            and offer.nvme_gb >= self.min_nvme_gb
            and (not self.cpu_contains or any(term in offer.cpu.casefold() for term in self.cpu_contains))
            and (not self.datacenters or offer.datacenter.casefold() in self.datacenters)
        )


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
    filters = Filters(
        currency, max_monthly, *limits,
        string_list(rules["cpu_contains"]), string_list(rules["datacenters"]),
    )
    zones = string_list(raw["scaleway"]["zones"])
    supported_zones = {"fr-par-1", "fr-par-2", "nl-ams-1", "nl-ams-2", "pl-waw-2", "pl-waw-3"}
    subsidiary = raw["ovhcloud"]["subsidiary"].strip().upper()
    if not zones or not set(zones) <= supported_zones:
        raise ValueError("invalid Scaleway zones")
    if not (2 <= len(subsidiary) <= 4 and subsidiary.isascii() and subsidiary.isalpha()):
        raise ValueError("invalid OVHcloud subsidiary")
    return filters, zones, subsidiary
