import unittest

from radar import providers


class OvhProviderTermsTests(unittest.TestCase):
    def test_eco_uses_included_network_and_exact_datacenter_bandwidth(self):
        row = {
            "planCode": "rise-v1", "name": "RISE-1",
            "ram": {"planCode": "ram-64g"}, "storage": {"planCode": "softraid-2x960nvme"},
            "bandwidthMbps": 1000, "bandwidthAddon": {"price": 0},
            "pricesByDatacenter": {
                "gra": {"currency": "EUR", "monthly": 8_000_000_000, "bandwidth": "1 Gbit/s"},
                "sgp": {"currency": "EUR", "monthly": 9_000_000_000, "bandwidth": "500 Mbit/s"},
            },
        }
        paid_variant = {
            **row, "bandwidthMbps": 3000, "bandwidthAddon": {"price": 1_000_000_000},
            "pricesByDatacenter": {
                "gra": {"currency": "EUR", "monthly": 7_000_000_000, "bandwidth": "3 Gbit/s"},
            },
        }
        config = ("rise-v1", "ram-64g", "softraid-2x960nvme", "")
        stock = {config: {"gra": "1h-high", "sgp": "72h"}}

        offers = providers.ovh_offers([paid_variant, row], stock, {}, "https://eco.ovhcloud.com/", eco=True)
        sites = {offer.datacenter: offer for offer in offers.values()}

        self.assertEqual((sites["gra"].bandwidth_mbps, sites["gra"].monthly_cents), (1000, 8000))
        self.assertEqual((sites["sgp"].bandwidth_mbps, sites["sgp"].monthly_cents), (500, 9000))
        self.assertTrue(all(offer.source == "eco" for offer in sites.values()))

    def test_ovh_preserves_ordinary_price_and_original_setup(self):
        row = {
            "planCode": "advance", "name": "ADVANCE-1", "minCommitment": 0,
            "commitments": [0, 12, 24], "bandwidthMbps": 3000,
            "options": {"publicBandwidthMbps": [1000, 3000, 5000]},
            "datacenters": ["GRA", "SGP"],
            "price": {
                "currency": "EUR", "monthly": 9_000_000_000,
                "promotion": {"discountedMonthly": 7_000_000_000, "minimumDuration": 12},
                "setupPromotion": {"discountedSetup": 0, "originalSetup": 5_000_000_000},
            },
        }
        config = ("advance", "", "", "")
        stock = {config: {"gra": "1h", "sgp": "1h"}}

        offers = providers.ovh_offers([row], stock, {}, "https://www.ovhcloud.com/", eco=False)
        sites = {offer.datacenter: offer for offer in offers.values()}

        self.assertEqual(sites["gra"].bandwidth_mbps, 3000)
        self.assertEqual(sites["sgp"].bandwidth_mbps, 1000)
        for offer in sites.values():
            self.assertEqual((offer.monthly_cents, offer.setup_cents, offer.min_contract_months), (9000, 5000, 1))
            self.assertTrue(offer.standard_monthly)
            self.assertEqual(offer.source, "bare_metal")

    def test_ovh_marks_campaign_only_and_long_term_prices(self):
        campaign = {"currency": "EUR", "promotion": {"discountedMonthly": 7_000_000_000, "minimumDuration": 12}}
        self.assertEqual(providers.ovh_offer_terms({}, campaign), (7000, None, 12, False, "未税", None))
        long_term = {"currency": "EUR", "monthly": 6_000_000_000}
        self.assertEqual(providers.ovh_offer_terms({"minCommitment": 24}, long_term),
                         (6000, None, 24, False, "未税", None))
        unspecified = {"currency": "EUR", "promotion": {"discountedMonthly": 7_000_000_000, "months": 12}}
        self.assertEqual(providers.ovh_offer_terms({}, unspecified), (7000, None, None, False, "未税", None))

    def test_ovh_uses_sustained_bandwidth_when_eco_plan_can_burst(self):
        row = {"bandwidthMbps": 1000, "bandwidthAddon": {"planCode": "traffic-25tb-250-burst1g-24risegame-apac"}}
        regional = {"bandwidth": "1 Gbit/s"}
        self.assertEqual(providers.ovh_included_bandwidth(row, regional, "sgp", eco=True), 250)
