from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import hashlib
import json
import re
from urllib.parse import urlencode

from .http import RequestFailed, get_json
from .model import Offer, cents


HETZNER_URL = "https://www.hetzner.com/_resources/app/data/app/live_data_sb.json"
SCALEWAY_URL = "https://api.scaleway.com/baremetal/v1/zones"
OVH_URL = "https://api.eu.ovhcloud.com/v1"
OVH_TIMEOUT = 15
OVH_HOURS = re.compile(r"([1-9][0-9]*)h(?:-(high|low))?")
OVH_BANDWIDTH = re.compile(r"([0-9]+(?:[.,][0-9]+)?)\s*([mg])(?:bit/s|bps)", re.IGNORECASE)
OVH_BURST = re.compile(r"traffic-(?:[0-9]+tb|unlimited)-([0-9]+)-burst", re.IGNORECASE)
OVH_APAC_SITES = {"mum", "sgp", "syd"}


def array(value):
    if not isinstance(value, list):
        raise ValueError("expected array")
    return value


def label(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("expected nonempty string")
    return " ".join(value.split())[:140]


def stable_id(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:24]


def unsigned_int(value):
    if type(value) is int:
        return value if value >= 0 else None
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    return None


def hetzner(currency):
    offers = {}
    for row in array(get_json(HETZNER_URL)["server"]):
        hardware = row["Hardware"]
        cpu = label(hardware["CPU"]["Name"])
        memory = hardware["RAM"]
        ram = int(memory["Size"])
        # The feed also has MiB-sized values with a GB display label.
        if str(memory["SizeUnit"]).upper() in {"MB", "MIB"} or ram > 4096:
            ram //= 1024
        disks = hardware["Storage"]["Details"]
        disk_sizes = {kind: sorted(map(int, array(sizes or []))) for kind, sizes in disks.items()}
        datacenter = label(row["Details"]["Datacenter"]["Name"])
        raw_id = int(row["Id"])
        prices = row["Prices"]
        monthly = cents(prices["monthly"].get(currency))
        if monthly is None:
            if currency in {"EUR", "USD"}:
                raise RequestFailed("Hetzner 拍卖报价缺少所选币种的月价")
            continue
        ip = row.get("IPPrices") or {}
        ip_count = int(ip.get("Amount") or 0)
        if ip_count:
            ip_price = cents((ip.get("monthly") or {}).get(currency))
            if ip_price is None:
                raise RequestFailed("Hetzner 拍卖报价缺少 IPv4 月价")
            monthly += ip_count * ip_price
        offer_id = stable_id(cpu, hardware["CPU"].get("CoreCount"), ram, memory.get("ecc"), disk_sizes, datacenter)
        nvme_drives = tuple(disk_sizes.get("nvme", ()))
        offer = Offer(
            id=offer_id, model=f"Server Auction #{raw_id}", cpu=cpu, ram_gib=ram,
            nvme_gb=sum(nvme_drives), nvme_drives_gb=nvme_drives, monthly_cents=monthly, currency=currency,
            setup_cents=cents((prices.get("setup") or {}).get(currency)) or 0,
            contract="按小时计费，设月价上限，无最低合约期",
            datacenter=datacenter, stock="available", delivery="通常 1 个工作日内",
            url=f"https://www.hetzner.com/sb/?freetext={raw_id}",
            bandwidth_mbps=1000, min_contract_months=0, source="server_auction",
        )
        previous = offers.get(offer_id)
        if previous is None or (monthly, offer.model) < (previous.monthly_cents, previous.model):
            offers[offer_id] = offer
    return offers


def scaleway_money(money):
    if money is None:
        return None
    return cents(Decimal(int(money.get("units", 0))) + Decimal(int(money.get("nanos", 0))) / 1_000_000_000)


def scaleway_memory_gib(memories):
    total = 0
    for part in array(memories):
        capacity = int(part["capacity"])
        # Some catalog entries encode the nominal GiB rating in decimal bytes.
        nominal_gib, remainder = divmod(capacity, 1000**3)
        total += capacity if remainder else nominal_gib * 1024**3
    return total // 1024**3


def scaleway_zone(zone, token):
    headers = {"X-Auth-Token": token} if token else {}
    seen = set()
    total = None
    for page in range(1, 21):
        query = urlencode({"page": page, "page_size": 100, "subscription_period": "monthly"})
        response = get_json(f"{SCALEWAY_URL}/{zone}/offers?{query}", headers=headers)
        rows = array(response["offers"])
        reported_total = int(response["total_count"])
        if total is not None and reported_total != total:
            break
        total = reported_total
        for row in rows:
            row_id = label(row["id"])
            if row_id in seen:
                raise RequestFailed("Scaleway 分页返回重复报价")
            seen.add(row_id)
            yield row
        if len(seen) == total:
            return
        if not rows or len(seen) > total:
            break
    raise RequestFailed("Scaleway 分页返回不完整")


def scaleway(zones, token):
    offers = {}
    for zone in zones:
        for row in scaleway_zone(zone, token):
            if row["subscription_period"] != "monthly":
                raise RequestFailed("Scaleway 月付查询返回了其他计费周期")
            model = label(row["name"])
            cpu_rows = array(row["cpus"])
            cpu = label(" + ".join(label(spec["name"]) for spec in cpu_rows))
            cores = sum(int(spec.get("core_count", 0)) for spec in cpu_rows)
            threads = sum(int(spec.get("thread_count", 0)) for spec in cpu_rows)
            performance = [f"{cores} 核 / {threads} 线程"] if cores and threads else []
            benchmarks = dict.fromkeys(label(spec["benchmark"]) for spec in cpu_rows if spec.get("benchmark"))
            if benchmarks:
                performance.append(f"厂商基准 {' / '.join(benchmarks)}")
            raw_stock = row["stock"]
            stock = {"available": "available", "low": "low", "empty": "unavailable"}.get(raw_stock, "unknown")
            if row.get("enable") is False:
                stock = "unavailable"
            money = row["price_per_month"]
            monthly = scaleway_money(money)
            if monthly is None:
                raise ValueError("monthly offer missing its price")
            nvme_bytes = sorted(int(disk["capacity"]) for disk in array(row["disks"])
                                if "nvme" in disk["type"].casefold())
            bandwidth_bps = unsigned_int(row.get("bandwidth")) or 0
            offer = Offer(
                id=stable_id(model, zone), model=model, cpu=cpu, cpu_performance="，".join(performance) or None,
                ram_gib=scaleway_memory_gib(row["memories"]), nvme_gb=sum(nvme_bytes) // 1000**3,
                nvme_drives_gb=tuple(capacity // 1000**3 for capacity in nvme_bytes),
                monthly_cents=monthly, currency=label(money["currency_code"]).upper(),
                setup_cents=scaleway_money(row.get("fee")), contract="按月计费，可随时取消",
                datacenter=zone, stock=stock, delivery=None,
                url="https://www.scaleway.com/en/elastic-metal/",
                bandwidth_mbps=bandwidth_bps // 1_000_000 or None,
                min_contract_months=0, source="elastic_metal",
            )
            if offer.id in offers:
                raise RequestFailed("Scaleway 同机房型号出现重复报价")
            offers[offer.id] = offer
    return offers


def ovh_stock(raw):
    status = raw.strip().casefold()
    hours = OVH_HOURS.fullmatch(status)
    if hours:
        if hours[1] == "1":
            return ("low" if hours[2] == "low" else "available"), "约 1 小时"
        return "orderable", f"约 {hours[1]} 小时"
    return {
        "unavailable": ("unavailable", None), "comingsoon": ("unavailable", "即将上架"),
        "available": ("available", None),
    }.get(status, ("unknown", None))


def ovh_stock_rank(status):
    hours = OVH_HOURS.fullmatch(status)
    if hours:
        return 3, -int(hours[1]), hours[2] == "high"
    return {"available": (3, 0, False), "comingsoon": (2, 0, False),
            "unavailable": (1, 0, False)}.get(status, (0, 0, False))


def ovh_option(row, field, default=None):
    part = row.get(field) or {}
    return (part.get("planCode") or default or "").lower()


def ovh_config(row, *, eco):
    plan = label(row["planCode"]).lower()
    if eco:
        defaults = row.get("catalogDefaults") or {}
        return (plan, ovh_option(row, "ram", defaults.get("defaultMemory")),
                ovh_option(row, "storage", defaults.get("defaultStorage")), ovh_option(row, "systemStorage"))
    addons = row.get("defaultAddons") or {}
    return (plan, ovh_option(addons, "memory"), ovh_option(addons, "storage"), ovh_option(addons, "systemStorage"))


def ovh_catalog_rows(catalog_name, subsidiary):
    eco = catalog_name == "eco"
    options = {"availability": "all", "groupBy": "reference"} if eco else {"mergeGenerations": "false"}
    page_size = 10 if eco else 100
    offset = 0
    total = None
    seen = set()
    for _ in range(20):
        query = urlencode({"ovhSubsidiary": subsidiary, "offset": offset, "count": page_size, **options})
        page = get_json(f"{OVH_URL}/order/catalog/formatted/{catalog_name}?{query}", timeout=OVH_TIMEOUT)
        rows = array(page.get("references" if eco else "servers", []))
        reported_total = int(page["total"])
        if total is not None and reported_total != total:
            break
        total = reported_total
        offset += len(rows)
        if offset > total or (not rows and offset != total) or int(page.get("count", len(rows))) != len(rows):
            break
        for row in rows:
            key = (row["basePlanCode"], row["name"]) if eco else ovh_config(row, eco=False)
            if key in seen:
                raise RequestFailed("OVHcloud 定价目录分页返回重复配置")
            seen.add(key)
            if eco:
                variants = array(row.get("variants", []))
                if len(variants) != int(row["variantCount"]):
                    raise RequestFailed("OVHcloud Eco 型号的配置列表不完整")
                yield from variants
            else:
                yield row
        if offset == total:
            return
    raise RequestFailed("OVHcloud 定价目录分页返回不完整")


def ovh_money(raw):
    return cents(Decimal(int(raw)) / 100_000_000) if raw is not None else None


def ovh_bandwidth(fields):
    numeric = unsigned_int(fields.get("bandwidthMbps"))
    if numeric:
        return numeric
    description = fields.get("publicBandwidth") or fields.get("bandwidth")
    if isinstance(description, str):
        match = OVH_BANDWIDTH.fullmatch(description.strip())
        if match:
            rate = Decimal(match[1].replace(",", "."))
            return int(rate * (1000 if match[2].lower() == "g" else 1)) or None
    return None


def ovh_included_bandwidth(row, regional, datacenter, *, eco):
    addon_code = (row.get("bandwidthAddon") or {}).get("planCode") or ""
    burst = OVH_BURST.match(addon_code)
    if burst:
        return int(burst[1])
    if any(regional.get(key) for key in ("bandwidthMbps", "publicBandwidth", "bandwidth")):
        return ovh_bandwidth(regional)
    minimum = ovh_bandwidth(row)
    # The Bare Metal catalogue gives a shared default, but APAC has a 1 Gbps
    # baseline when the plan offers that lower tier in the region.
    if not eco and (datacenter in OVH_APAC_SITES or datacenter.startswith("ap-")):
        options = (row.get("options") or {}).get("publicBandwidthMbps") or []
        if minimum is not None and minimum > 1000 and 1000 in options:
            return 1000
    return minimum


def ovh_offer_terms(row, price):
    promotion = price.get("promotion") or {}
    monthly = price.get("monthly")
    standard_monthly = monthly is not None
    minimum = unsigned_int(price.get("minCommitment", row.get("minCommitment", 0)))
    if not standard_monthly:
        monthly = promotion.get("discountedMonthly")
        promotion_minimum = unsigned_int(promotion.get("minimumDuration"))
        minimum = max(minimum or 0, promotion_minimum or 0) or None
    # OVH's no-commitment option renews month to month.
    months = max(1, minimum) if minimum is not None else None
    standard_monthly = standard_monthly and (months is None or months == 1)
    setup = price.get("setup")
    if setup is None:
        setup = (price.get("setupPromotion") or {}).get("originalSetup")
    return ovh_money(monthly), ovh_money(setup), months, standard_monthly


def ovh_nvme(storage, system_storage, row):
    drives = []
    for option, field in ((storage, "storageDisks"), (system_storage, "systemStorageDisks")):
        sizes = [int(match[2]) for match in re.finditer(r"(\d+)x(\d+)nvme", option, re.IGNORECASE)
                 for _ in range(int(match[1]))]
        if not sizes:
            sizes = [int(group["capacityGB"]) for group in array(row.get(field) or [])
                     if (group.get("interface") or "").casefold() == "nvme"
                     for _ in range(int(group["number"]))]
        drives.extend(sizes)
    if drives:
        return sum(drives), tuple(sorted(drives))
    details = row.get("storageDetails") or {}
    kind = (details.get("type") or "").casefold()
    if "nvme" in kind and not any(other in kind for other in ("sata", "hdd")):
        return int(details.get("totalGB") or 0), ()
    return 0, ()


def ovh_offers(rows, stock_by_config, plan_suffixes, storefront, *, eco):
    offers = {}
    for row in rows:
        # Eco expands paid network options into separate prices for the same hardware.
        if eco and any((row.get(addon) or {}).get("price") not in (None, 0, "0")
                       for addon in ("bandwidthAddon", "vrackAddon")):
            continue
        config = ovh_config(row, eco=eco)
        if config not in stock_by_config:
            plan, *options = config
            endings = plan_suffixes.get(plan, ())
            config = (plan, *(next((value.removesuffix(end) for end in endings if value.endswith(end)), value)
                              for value in options))
        plan, memory, storage, system_storage = config
        if config not in stock_by_config:
            continue
        spec = row.get("cpuDetails") or {}
        ram = (row.get("ramDetails") or {}).get("sizeGB")
        if ram is None:
            match = re.search(r"(?:^|-)ram-(\d+)g", memory)
            ram = int(match[1]) if match else 0
        nvme_gb, nvme_drives = ovh_nvme(storage, system_storage, row)
        cpu = label(row.get("cpu") or spec.get("model") or "未知")
        performance = []
        if spec.get("cores") and spec.get("threads"):
            performance.append(f"{int(spec['cores'])} 核 / {int(spec['threads'])} 线程（每颗）")
        if spec.get("score"):
            performance.append(f"厂商评分 {int(spec['score'])}")
        catalog_prices = {dc.casefold(): price for dc, price in (row.get("pricesByDatacenter") or {}).items()}
        catalog_sites = set(catalog_prices)
        catalog_sites.update(dc.casefold() for dc in (row.get("datacenters") or []))
        catalog_sites.update(dc.casefold() for dc in (row.get("availabilityByDatacenter") or {}))
        default = row.get("price") or {}
        for dc, status in stock_by_config[config].items():
            if dc not in catalog_sites:
                continue
            regional = catalog_prices.get(dc) or {}
            if regional.get("planCode") and regional["planCode"].lower() != plan:
                continue
            regional_promotion = (regional.get("promotion") or {}).get("discountedMonthly")
            price = regional if regional.get("monthly") is not None or regional_promotion is not None else default
            if price.get("planCode") and price["planCode"].lower() != plan:
                continue
            currency = price.get("currency") or default.get("currency")
            monthly, setup, months, standard_monthly = ovh_offer_terms(row, price)
            if monthly is None or not currency:
                continue
            bandwidth = ovh_included_bandwidth(row, regional, dc, eco=eco)
            contract = f"最低 {months} 个月" if months is not None else None
            if months == 1:
                contract = "按月续订"
            stock, delivery = ovh_stock(status)
            offer = Offer(
                id=stable_id(plan, memory, storage, system_storage, dc), model=label(row["name"]),
                cpu=cpu, cpu_performance="，".join(performance) or None, ram_gib=int(ram), nvme_gb=nvme_gb,
                nvme_drives_gb=nvme_drives, currency=label(currency).upper(), monthly_cents=monthly,
                setup_cents=setup,
                contract=contract, datacenter=dc, stock=stock, delivery=delivery, url=storefront,
                bandwidth_mbps=bandwidth, min_contract_months=months, standard_monthly=standard_monthly,
                source="eco" if eco else "bare_metal",
            )
            previous = offers.get(offer.id)
            if previous is None or (not offer.standard_monthly, offer.monthly_cents) < (
                not previous.standard_monthly, previous.monthly_cents
            ):
                offers[offer.id] = offer
    return offers


def ovh_stock_index(availability):
    stock_by_config = defaultdict(dict)
    plan_names = defaultdict(set)
    for row in array(availability):
        key = (label(row["planCode"]).lower(),
               *((row.get(field) or "").lower() for field in ("memory", "storage", "systemStorage")))
        if row.get("gpu"):
            continue  # The formatted catalogue has no matching GPU option column.
        plan = key[0]
        plan_names[plan].add(plan)
        if row.get("server"):
            plan_names[plan].add(label(row["server"]).lower())
        for site in array(row["datacenters"]):
            dc = label(site["datacenter"]).lower()
            observation = label(site["availability"]).casefold()
            previous = stock_by_config[key].get(dc)
            if previous is None or ovh_stock_rank(observation) > ovh_stock_rank(previous):
                stock_by_config[key][dc] = observation
    plan_suffixes = {}
    # Catalog add-ons can end with the plan, hardware ID, or the plan before a geographic suffix.
    for plan, names in plan_names.items():
        endings = set()
        for name in names:
            components = name.split("-")
            endings.update("-" + "-".join(components[:size]) for size in range(1, len(components) + 1))
        plan_suffixes[plan] = sorted(endings, key=lambda value: (-len(value), value))
    return stock_by_config, plan_suffixes


def ovhcloud(subsidiary):
    with ThreadPoolExecutor(max_workers=3) as pool:
        availability = pool.submit(get_json, f"{OVH_URL}/dedicated/server/datacenter/availabilities", timeout=OVH_TIMEOUT)
        eco_catalog = pool.submit(list, ovh_catalog_rows("eco", subsidiary))
        baremetal_catalog = pool.submit(list, ovh_catalog_rows("baremetalServers", subsidiary))
        stock, plan_suffixes = ovh_stock_index(availability.result())
        eco_rows, baremetal_rows = eco_catalog.result(), baremetal_catalog.result()
    locale = "fr" if subsidiary == "FR" else "en"
    offers = ovh_offers(eco_rows, stock, plan_suffixes, f"https://eco.ovhcloud.com/{locale}/", eco=True)
    offers.update(ovh_offers(baremetal_rows, stock, plan_suffixes, f"https://www.ovhcloud.com/{locale}/bare-metal/", eco=False))
    if not offers:
        raise RequestFailed("OVHcloud 库存与定价目录未匹配到可解析的配置")
    return offers
