import unittest
from unittest.mock import patch

from radar.hetzner_regular import HETZNER_AVAILABILITY, HETZNER_CONFIG, HETZNER_PRICES, hetzner_regular
from radar.http import RequestFailed


def variant(name, product, ram, drive_size, unit):
    return {
        "Name": name,
        "ProductID": product,
        "CheckAvailability": True,
        "Items": [
            {"Type": "RAM", "Amount": 2, "Size": ram // 2, "SizeUnit": "GB"},
            {"Type": "Drive", "DriveType": "NVMe", "Amount": 2, "Size": drive_size, "SizeUnit": unit},
        ],
        "Locations": [{"Datacenter": "FSN1"}, {"Datacenter": "HEL1"}],
    }


def config(model, cpu, *variants):
    return {
        "Name": model,
        "Processing": {"CPU": {"Name": cpu}},
        "Variations": {"Items": variants},
        "Network": {"Items": [
            {"Name": "10 Gbit Uplink", "Default": False},
            {"Name": "1 Gbit Uplink unlimited", "Default": True},
        ]},
    }


def location(site, monthly, setup, *, usd=None, active=True):
    return {
        "active": active,
        "datacenter": site,
        "prices": {
            "monthly": {"EUR": monthly, "USD": usd},
            "setup": {"EUR": setup},
            "hourly": {"EUR": "0.2359"},
        },
    }


class HetznerRegularTests(unittest.TestCase):
    def setUp(self):
        # Hardware, EUR prices, and product IDs follow Hetzner's storefront.
        self.feeds = {
            HETZNER_AVAILABILITY: {"1729+1266": ["FSN1"], "17210": ["FSN1"]},
            HETZNER_CONFIG.format(model="EX63"): config(
                "EX63", "Intel® Core™ Ultra 7 265",
                variant("EX63-1", "ROBOT_1729", 64, 1, "TB"),
                variant("EX63-1-LTD", "ROBOT_1732", 64, 1, "TB"),
            ),
            HETZNER_CONFIG.format(model="AX102"): config(
                "AX102", "AMD Ryzen™ 9 7950X3D",
                variant("AX102-1", "ROBOT_1721", 128, 1.92, "TB"),
            ),
            HETZNER_PRICES: {"products": {
                "ROBOT_1729": {"locations": [
                    location("FSN1", "147.30", "74.00", usd="166.90"),
                    location("HEL1", "147.30", "74.00", active=False),
                    location("ALL", "150.00", "80.00"),
                ]},
                "ROBOT_1732": {"locations": [location("ALL", "97.30", "39.00")]},
                "ROBOT_1721": {"locations": [location("FSN1", "257.30", "129.00")]},
            }},
        }

    def test_joins_exact_prices_and_storefront_selectability(self):
        with patch("radar.hetzner_regular.get_json", side_effect=self.feeds.__getitem__):
            offers = hetzner_regular("EUR")
        self.assertEqual({offer.model for offer in offers.values()}, {"EX63-1", "AX102-1"})
        ex63 = offers["standard:robot_1729:fsn1"]
        self.assertEqual((ex63.ram_gib, ex63.nvme_gb, ex63.nvme_drives_gb), (64, 2000, (1000, 1000)))
        self.assertEqual((ex63.monthly_cents, ex63.setup_cents, ex63.currency), (14730, 7400, "EUR"))
        self.assertEqual((ex63.stock, ex63.delivery, ex63.source), ("selectable", None, "hetzner_standard"))
        self.assertEqual((ex63.bandwidth_mbps, ex63.min_contract_months), (1000, 0))
        self.assertTrue(ex63.standard_monthly)
        ax102 = offers["standard:robot_1721:fsn1"]
        self.assertEqual((ax102.monthly_cents, ax102.nvme_drives_gb), (25730, (1920, 1920)))
        self.assertEqual(ax102.stock, "unknown")
        self.assertEqual(offers["standard:robot_1729:hel1"].stock, "unavailable")
        self.assertNotIn("standard:robot_1721:hel1", offers)

    def test_preserves_native_currency_and_unknown_setup(self):
        with patch("radar.hetzner_regular.get_json", side_effect=self.feeds.__getitem__):
            offers = hetzner_regular("USD")
        ex63 = offers["standard:robot_1729:fsn1"]
        self.assertEqual((ex63.monthly_cents, ex63.setup_cents, ex63.currency), (16690, None, "USD"))
        self.assertEqual(ex63.min_contract_months, 0)
        self.assertIsNone(offers["standard:robot_1721:fsn1"].monthly_cents)

    def test_known_product_disabled_in_a_location(self):
        self.feeds[HETZNER_AVAILABILITY]["1721"] = ["HEL1"]
        with patch("radar.hetzner_regular.get_json", side_effect=self.feeds.__getitem__):
            offers = hetzner_regular("EUR")
        self.assertEqual(offers["standard:robot_1721:fsn1"].stock, "unavailable")

    def test_errors_when_the_price_join_is_empty(self):
        self.feeds[HETZNER_PRICES]["products"] = {}
        with patch("radar.hetzner_regular.get_json", side_effect=self.feeds.__getitem__):
            with self.assertRaises(RequestFailed):
                hetzner_regular("EUR")
