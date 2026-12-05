import unittest
from unittest.mock import patch

from radar import providers


class ProviderDriveTests(unittest.TestCase):
    def test_hetzner_reports_each_nvme_drive(self):
        row = {
            "Id": 400,
            "Hardware": {
                "CPU": {"Name": "Intel Core i5-12500"},
                "RAM": {"Size": 64, "SizeUnit": "GB"},
                "Storage": {"Details": {"nvme": [1024, 960], "sata": [2000]}},
            },
            "Prices": {"monthly": {"EUR": 42}},
            "Details": {"Datacenter": {"Name": "FSN1-DC8"}},
        }
        with patch("radar.providers.get_json", return_value={"server": [row]}):
            offer, = providers.hetzner("EUR").values()

        self.assertEqual(offer.nvme_drives_gb, (960, 1024))
        self.assertEqual(offer.nvme_gb, 1984)

    def test_scaleway_preserves_raw_total_and_normalizes_memory_per_module(self):
        row = {
            "id": "first", "name": "EM-B", "stock": "available", "subscription_period": "monthly",
            "price_per_month": {"currency_code": "EUR", "units": "149"},
            "cpus": [{"name": "AMD EPYC 7232P"}],
            "memories": [{"capacity": "32000000000"}, {"capacity": str(32 * 1024**3)}],
            "disks": [{"type": "NVMe SSD", "capacity": "1024700000000"},
                      {"type": "SATA SSD", "capacity": "2000000000000"},
                      {"type": "NVMe SSD", "capacity": "960700000000"}],
        }
        data = {"offers": [row], "total_count": 1}
        with patch("radar.providers.get_json", return_value=data):
            offer, = providers.scaleway(("fr-par-1",), "").values()

        self.assertEqual(offer.ram_gib, 64)
        self.assertEqual(offer.nvme_drives_gb, (960, 1024))
        self.assertEqual(offer.nvme_gb, 1985)

    def test_ovh_reports_both_main_and_system_option_drives_once(self):
        offer = self.ovh_offer(
            "hybridsoftraid-1x1920nvme-2x8000sas", "softraid-2x960nvme-system",
            {
                "storageDisks": [{"capacityGB": 1920, "interface": "NVMe", "number": 1}],
                "systemStorageDisks": [{"capacityGB": 960, "interface": "NVMe", "number": 2}],
            },
        )
        self.assertEqual((offer.nvme_gb, offer.nvme_drives_gb), (3840, (960, 960, 1920)))

    def test_ovh_reads_structured_drive_groups_when_codes_have_no_sizes(self):
        offer = self.ovh_offer(
            "custom-main", "custom-system",
            {
                "storageDisks": [{"capacityGB": 1920, "interface": "NVMe", "number": 2}],
                "systemStorageDisks": [{"capacityGB": 480, "interface": "SATA", "number": 2}],
            },
        )
        self.assertEqual((offer.nvme_gb, offer.nvme_drives_gb), (3840, (1920, 1920)))

    def test_ovh_keeps_aggregate_storage_without_inventing_drive_sizes(self):
        offer = self.ovh_offer("custom-main", "", {"storageDetails": {"type": "NVMe", "totalGB": 2048}})
        self.assertEqual((offer.nvme_gb, offer.nvme_drives_gb), (2048, ()))

    def test_ovh_combines_option_code_and_structured_drive_counts(self):
        offer = self.ovh_offer("softraid-2x960nvme", "custom-system", {
            "systemStorageDisks": [{"capacityGB": 960, "interface": "NVMe", "number": 2}],
        })
        self.assertEqual((offer.nvme_gb, offer.nvme_drives_gb), (3840, (960, 960, 960, 960)))

    def ovh_offer(self, storage, system_storage, fields):
        row = {
            "planCode": "test-v1", "name": "TEST-1", "cpu": "Intel Core i5-12500",
            "defaultAddons": {
                "memory": {"planCode": "ram-64g"},
                "storage": {"planCode": storage},
                "systemStorage": {"planCode": system_storage},
            },
            "datacenters": ["GRA"], "price": {"currency": "EUR", "monthly": 5_000_000_000},
            **fields,
        }
        config = ("test-v1", "ram-64g", storage, system_storage)
        offer, = providers.ovh_offers([row], {config: {"gra": "1h"}}, {}, "https://www.ovhcloud.com/",
                                      eco=False).values()
        return offer
