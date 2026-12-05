from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, InvalidOperation
import re

from .http import RequestFailed, get_json
from .model import Offer, cents


HETZNER_PRICES = "https://www.hetzner.com/_resources/app/data/app/live_data_prices.json"
HETZNER_CONFIG = "https://www.hetzner.com/_resources/app/data/product/{model}_en.json"
HETZNER_AVAILABILITY = "https://www.hetzner.com/_resources/app/data/app/live_data_upfront.json"
HETZNER_PRODUCT = "https://www.hetzner.com/dedicated-rootserver/{model}/configurator/"
STANDARD_MODELS = ("ex63", "ax102")
UPLINK = re.compile(r"\b(\d+)\s*([GM])\s*(?:bit|bps)\b", re.IGNORECASE)


def _hardware(items):
    ram_gib = 0
    drives_gb = []
    for item in items:
        kind = item["Type"]
        nvme = kind == "Drive" and "nvme" in (item.get("DriveType") or "").casefold()
        if kind != "RAM" and not nvme:
            continue
        try:
            count = Decimal(str(item["Amount"]))
            size = Decimal(str(item["Size"]))
        except InvalidOperation:
            raise ValueError("invalid Hetzner hardware capacity") from None
        unit = item["SizeUnit"].strip().casefold()
        if nvme:
            scale = {"gb": 1, "tb": 1000}.get(unit)
        else:
            scale = {"gb": 1, "gib": 1, "mb": Decimal(1) / 1024, "mib": Decimal(1) / 1024}.get(unit)
        if (scale is None or not count.is_finite() or not 0 < count <= 32
                or not size.is_finite() or not 0 < size <= 1_000_000):
            raise ValueError("invalid Hetzner hardware capacity")
        capacity = size * scale
        if capacity != capacity.to_integral_value() or count != count.to_integral_value():
            raise ValueError("fractional Hetzner hardware capacity")
        if nvme:
            drives_gb.extend([int(capacity)] * int(count))
        else:
            ram_gib += int(capacity) * int(count)
    if ram_gib == 0:
        raise ValueError("Hetzner configuration lacks RAM")
    return ram_gib, tuple(sorted(drives_gb))


def _bandwidth(config):
    for item in config.get("Network", {}).get("Items", []):
        if item.get("Default") in (True, 1):
            match = UPLINK.search(item["Name"])
            if match:
                return int(match[1]) * (1000 if match[2].upper() == "G" else 1)
    return None


def _available_sites(feed):
    sites = {}
    # The storefront compares individual numeric product IDs in composite keys.
    for key, locations in feed.items():
        if not isinstance(locations, list):
            raise ValueError("invalid Hetzner availability locations")
        locations = {location.strip().casefold() for location in locations}
        for product_number in key.split("+"):
            sites.setdefault(f"ROBOT_{product_number}", set()).update(locations)
    return sites


def _offers(model, config, products, availability, currency):
    if config["Name"].casefold() != model:
        raise ValueError("Hetzner configurator returned the wrong model")
    cpu = config["Processing"]["CPU"]["Name"].strip()
    if not cpu:
        raise ValueError("Hetzner configuration lacks a CPU name")
    bandwidth = _bandwidth(config)
    for variant in config["Variations"]["Items"]:
        name = variant["Name"].strip()
        limited = variant.get("Limited") or {}
        if not re.fullmatch(rf"{model}(?:-\d+)?", name.casefold()) or limited.get("LimitedMode") == "Exclusive":
            continue
        product_id = variant["ProductID"]
        product = products.get(product_id)
        if product is None:
            continue
        ram_gib, drives_gb = _hardware(variant["Items"])
        quotes = {row["datacenter"].strip().casefold(): row for row in product["locations"]}
        orderable = availability.get(product_id) if variant.get("CheckAvailability") is True else None
        for site in variant["Locations"]:
            location = site["Datacenter"].strip().casefold()
            quote = quotes.get(location, quotes.get("all"))
            if quote is None or quote.get("active") is False:
                continue
            prices = quote["prices"]
            monthly = cents(prices["monthly"].get(currency))
            if monthly is None:
                continue
            setup = cents((prices.get("setup") or {}).get(currency))
            hourly = (prices.get("hourly") or {}).get(currency) is not None
            stock = "unknown"
            if orderable is not None:
                stock = "orderable" if location in orderable else "unavailable"
            yield Offer(
                id=f"standard:{product_id.casefold()}:{location}", model=name, cpu=cpu,
                ram_gib=ram_gib, nvme_gb=sum(drives_gb), nvme_drives_gb=drives_gb,
                currency=currency, monthly_cents=monthly, setup_cents=setup,
                contract="按小时计费，设月费上限，无最低合约期" if hourly else None,
                min_contract_months=0 if hourly else None, bandwidth_mbps=bandwidth,
                datacenter=location, stock=stock, delivery=None,
                url=HETZNER_PRODUCT.format(model=model), source="hetzner_standard", standard_monthly=True,
            )


def hetzner_regular(currency: str) -> dict[str, Offer]:
    """Read base prices and selectable locations for standard EX63 and AX102 configurations."""
    if currency not in {"EUR", "USD"}:
        return {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        prices = pool.submit(get_json, HETZNER_PRICES)
        locations = pool.submit(get_json, HETZNER_AVAILABILITY)
        configs = {
            model: pool.submit(get_json, HETZNER_CONFIG.format(model=model.upper()))
            for model in STANDARD_MODELS
        }
        products = prices.result()["products"]
        availability = _available_sites(locations.result())
        offers = {}
        for model, config in configs.items():
            for offer in _offers(model, config.result(), products, availability, currency):
                if offer.id in offers:
                    raise RequestFailed("Hetzner 标准目录返回重复配置")
                offers[offer.id] = offer
    if not offers:
        raise RequestFailed("Hetzner 标准配置和定价未匹配")
    return offers
