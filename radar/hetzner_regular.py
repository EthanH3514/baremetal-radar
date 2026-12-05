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
UPLINK = re.compile(r"\b(\d+(?:[.,]\d+)?)\s*([GM])\s*(?:bit|bps)\b", re.IGNORECASE)
DISK_BYTES = {"mb": 1000**2, "gb": 1000**3, "tb": 1000**4, "mib": 1024**2, "gib": 1024**3, "tib": 1024**4}
MEMORY_GIB = {"mb": Decimal(1) / 1024, "mib": Decimal(1) / 1024, "gb": 1, "gib": 1, "tb": 1024, "tib": 1024}


def _capacity(item, scales):
    scale = scales.get(str(item.get("SizeUnit", "")).strip().casefold())
    try:
        count = Decimal(str(item.get("Amount")))
        size = Decimal(str(item.get("Size")))
    except InvalidOperation:
        return None
    if (scale is None or not count.is_finite() or not 0 < count <= 32 or count != count.to_integral_value()
            or not size.is_finite() or not 0 < size <= 1_000_000):
        return None
    return size * scale, int(count)


def _hardware(items):
    if items is None:
        return None, None
    ram = 0
    ram_known = True
    drives = []
    has_disk = False
    disks_known = True
    for item in items:
        kind = item.get("Type")
        if not kind:
            return None, None
        if kind == "RAM":
            capacity = _capacity(item, MEMORY_GIB)
            if capacity is None:
                ram_known = False
            else:
                ram += capacity[0] * capacity[1]
        elif kind == "Drive":
            has_disk = True
            drive_type = (item.get("DriveType") or "").strip().casefold()
            if not drive_type:
                disks_known = False
            elif "nvme" in drive_type:
                capacity = _capacity(item, DISK_BYTES)
                if capacity is None or capacity[0] != capacity[0].to_integral_value():
                    disks_known = False
                else:
                    drives.extend([int(capacity[0])] * capacity[1])
    ram_gib = int(ram) if ram_known and ram else None
    return ram_gib, tuple(sorted(drives)) if has_disk and disks_known else None


def _bandwidth(config):
    for item in (config.get("Network") or {}).get("Items") or []:
        if item.get("Default") in (True, 1):
            match = UPLINK.search(item.get("Name") or "")
            if match:
                rate = Decimal(match[1].replace(",", "."))
                return int(rate * (1000 if match[2].upper() == "G" else 1)) or None
    return None


def _available_sites(feed):
    sites = {}
    # The storefront compares individual numeric product IDs in composite keys.
    for key, locations in feed.items():
        if locations is None:
            continue
        if not isinstance(locations, list):
            raise ValueError("invalid Hetzner availability locations")
        locations = {location.strip().casefold() for location in locations}
        for product_number in key.split("+"):
            sites.setdefault(f"ROBOT_{product_number}", set()).update(locations)
    return sites


def _offers(model, config, products, availability, currency):
    if config["Name"].casefold() != model:
        raise ValueError("Hetzner configurator returned the wrong model")
    processor = (config.get("Processing") or {}).get("CPU") or {}
    cpu = (processor.get("Name") or "").strip() or "未知型号"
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
        ram_gib, drives_bytes = _hardware(variant.get("Items"))
        quotes = {row["datacenter"].strip().casefold(): row for row in product["locations"]}
        selectable = availability.get(product_id) if variant.get("CheckAvailability") is True else None
        for site in variant["Locations"]:
            location = site["Datacenter"].strip().casefold()
            quote = quotes.get(location, quotes.get("all"))
            if quote is None:
                continue
            prices = quote.get("prices") or {}
            monthly = cents((prices.get("monthly") or {}).get(currency))
            setup = cents((prices.get("setup") or {}).get(currency))
            stock = "unknown"
            if quote.get("active") is False:
                stock = "unavailable"
            elif selectable is not None:
                stock = "selectable" if location in selectable else "unavailable"
            yield Offer(
                id=f"standard:{product_id.casefold()}:{location}", model=name, cpu=cpu,
                ram_gib=ram_gib, nvme_gb=sum(drives_bytes) // 1000**3 if drives_bytes is not None else None,
                nvme_drives_gb=tuple(size // 1000**3 for size in drives_bytes or ()),
                nvme_drives_bytes=drives_bytes or (),
                currency=currency, monthly_cents=monthly, setup_cents=setup, tax="未税",
                contract="按小时计费，设月费上限，无最低合约期",
                min_contract_months=0, bandwidth_mbps=bandwidth,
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
