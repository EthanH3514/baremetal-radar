from copy import deepcopy
from dataclasses import replace
import gzip
from io import BytesIO
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from radar import providers, state, telegram
from radar.__main__ import deliver, run_monitor
from radar.http import RequestFailed, json_request
from radar.model import Filters, Offer, load_config


TIME = "2026-12-06T04:03:00+00:00"
RULES = Filters("EUR", 10_000, 32, 480, (), ())
OFFER = Offer("sample", "Sample", "AMD Ryzen", 64, 960, 9000, "EUR", 0,
              None, "gra", "available", None, "https://www.ovhcloud.com/fr/bare-metal/")


class ProviderTests(unittest.TestCase):
    @patch("radar.providers.get_json")
    def test_hetzner_nested_auction_and_grouping(self, get):
        row = {
            "Id": 400, "Hardware": {"CPU": {"Name": "AMD Ryzen"},
                "RAM": {"Size": 65536, "SizeUnit": "GB", "ecc": True},
                "Storage": {"Details": {"nvme": [480, 480], "sata": [1024]}}},
            "Prices": {"monthly": {"EUR": 42.5}, "setup": {"EUR": 0}},
            "IPPrices": {"Amount": 1, "monthly": {"EUR": 1.70}},
            "Details": {"Datacenter": {"Name": "FSN1-DC8"}},
        }
        cheaper = deepcopy(row)
        cheaper["Id"] = 401
        cheaper["Prices"]["monthly"]["EUR"] = 40
        get.return_value = {"server": [row, cheaper]}
        offers = providers.hetzner("EUR")
        get.assert_called_once_with(providers.HETZNER_URL)
        self.assertEqual(len(offers), 1)
        offer, = offers.values()
        self.assertEqual((offer.ram_gib, offer.nvme_gb, offer.monthly_cents), (64, 960, 4170))
        self.assertTrue(offer.url.endswith("?freetext=401"))
        self.assertEqual((offer.setup_cents, offer.delivery), (0, "通常 1 个工作日内"))
        self.assertIn("无最低合约期", offer.contract)
        self.assertEqual((offer.bandwidth_mbps, offer.min_contract_months, offer.source),
                         (1000, 0, "server_auction"))

        cheaper["IPPrices"].pop("monthly")
        offer, = providers.hetzner("EUR").values()
        self.assertEqual(offer.monthly_cents, 4420)
        self.assertTrue(offer.url.endswith("?freetext=400"))

    def test_scaleway_pagination_capacity_money_and_stock(self):
        row = {
            "id": "first", "name": "EM-A", "stock": "low", "subscription_period": "monthly", "enable": True,
            "bandwidth": "1000000000", "max_bandwidth": "25000000000", "private_bandwidth": "10000000000",
            "price_per_month": {"currency_code": "EUR", "units": "49", "nanos": 990000000},
            "fee": {"currency_code": "EUR", "units": "10"},
            "cpus": [{"name": "AMD Ryzen", "core_count": 8, "thread_count": 16, "benchmark": "18000"}],
            "memories": [{"capacity": str(32 * 1024**3)}] * 2,
            "disks": [{"type": "NVMe SSD", "capacity": "480000000000"},
                      {"type": "SATA SSD", "capacity": "500000000000"}],
        }
        pages = [{"total_count": 2, "offers": [row]},
                 {"total_count": 2, "offers": [{**row, "id": "second", "name": "EM-B", "stock": "empty"}]}]
        with patch("radar.providers.get_json", side_effect=pages) as get:
            offers = providers.scaleway(("fr-par-2",), "example")
        first, second = offers.values()
        self.assertEqual(first.cpu_performance, "8 核 / 16 线程，厂商基准 18000")
        self.assertEqual((first.stock, second.stock), ("low", "unavailable"))
        self.assertEqual((first.ram_gib, first.nvme_gb, first.monthly_cents, first.setup_cents), (64, 480, 4999, 1000))
        self.assertEqual((first.bandwidth_mbps, first.min_contract_months, first.source), (1000, 0, "elastic_metal"))
        args, kwargs = get.call_args
        self.assertEqual(parse_qs(urlsplit(args[0]).query)["page"], ["2"])
        self.assertEqual(kwargs["headers"], {"X-Auth-Token": "example"})

    @patch("radar.providers.get_json", return_value={"total_count": 1, "offers": []})
    def test_scaleway_rejects_partial_page(self, _get):
        with self.assertRaises(RequestFailed):
            providers.scaleway(("fr-par-1",), "")

    def test_scaleway_rejects_a_changing_page_total(self):
        pages = [{"total_count": 2, "offers": [{"id": "first"}]}, {"total_count": 1, "offers": []}]
        with patch("radar.providers.get_json", side_effect=pages), self.assertRaises(RequestFailed):
            list(providers.scaleway_zone("fr-par-1", ""))

    @patch("radar.providers.get_json")
    def test_ovh_joins_exact_options_across_catalog_pages(self, get):
        row = {
            "planCode": "abc-v1-syd", "name": "RISE-1", "cpu": "AMD Ryzen",
            "cpuDetails": {"cores": 8, "threads": 16, "score": 5000},
            "ram": {"planCode": "ram-32g-abc-v1"}, "storage": {"planCode": "raid-2x480nvme-abc-hardware"},
            "storageDetails": {"totalGB": 960, "type": "SSD NVMe"},
            "price": {"currency": "EUR", "monthly": 5_000_000_000, "setup": 500_000_000},
            "pricesByDatacenter": {"gra": {"monthly": 4_999_000_000, "setup": 400_000_000,
                                          "setupPromotion": {"discountedSetup": 0}}},
        }
        baremetal = {**row, "planCode": "def", "name": "ADVANCE-1", "storage": "2 x 480 GB NVMe",
                     "minCommitment": 0,
                     "defaultAddons": {"memory": {"planCode": "ram-32g-def"},
                                       "storage": {"planCode": "raid-2x480nvme-def"}}}
        stock = {"planCode": row["planCode"], "server": "abc-hardware", "memory": "ram-32g", "storage": "raid-2x480nvme",
                 "datacenters": [{"datacenter": "gra", "availability": "72H"}]}
        def query(url, *, timeout):
            if "/formatted/eco?" in url:
                offset = parse_qs(urlsplit(url).query)["offset"]
                variant = row if offset == ["0"] else {**row, "planCode": "no-quote"}
                return {"total": 2, "references": [{"basePlanCode": variant["planCode"], "name": row["name"],
                                                     "variantCount": 1, "variants": [variant]}]}
            if "/formatted/baremetalServers?" in url:
                return {"total": 1, "servers": [baremetal]}
            if "/public/eco?" in url:
                return {"plans": [{"planCode": row["planCode"], "pricings": [
                    {"mode": "default", "capacities": ["renew"], "intervalUnit": "month", "interval": 1,
                     "commitment": 0},
                ]}]}
            return [stock, {**stock, "storage": "raid-2x2hdd",
                            "datacenters": [{"datacenter": "lon", "availability": "1H-high"}]},
                    {**stock, "planCode": "def"}]

        get.side_effect = query
        offers = providers.ovhcloud("FR")
        self.assertEqual(len(offers), 2)
        for offer in offers.values():
            self.assertEqual((offer.datacenter, offer.stock, offer.delivery), ("gra", "orderable", "约 72 小时"))
            self.assertEqual((offer.monthly_cents, offer.setup_cents), (4999, 400))
            self.assertEqual(offer.min_contract_months, 1)
        self.assertEqual({offer.model: offer.contract for offer in offers.values()},
                         {"RISE-1": "按月续订", "ADVANCE-1": "按月续订"})
        eco_queries = [parse_qs(urlsplit(call.args[0]).query)
                       for call in get.call_args_list if "/formatted/eco?" in call.args[0]]
        self.assertEqual([query["offset"] for query in eco_queries], [["0"], ["1"]])
        self.assertTrue(all(query["availability"] == ["all"] and query["groupBy"] == ["reference"]
                            for query in eco_queries))
        self.assertEqual(providers.ovh_stock("unexpected"), ("unknown", None))

    @patch("radar.providers.get_json")
    def test_ovh_uses_subsidiary_quotes_and_fastest_available_stock(self, get):
        stock = {
            "planCode": "26sds01-v1", "memory": "ram-32g-ecc-3200",
            "storage": "hybridsoftraid-1x512nvme-2x8000sas",
            "systemStorage": "softraid-2x480nvme-system",
        }
        row = {
            "planCode": stock["planCode"], "name": "SDS-1", "cpuDetails": {"model": "Intel Xeon"},
            "defaultAddons": {part: {"planCode": stock[part]} for part in ("memory", "storage", "systemStorage")},
            "datacenters": ["GRA", "RBX"],
            "pricesByDatacenter": {
                "GRA": {"monthly": 6_000_000_000, "setup": 3_000_000_000, "planCode": "26sds01-v1"},
                "LON": {"monthly": 1_000_000_000, "planCode": "26sds02-v1"},
            },
            "price": {"currency": "EUR", "monthly": 5_000_000_000, "setupPromotion": {"discountedSetup": 0}},
        }
        def query(url, *, timeout):
            if "/formatted/eco?" in url:
                return {"total": 0, "references": []}
            if "/formatted/baremetalServers?" in url:
                return {"total": 1, "count": 1, "servers": [row]}
            if "/public/eco?" in url:
                return {"plans": []}
            return [{**stock, "datacenters": [{"datacenter": dc, "availability": "1H-low"}
                                             for dc in ("gra", "rbx", "lon", "sgp")]},
                    {**stock, "datacenters": [{"datacenter": "gra", "availability": "72H"}]}]

        get.side_effect = query

        offers = {offer.datacenter: offer for offer in providers.ovhcloud("FR").values()}

        self.assertEqual(offers.keys(), {"gra", "rbx"})
        self.assertEqual((offers["gra"].stock, offers["gra"].delivery), ("low", "约 1 小时"))
        self.assertEqual((offers["gra"].monthly_cents, offers["gra"].setup_cents), (6000, 3000))
        self.assertEqual((offers["rbx"].monthly_cents, offers["rbx"].setup_cents), (5000, None))
        self.assertEqual((offers["gra"].ram_gib, offers["gra"].nvme_gb), (32, 1472))

    def test_ovh_rejects_a_repeated_catalog_page(self):
        row = {"planCode": "26sds01-v1"}
        page = {"total": 2, "count": 1, "servers": [row]}
        with patch("radar.providers.get_json", side_effect=[page, page]), self.assertRaises(RequestFailed):
            list(providers.ovh_catalog_rows("baremetalServers", "FR"))

    def test_ovh_eco_flattens_all_variants_in_a_reference(self):
        row = {"planCode": "26sk01-v1", "bandwidthAddon": {"planCode": "bw-1000"},
               "vrackAddon": {"planCode": "vrack-1000"}}
        variants = [row, {**row, "bandwidthAddon": {"planCode": "bw-2000"}},
                    {**row, "vrackAddon": {"planCode": "vrack-2000"}}]
        group = {"basePlanCode": "26sk01", "name": "KS-1", "variantCount": 3, "variants": variants}
        page = {"total": 1, "count": 1, "references": [group]}
        with patch("radar.providers.get_json", return_value=page):
            self.assertEqual(list(providers.ovh_catalog_rows("eco", "FR")), variants)
            group["variantCount"] = 4
            with self.assertRaises(RequestFailed):
                list(providers.ovh_catalog_rows("eco", "FR"))


class StateTests(unittest.TestCase):
    def setUp(self):
        self.state = state.new_state()

    def update(self, offer=OFFER, timestamp=TIME):
        offers = {offer.id: offer} if offer else {}
        state.update_inventory(self.state, "ovhcloud", offers, RULES, timestamp)

    def test_filters_include_exact_thresholds(self):
        _, zones, subsidiary = load_config(Path("radar.toml"))
        self.assertEqual((len(zones), subsidiary), (6, "FR"))
        self.assertTrue(RULES.matches(replace(OFFER, monthly_cents=10_000, ram_gib=32, nvme_gb=480)))
        self.assertFalse(RULES.matches(replace(OFFER, currency="USD")))
        self.assertFalse(RULES.matches(replace(OFFER, nvme_gb=479)))
        self.assertTrue(replace(RULES, datacenters=("gra",), cpu_contains=("ryzen",)).matches(OFFER))

    def test_raid0_requires_two_real_drives_and_uses_stripe_capacity(self):
        rules = replace(RULES, min_ram_gib=64, min_nvme_gb=1920, nvme_raid0=True)
        striped = replace(OFFER, nvme_gb=2420, nvme_drives_gb=(960, 500, 960))
        self.assertEqual(striped.nvme_raid0_gb, 1920)
        self.assertTrue(rules.matches(striped))
        self.assertFalse(rules.matches(replace(striped, ram_gib=63)))
        self.assertFalse(rules.matches(replace(striped, nvme_drives_gb=(1920,))))
        self.assertFalse(rules.matches(replace(striped, nvme_drives_gb=())))
        self.assertFalse(rules.matches(replace(striped, nvme_drives_gb=(1920, 500))))

    def test_cpu_model_list_preserves_suffixes_and_accepts_vendor_spelling(self):
        rules = replace(RULES, cpu_models=("i5-10400", "e-2386g", "ryzen 7 3700x", "ryzen 5 3600"))
        self.assertTrue(rules.matches(replace(OFFER, cpu="Intel Core i5-10400 @ 2.90 GHz")))
        self.assertTrue(rules.matches(replace(OFFER, cpu="Intel Xeon-E 2386G 6c / 12t")))
        self.assertTrue(rules.matches(replace(OFFER, cpu="AMD Ryzen 7 3700X")))
        self.assertFalse(rules.matches(replace(OFFER, cpu="Intel Core i5-10400T")))
        self.assertFalse(rules.matches(replace(OFFER, cpu="AMD Ryzen 7 3700")))
        self.assertFalse(rules.matches(replace(OFFER, cpu="Intel Xeon E5-2620 at 3600 MHz")))

    def test_raid0_is_recorded_for_notifications_and_round_trips(self):
        self.update(replace(OFFER, nvme_gb=1920, nvme_drives_gb=(960, 960)))
        row = self.state["inventory"]["ovhcloud"]["sample"]
        self.assertEqual(row["nvme_drives_gb"], [960, 960])
        self.assertEqual(row["nvme_raid0_gb"], 1920)
        self.assertIn("RAID 0 估算：1920 GB", next(telegram.batches(self.state))[1])

    def test_initial_then_price_drop_restock_and_requalification(self):
        self.update()
        pending = self.state["pending"]
        self.assertEqual(pending["ovhcloud:sample"]["kind"], "initial")
        pending.clear()
        self.update()
        self.assertFalse(pending)
        self.update(replace(OFFER, monthly_cents=8000))
        self.assertEqual(pending["ovhcloud:sample"]["previous_cents"], 9000)
        self.assertIn("90.00 EUR → 80.00 EUR", next(telegram.batches(self.state))[1])
        self.update(replace(OFFER, monthly_cents=9500))
        self.assertFalse(pending)
        self.update(replace(OFFER, stock="unavailable"))
        self.assertFalse(pending)
        self.update()
        self.assertEqual(pending["ovhcloud:sample"]["kind"], "restock")
        self.update(replace(OFFER, monthly_cents=11000))
        self.update()
        self.assertEqual(pending["ovhcloud:sample"]["kind"], "new")

    def test_outage_preserves_inventory_and_defers_queued_offers(self):
        self.update()
        for _ in range(5):
            state.provider_failed(self.state, "ovhcloud", "HTTP 503", TIME)
        self.assertEqual(self.state["inventory"]["ovhcloud"]["sample"]["stock"], "available")
        self.assertEqual(self.state["providers"]["ovhcloud"]["failures"], 3)
        self.assertEqual(self.state["sequence"], 2)
        keys, content = next(telegram.batches(self.state))
        self.assertEqual(keys, ["health:ovhcloud"])
        self.assertIn("监控异常", content)
        self.update()
        _, content = next(telegram.batches(self.state))
        self.assertIn("监控恢复", content)
        self.assertIn("首次扫描", content)

    def test_unknown_stock_does_not_duplicate_known_available(self):
        self.update()
        self.state["pending"].clear()
        self.update(replace(OFFER, stock="unknown"))
        self.update()
        self.assertFalse(self.state["pending"])
        self.update(None)
        self.assertEqual(self.state["inventory"]["ovhcloud"]["sample"]["stock"], "unlisted")
        self.update()
        self.assertEqual(self.state["pending"]["ovhcloud:sample"]["kind"], "restock")

    def test_unchanged_state_throttles_heartbeat_and_trims_history(self):
        self.update()
        previous = deepcopy(self.state)
        timestamp = "2026-12-06T04:08:00+00:00"
        self.update(timestamp=timestamp)
        self.assertFalse(state.should_save(previous, self.state, timestamp))
        self.assertTrue(state.should_save(previous, self.state, "2026-12-06T05:03:00+00:00"))
        state.trim_history(self.state, "2027-01-07T00:00:00+00:00")
        self.assertEqual((self.state["prices"], self.state["events"]), ([], []))

    def test_telegram_failure_remains_pending_and_retry_can_finish(self):
        self.update()
        sender = Mock()
        store = Mock()
        sender.send.side_effect = [RequestFailed("HTTP 500"), None]
        self.assertFalse(deliver(store, self.state, sender))
        self.assertFalse(self.state["sent"])
        self.assertEqual(len(self.state["pending"]), 1)
        store.save.assert_not_called()
        self.assertTrue(deliver(store, self.state, sender))
        self.assertFalse(self.state["pending"])
        self.assertEqual(self.state["sent"][0]["kind"], "initial")
        store.save.assert_called_once()

    @patch("radar.__main__.collect", return_value=[("ovhcloud", {OFFER.id: OFFER}, None)])
    @patch("radar.__main__.StateBranch")
    @patch("radar.__main__.Telegram")
    def test_monitor_persists_pending_before_telegram_and_success_after(self, telegram_type, branch_type, _collect):
        store = branch_type.return_value
        store.load.return_value = self.state
        snapshots = []
        store.save.side_effect = lambda state: snapshots.append(deepcopy(state))

        def assert_durable_outbox(_message):
            self.assertEqual(len(snapshots), 1)
            self.assertEqual(len(snapshots[0]["pending"]), 1)
            self.assertFalse(snapshots[0]["sent"])

        telegram_type.return_value.send.side_effect = assert_durable_outbox
        self.assertEqual(run_monitor((RULES, (), "FR")), 0)
        self.assertEqual(len(snapshots), 2)
        self.assertFalse(snapshots[1]["pending"])
        self.assertEqual(len(snapshots[1]["sent"]), 1)


class TelegramTests(unittest.TestCase):
    @patch("radar.telegram.time.sleep")
    @patch("radar.telegram.telegram_request")
    def test_send_retries_rate_limit_and_requires_message_id(self, request, sleep):
        with patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "0:fixture", "TELEGRAM_CHAT_ID": "-100"}):
            sender = telegram.Telegram()
        request.side_effect = [RequestFailed("HTTP 429", status=429, retry_after=2, transient=True), {"message_id": 1}]
        sender.send("测试")
        sleep.assert_called_once_with(2)
        self.assertEqual(request.call_args.args[1], "sendMessage")
        self.assertEqual(request.call_args.args[2]["parse_mode"], "HTML")
        self.assertEqual(request.call_args.args[2]["link_preview_options"], {"is_disabled": True})
        request.side_effect = None
        request.return_value = {"chat": {"id": -100}}
        with self.assertRaises(RequestFailed):
            sender.send("测试")

    @patch("radar.http.build_opener")
    def test_network_errors_never_expose_request_url(self, opener):
        url = "https://api.telegram.org/bot0:fixture/sendMessage"
        opener.return_value.open.side_effect = OSError(url)
        with self.assertRaises(RequestFailed) as error:
            json_request(url, body={"text": "测试"})
        self.assertNotIn("fixture", str(error.exception))
        self.assertTrue(error.exception.transient)

    @patch("radar.http.build_opener")
    def test_http_decodes_gzip_json(self, opener):
        body = BytesIO(gzip.compress(b'{"offers":[1]}'))
        body.headers = {"Content-Encoding": "gzip"}
        opener.return_value.open.return_value = body
        self.assertEqual(json_request("https://example.test/"), {"offers": [1]})


class GitStateTests(unittest.TestCase):
    def test_snapshot_branch_initialization_history_and_stale_writer(self):
        with TemporaryDirectory() as directory:
            def git(*args):
                return subprocess.run(["git", *args], cwd=directory, check=True, capture_output=True).stdout

            git("init", "--bare", "remote.git")
            git("init", "-b", "main", "work")
            git("-C", "work", "remote", "add", "origin", "../remote.git")
            git("-C", "work", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                "commit", "--allow-empty", "-m", "Source commit")
            git("-C", "work", "push", "origin", "main")
            source = git("-C", "remote.git", "rev-parse", "main")
            work = Path(directory, "work")
            store = state.StateBranch(work)
            current = store.load()
            store.save(current)
            stale = state.StateBranch(work)
            self.assertEqual(stale.load(), current)
            before = store.head
            store.save(current)
            self.assertEqual(store.head, before)
            current["sequence"] = 1
            store.save(current)
            self.assertNotEqual(store.head, before)
            self.assertEqual(git("-C", "remote.git", "rev-list", "--count", "state").strip(), b"1")
            self.assertEqual(git("-C", "remote.git", "rev-parse", "main"), source)
            self.assertEqual(git("-C", "remote.git", "ls-tree", "--name-only", "state").strip(), b"state.json")
            with self.assertRaises(RuntimeError):
                stale.save({**current, "sequence": 2})
            self.assertEqual(state.StateBranch(work).load(), current)
