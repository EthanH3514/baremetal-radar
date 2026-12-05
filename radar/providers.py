from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal, InvalidOperation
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


def hetzner_auction_ram(memory):
    size = unsigned_int(memory.get("Size"))
    unit = str(memory.get("SizeUnit", "")).casefold()
    if not size or unit not in {"mb", "mib", "gb", "gib"}:
        return None
    # The auction feed also has MiB-sized values with a GB display label.
    if unit in {"mb", "mib"} or (unit == "gb" and size > 4096 and size % 1024 == 0):
        size //= 1024
    return size or None


def hetzner_auction_disks(storage):
    details = storage.get("Details")
    if not details:
        return None
    sizes_by_kind = {}
    for kind, sizes in details.items():
        if sizes is None:
            return None
        capacities = [unsigned_int(size) for size in array(sizes)]
        if not all(capacities):
            return None
        sizes_by_kind[kind] = sorted(capacities)
    return sizes_by_kind


def hetzner_auction_price(row, currency):
    prices = row.get("Prices") or {}
    monthly = cents((prices.get("monthly") or {}).get(currency))
    setup = cents((prices.get("setup") or {}).get(currency))
    # Hetzner waives setup for auction servers and their primary IPv4 address.
    if setup is None:
        setup = 0
    ip = row.get("IPPrices")
    if ip is None:
        return None, setup
    amount = unsigned_int(ip.get("Amount"))
    if amount is None:
        return None, None
    if amount == 0:
        return monthly, setup
    ip_monthly = cents((ip.get("monthly") or {}).get(currency))
    ip_setup = cents((ip.get("setup") or {}).get(currency))
    monthly = monthly + amount * ip_monthly if monthly is not None and ip_monthly is not None else None
    if ip_setup is None:
        return monthly, setup if amount == 1 else None
    return monthly, setup + amount * ip_setup


def hetzner(currency):
    offers = {}
    for row in array(get_json(HETZNER_URL)["server"]):
        hardware = row["Hardware"]
        processor = hardware.get("CPU") or {}
        cpu_name = processor.get("Name")
        cpu = label(cpu_name) if isinstance(cpu_name, str) and cpu_name.strip() else "未知型号"
        memory = hardware.get("RAM") or {}
        ram = hetzner_auction_ram(memory)
        disk_sizes = hetzner_auction_disks(hardware.get("Storage") or {})
        datacenter = label(row["Details"]["Datacenter"]["Name"])
        raw_id = int(row["Id"])
        monthly, setup = hetzner_auction_price(row, currency)
        if monthly is None and currency not in {"EUR", "USD"}:
            continue
        if cpu == "未知型号" or ram is None or disk_sizes is None:
            offer_id = stable_id("auction", raw_id)
        else:
            offer_id = stable_id(cpu, processor.get("CoreCount"), ram, memory.get("ecc"), disk_sizes, datacenter)
        nvme_drives = tuple(disk_sizes.get("nvme", ())) if disk_sizes is not None else ()
        offer = Offer(
            id=offer_id, model=f"Server Auction #{raw_id}", cpu=cpu, ram_gib=ram,
            nvme_gb=sum(nvme_drives) if disk_sizes is not None else None, nvme_drives_gb=nvme_drives,
            monthly_cents=monthly, currency=currency, setup_cents=setup, tax="未税",
            contract="按小时计费，设月价上限，无最低合约期",
            datacenter=datacenter, stock="available", delivery="通常 1 个工作日内",
            url=f"https://www.hetzner.com/sb/?freetext={raw_id}",
            bandwidth_mbps=1000, min_contract_months=0, source="server_auction",
        )
        previous = offers.get(offer_id)
        if previous is None or (monthly is None, monthly, setup is None, setup, offer.model) < (
            previous.monthly_cents is None, previous.monthly_cents,
            previous.setup_cents is None, previous.setup_cents, previous.model,
        ):
            offers[offer_id] = offer
    return offers


def scaleway_money(money):
    if not money or (money.get("units") is None and money.get("nanos") is None):
        return None
    units = unsigned_int(money.get("units", 0))
    nanos = unsigned_int(money.get("nanos", 0))
    if units is None or nanos is None or nanos >= 1_000_000_000:
        return None
    return cents(Decimal(units) + Decimal(nanos) / 1_000_000_000)


def scaleway_memory_gib(memories):
    if not memories:
        return None
    total = 0
    for part in array(memories):
        capacity = unsigned_int(part.get("capacity"))
        if not capacity:
            return None
        total += capacity
    return total // 1024**3


def scaleway_nvme_bytes(disks):
    if disks is None:
        return None
    capacities = []
    for disk in array(disks):
        disk_type = disk.get("type")
        if not isinstance(disk_type, str) or disk_type.strip().casefold() in {"", "unknown", "unknown_type"}:
            return None
        if "nvme" in disk_type.casefold():
            capacity = unsigned_int(disk.get("capacity"))
            if not capacity:
                return None
            capacities.append(capacity)
    return tuple(sorted(capacities))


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
            cpu_rows = array(row.get("cpus") or [])
            names = [spec.get("name") for spec in cpu_rows]
            cpu = "未知型号"
            if names and all(isinstance(name, str) and name.strip() for name in names):
                cpu = label(" + ".join(names))
            cores = [unsigned_int(spec.get("core_count")) for spec in cpu_rows]
            threads = [unsigned_int(spec.get("thread_count")) for spec in cpu_rows]
            performance = [f"{sum(cores)} 核 / {sum(threads)} 线程"] if cores and all(cores) and all(threads) else []
            benchmarks = dict.fromkeys(label(spec["benchmark"]) for spec in cpu_rows if spec.get("benchmark"))
            if benchmarks:
                performance.append(f"厂商基准 {' / '.join(benchmarks)}")
            raw_stock = row.get("stock")
            stock = {"available": "available", "low": "low", "empty": "unavailable"}.get(raw_stock, "unknown")
            if row.get("enable") is False:
                stock = "unavailable"
            money = row.get("price_per_month") or {}
            fee = row.get("fee") or {}
            raw_currency = money.get("currency_code")
            currency = raw_currency.upper() if isinstance(raw_currency, str) and raw_currency else None
            monthly = scaleway_money(money)
            fee_currency = fee.get("currency_code")
            setup = scaleway_money(fee) if isinstance(fee_currency, str) and fee_currency.upper() == currency else None
            nvme_bytes = scaleway_nvme_bytes(row.get("disks"))
            bandwidth_bps = unsigned_int(row.get("bandwidth"))
            offer = Offer(
                id=stable_id(model, zone), model=model, cpu=cpu, cpu_performance="，".join(performance) or None,
                ram_gib=scaleway_memory_gib(row.get("memories")),
                nvme_gb=sum(nvme_bytes) // 1000**3 if nvme_bytes is not None else None,
                nvme_drives_gb=tuple(capacity // 1000**3 for capacity in nvme_bytes or ()),
                nvme_drives_bytes=nvme_bytes or (),
                monthly_cents=monthly, currency=currency, tax="未税",
                setup_cents=setup, contract="按月计费，可随时取消",
                datacenter=zone, stock=stock, delivery=None,
                url="https://www.scaleway.com/en/elastic-metal/",
                bandwidth_mbps=bandwidth_bps // 1_000_000 if bandwidth_bps and bandwidth_bps >= 1_000_000 else None,
                min_contract_months=0, source="elastic_metal",
            )
            if offer.id in offers:
                raise RequestFailed("Scaleway 同机房型号出现重复报价")
            offers[offer.id] = offer
    return offers


OVH_CA_MARKETS = {"ASIA", "AU", "CA", "IN", "QC", "SG", "WE"}
OVH_LOCALES = {"DE": "de", "FR": "fr", "NL": "nl", "SG": "en-sg"}


def ovh_stock(raw):
    status = raw.strip().casefold()
    hours = OVH_HOURS.fullmatch(status)
    if hours:
        if hours[1] == "1":
            return ("low" if hours[2] == "low" else "available"), "约 1 小时"
        return "orderable", f"约 {hours[1]} 小时"
    return {
        "unavailable": ("unavailable", None), "comingsoon": ("coming_soon", "即将上架"),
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


def ovh_catalog_api(subsidiary):
    return "https://api.ca.ovhcloud.com/v1" if subsidiary in OVH_CA_MARKETS else OVH_URL


def ovh_eco_terms(subsidiary):
    query = urlencode({"ovhSubsidiary": subsidiary})
    catalog = get_json(f"{ovh_catalog_api(subsidiary)}/order/catalog/public/eco?{query}", timeout=OVH_TIMEOUT)
    monthly_plans = {label(plan["planCode"]).lower() for plan in array(catalog["plans"])
                     if any(price["mode"] == "default" and "renew" in array(price["capacities"])
                            and price["intervalUnit"] == "month" and unsigned_int(price["interval"]) == 1
                            and unsigned_int(price["commitment"]) == 0
                            for price in array(plan["pricings"]))}
    locale = catalog.get("locale") or {}
    currency = locale.get("currencyCode")
    if not isinstance(currency, str):
        return monthly_plans, {}
    try:
        tax_rate = Decimal(str(locale.get("taxRate")))
    except InvalidOperation:
        return monthly_plans, {}
    if not tax_rate.is_finite() or not 0 <= tax_rate <= 100:
        return monthly_plans, {}
    return monthly_plans, {currency.upper(): tax_rate}


def ovh_catalog_rows(catalog_name, subsidiary):
    eco = catalog_name == "eco"
    options = {"availability": "all", "groupBy": "reference"} if eco else {"mergeGenerations": "false"}
    page_size = 10 if eco else 100
    offset = 0
    total = None
    seen = set()
    api = ovh_catalog_api(subsidiary)
    for _ in range(20):
        query = urlencode({"ovhSubsidiary": subsidiary, "offset": offset, "count": page_size, **options})
        page = get_json(f"{api}/order/catalog/formatted/{catalog_name}?{query}", timeout=OVH_TIMEOUT)
        rows = array(page["references" if eco else "servers"])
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
                variants = array(row["variants"])
                if len(variants) != int(row["variantCount"]):
                    raise RequestFailed("OVHcloud Eco 型号的配置列表不完整")
                yield from variants
            else:
                yield row
        if offset == total:
            return
    raise RequestFailed("OVHcloud 定价目录分页返回不完整")


def ovh_money(raw, divisor=Decimal(1)):
    if raw is None:
        return None
    amount = unsigned_int(raw)
    if amount is None:
        raise ValueError("expected a nonnegative OVHcloud price")
    return cents(Decimal(amount) / (100_000_000 * divisor))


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


def ovh_offer_terms(row, price, *, monthly_plan=False, vat_rate=None):
    promotion = price.get("promotion") or {}
    raw_monthly, gross_monthly = price.get("monthly"), price.get("monthlyVat")
    raw_setup, gross_setup = price.get("setup"), price.get("setupVat")
    standard_monthly = raw_monthly is not None or gross_monthly is not None
    minimum = unsigned_int(price.get("minCommitment", row.get("minCommitment", 0 if monthly_plan else None)))
    if not standard_monthly and promotion.get("discountedMonthly") is not None:
        raw_monthly = promotion["discountedMonthly"]
        promotion_minimum = unsigned_int(promotion.get("minimumDuration"))
        minimum = max(minimum or 0, promotion_minimum or 0) or None
    # OVH's no-commitment option renews month to month.
    months = max(1, minimum) if minimum is not None else None
    standard_monthly = standard_monthly and months == 1
    if raw_setup is None:
        raw_setup = (price.get("setupPromotion") or {}).get("originalSetup")
    monthly, setup = ovh_money(raw_monthly), ovh_money(raw_setup)
    tax = "未税" if monthly is not None else None
    tax_note = None
    if vat_rate is not None and (monthly is None or setup is None):
        factor = 1 + vat_rate / 100
        # A quote's published pair takes precedence over the sales catalog's default VAT rate.
        pairs = ((unsigned_int(price.get(net)), unsigned_int(price.get(gross)))
                 for net, gross in (("monthly", "monthlyVat"), ("setup", "setupVat")))
        if all(abs(gross - net * factor) <= 1 for net, gross in pairs if net is not None and gross is not None):
            converted = []
            if monthly is None and gross_monthly is not None:
                monthly = ovh_money(gross_monthly, factor)
                tax = "未税"
                converted.append("月租")
            if monthly is not None and setup is None and gross_setup is not None:
                setup = ovh_money(gross_setup, factor)
                converted.append("安装费")
            if converted:
                tax_note = f"{'、'.join(converted)}按目录 VAT {vat_rate:f}% 换算"
    if monthly is None and gross_monthly is not None:
        monthly = ovh_money(gross_monthly)
        setup = ovh_money(gross_setup)
        tax = "含税"
    return monthly, setup, months, standard_monthly, tax, tax_note


def ovh_nvme(storage, system_storage, row):
    drives = []
    interfaces = []
    for option, field in ((storage, "storageDisks"), (system_storage, "systemStorageDisks")):
        sizes = [int(match[2]) for match in re.finditer(r"(\d+)x(\d+)nvme", option, re.IGNORECASE)
                 for _ in range(int(match[1]))]
        if not sizes:
            groups = array(row.get(field) or [])
            interfaces.extend((group.get("interface") or "").casefold() for group in groups)
            for group in groups:
                if (group.get("interface") or "").casefold() == "nvme":
                    capacity = unsigned_int(group.get("capacityGB"))
                    count = unsigned_int(group.get("number"))
                    if not capacity or not count:
                        return None, ()
                    sizes.extend([capacity] * count)
        drives.extend(sizes)
    if drives:
        return sum(drives), tuple(sorted(drives))
    details = row.get("storageDetails") or {}
    kind = (details.get("type") or "").casefold()
    if "nvme" in kind and not any(other in kind for other in ("sata", "hdd")):
        return unsigned_int(details.get("totalGB")), ()
    descriptions = f"{kind} {storage} {system_storage}"
    if "nvme" not in descriptions and (
        (interfaces and all(interface in {"hdd", "sas", "sata"} for interface in interfaces))
        or any(kind_name in descriptions for kind_name in ("hdd", "sas", "sata"))
    ):
        return 0, ()
    return None, ()


def ovh_offers(rows, stock_by_config, plan_suffixes, storefront, *, eco, market=None, monthly_plans=(), vat_rates=None):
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
            ram = int(match[1]) if match else None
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
        for dc in sorted(catalog_sites):
            status = stock_by_config[config].get(dc, "unknown")
            regional = catalog_prices.get(dc) or {}
            if regional.get("planCode") and regional["planCode"].lower() != plan:
                continue
            price = regional or default
            if price.get("planCode") and price["planCode"].lower() != plan:
                continue
            currency = price.get("currency", default.get("currency"))
            currency = label(currency).upper() if currency else None
            rate = vat_rates.get(currency) if vat_rates else None
            monthly, setup, months, standard_monthly, tax, tax_note = ovh_offer_terms(
                row, price, monthly_plan=plan in monthly_plans, vat_rate=rate,
            )
            bandwidth = ovh_included_bandwidth(row, regional, dc, eco=eco)
            contract = f"最低 {months} 个月" if months is not None else None
            if months == 1:
                contract = "按月续订"
            stock, delivery = ovh_stock(status)
            offer = Offer(
                id=stable_id(plan, memory, storage, system_storage, dc), model=label(row["name"]),
                cpu=cpu, cpu_performance="，".join(performance) or None,
                ram_gib=int(ram) if ram is not None else None, nvme_gb=nvme_gb,
                nvme_drives_gb=nvme_drives, currency=currency,
                monthly_cents=monthly, setup_cents=setup, tax=tax, tax_note=tax_note,
                contract=contract, datacenter=dc, stock=stock, delivery=delivery, url=storefront,
                bandwidth_mbps=bandwidth, min_contract_months=months, standard_monthly=standard_monthly,
                source="eco" if eco else "bare_metal", market=market,
            )
            previous = offers.get(offer.id)
            if previous is None:
                offers[offer.id] = offer
                continue
            rank = (not offer.standard_monthly, offer.currency is None, offer.monthly_cents is None, offer.tax != "未税")
            previous_rank = (not previous.standard_monthly, previous.currency is None, previous.monthly_cents is None,
                             previous.tax != "未税")
            if rank < previous_rank or (
                rank == previous_rank and offer.currency is not None and offer.currency == previous.currency
                and offer.monthly_cents is not None and offer.monthly_cents < previous.monthly_cents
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
    markets = (subsidiary,) if isinstance(subsidiary, str) else subsidiary
    markets = tuple(dict.fromkeys(market.strip().upper() for market in markets))
    catalogs = ("eco", "baremetalServers")
    with ThreadPoolExecutor(max_workers=min(5, 1 + 3 * len(markets))) as pool:
        availability = pool.submit(get_json, f"{OVH_URL}/dedicated/server/datacenter/availabilities", timeout=OVH_TIMEOUT)
        futures = {(market, catalog): pool.submit(list, ovh_catalog_rows(catalog, market))
                   for market in markets for catalog in catalogs}
        futures.update({(market, "eco 合约与税率"): pool.submit(ovh_eco_terms, market) for market in markets})
        try:
            stock, plan_suffixes = ovh_stock_index(availability.result())
        except RequestFailed as error:
            raise RequestFailed(f"OVHcloud 库存：{error}", status=error.status) from error
        if not stock:
            raise RequestFailed("OVHcloud 库存未返回可解析的配置")
        rows = {}
        for (market, catalog), future in futures.items():
            try:
                rows[market, catalog] = future.result()
            except RequestFailed as error:
                raise RequestFailed(f"OVHcloud {market} {catalog} 定价目录：{error}", status=error.status) from error
            except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as error:
                raise RequestFailed(f"OVHcloud {market} {catalog} 定价目录格式异常") from error

    offers = {}
    seen_quotes = set()
    for market in markets:
        locale = OVH_LOCALES.get(market, "en")
        monthly_plans, vat_rates = rows[market, "eco 合约与税率"]
        market_offers = ovh_offers(rows[market, "eco"], stock, plan_suffixes,
                                   f"https://eco.ovhcloud.com/{locale}/", eco=True, market=market,
                                   monthly_plans=monthly_plans, vat_rates=vat_rates)
        market_offers.update(ovh_offers(rows[market, "baremetalServers"], stock, plan_suffixes,
                                        f"https://www.ovhcloud.com/{locale}/bare-metal/", eco=False, market=market,
                                        vat_rates=vat_rates))
        if not market_offers:
            raise RequestFailed(f"OVHcloud {market} 库存与定价目录未匹配到可解析的配置")
        for offer in market_offers.values():
            quote = offer.id, offer.currency
            if quote in seen_quotes:
                continue
            seen_quotes.add(quote)
            # The first subsidiary keeps its existing inventory IDs. Secondary
            # prices have their own history so market changes cannot look like discounts.
            if market != markets[0]:
                offer = replace(offer, id=stable_id(offer.id, market))
            offers[offer.id] = offer
    return offers
