import unittest
from unittest.mock import patch

from radar import providers
from radar.hetzner_regular import _offers


class ProviderQualityTests(unittest.TestCase):
    def test_auction_preserves_incomplete_hardware_and_ipv4_quote(self):
        row = {
            "Id": 400,
            "Hardware": {"CPU": {"Name": "Intel Core i5-12500"}},
            "Prices": {"monthly": {"EUR": "42"}},
            "IPPrices": {"Amount": 1},
            "Details": {"Datacenter": {"Name": "FSN1-DC8"}},
        }
        with patch("radar.providers.get_json", return_value={"server": [row]}):
            offer, = providers.hetzner("EUR").values()

        self.assertEqual((offer.ram_gib, offer.nvme_gb, offer.monthly_cents), (None, None, None))
        self.assertEqual((offer.setup_cents, offer.stock), (0, "available"))
        self.assertIsNone(offer.first_three_months_cents)

    def test_auction_includes_reported_ipv4_setup(self):
        row = {
            "Prices": {"monthly": {"EUR": "42"}, "setup": {"EUR": "10"}},
            "IPPrices": {"Amount": 1, "monthly": {"EUR": "1.70"}, "setup": {"EUR": "3.20"}},
        }
        self.assertEqual(providers.hetzner_auction_price(row, "EUR"), (4370, 1320))

    def test_standard_normalizes_binary_disk_sizes_then_rounds_raid_total(self):
        variant = {
            "Name": "EX63-1", "ProductID": "ROBOT_1729", "CheckAvailability": True,
            "Items": [
                {"Type": "RAM", "Size": 32, "SizeUnit": "GiB", "Amount": 2},
                {"Type": "Drive", "DriveType": "NVMe", "Size": 1, "SizeUnit": "TiB", "Amount": 2},
                {"Type": "Drive", "DriveType": "SATA", "Size": 4, "SizeUnit": "TB", "Amount": 1},
            ],
            "Locations": [{"Datacenter": "FSN1"}],
        }
        config = {
            "Name": "EX63", "Processing": {"CPU": {"Name": "Intel Core Ultra 7 265"}},
            "Variations": {"Items": [variant]},
            "Network": {"Items": [{"Name": "2.5 Gbit/s uplink", "Default": True}]},
        }
        products = {"ROBOT_1729": {"locations": [{"datacenter": "FSN1"}]}}
        offer, = _offers("ex63", config, products, {"ROBOT_1729": {"fsn1"}}, "EUR")

        self.assertEqual((offer.nvme_gb, offer.nvme_drives_gb, offer.nvme_raid0_gb), (2199, (1099, 1099), 2199))
        self.assertEqual((offer.monthly_cents, offer.setup_cents), (None, None))
        self.assertEqual((offer.stock, offer.delivery, offer.bandwidth_mbps), ("selectable", None, 2500))

    def test_scaleway_explicit_and_unknown_stock_with_incomplete_metadata(self):
        rows = [
            {"name": "EM-1", "id": "a", "stock": "available", "enable": False},
            {"name": "EM-2", "id": "b", "enable": True},
            {"name": "EM-3", "id": "c", "stock": "low"},
        ]
        for row in rows:
            row.update(subscription_period="monthly", cpus=[{"name": "AMD EPYC 7232P"}],
                       fee={"currency_code": "EUR"}, price_per_month={"currency_code": "EUR"})
        with patch("radar.providers.get_json", return_value={"offers": rows, "total_count": len(rows)}):
            offers = tuple(providers.scaleway(("fr-par-1",), "").values())

        self.assertEqual([offer.stock for offer in offers], ["unavailable", "unknown", "low"])
        for offer in offers:
            self.assertEqual((offer.ram_gib, offer.nvme_gb, offer.bandwidth_mbps), (None, None, None))
            self.assertEqual((offer.monthly_cents, offer.setup_cents), (None, None))

    def test_scaleway_preserves_zero_fee_and_rounds_raid_from_bytes(self):
        row = {
            "name": "EM-1", "id": "a", "stock": "available", "subscription_period": "monthly",
            "cpus": [{"name": "AMD EPYC 7232P"}],
            "memories": [{"capacity": str(64 * 1024**3)}],
            "disks": [{"capacity": "1024700000000", "type": "NVMe SSD"}] * 2,
            "price_per_month": {"currency_code": "EUR", "units": 80},
            "fee": {"currency_code": "EUR", "units": 0},
        }
        with patch("radar.providers.get_json", return_value={"offers": [row], "total_count": 1}):
            offer, = providers.scaleway(("fr-par-1",), "").values()

        self.assertEqual((offer.nvme_gb, offer.nvme_drives_gb, offer.nvme_raid0_gb), (2049, (1024, 1024), 2049))
        self.assertEqual(offer.setup_cents, 0)

        row["fee"] = {"currency_code": "USD", "units": 10}
        with patch("radar.providers.get_json", return_value={"offers": [row], "total_count": 1}):
            offer, = providers.scaleway(("fr-par-1",), "").values()
        self.assertIsNone(offer.setup_cents)
