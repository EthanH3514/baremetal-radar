from decimal import Decimal
from pathlib import Path
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from radar import providers
from radar.http import RequestFailed
from radar.model import load_config
from radar.state import new_state, update_inventory
from radar.telegram import batches


def ovh_response(url, *, timeout):
    request = urlsplit(url)
    catalog = request.path.rsplit("/", 1)[-1]
    if catalog == "availabilities":
        return [{
            "planCode": "advance", "memory": "ram-64g", "storage": "raid-2x960nvme",
            "datacenters": [{"datacenter": dc, "availability": status}
                            for dc, status in (("gra", "1H-low"), ("fra", "72H"), ("sgp", "unavailable"))],
        }]
    market, = parse_qs(request.query)["ovhSubsidiary"]
    if request.path.endswith("/public/eco"):
        return {"plans": []}
    if catalog == "eco":
        return {"total": 0, "references": []}
    prices = {
        "FR": {"gra": (100, "EUR"), "sgp": (120, "EUR"), "sbg": (100, "EUR")},
        "DE": {"gra": (90, "EUR"), "fra": (105, "EUR")},
        "SG": {"sgp": (180, "SGD")},
    }
    return {"total": 1, "servers": [{
        "planCode": "advance",
        "name": "ADVANCE-1",
        "cpu": "AMD EPYC 4244P",
        "minCommitment": 0,
        "defaultAddons": {"memory": {"planCode": "ram-64g"}, "storage": {"planCode": "raid-2x960nvme"}},
        "pricesByDatacenter": {
            datacenter: {"currency": currency, "monthly": amount * 100_000_000,
                         "monthlyVat": amount * 120_000_000, "setup": 0}
            for datacenter, (amount, currency) in prices[market].items()
        },
    }]}


class OvhRegionTests(unittest.TestCase):
    @patch("radar.providers.get_json", side_effect=ovh_response)
    def test_commercial_subsidiaries_augment_shared_stock_with_original_currency(self, get):
        baseline = providers.ovhcloud("FR")
        get.reset_mock()
        markets = ("FR", "DE", "SG", "fr")
        offers = providers.ovhcloud(markets)
        sites = {(offer.datacenter, offer.currency): offer for offer in offers.values()}

        gra = sites["gra", "EUR"]
        self.assertEqual((gra.market, gra.monthly_cents, gra.stock, gra.tax), ("FR", 10000, "low", "未税"))
        self.assertIn(gra.id, baseline)
        fra = sites["fra", "EUR"]
        self.assertEqual((fra.market, fra.monthly_cents, fra.stock, fra.delivery), ("DE", 10500, "orderable", "约 72 小时"))
        self.assertEqual(fra.url, "https://www.ovhcloud.com/de/bare-metal/")
        self.assertEqual(sites["sbg", "EUR"].stock, "unknown")
        self.assertEqual(sites["sgp", "EUR"].stock, "unavailable")
        sgp_quote = sites["sgp", "SGD"]
        self.assertEqual((sgp_quote.market, sgp_quote.monthly_cents, sgp_quote.url),
                         ("SG", 18000, "https://www.ovhcloud.com/en-sg/bare-metal/"))
        self.assertNotEqual(sgp_quote.id, sites["sgp", "EUR"].id)
        calls = [urlsplit(call.args[0]) for call in get.call_args_list]
        self.assertEqual(sum(call.path.endswith("/availabilities") for call in calls), 1)
        sg_calls = [call for call in calls if "ovhSubsidiary=SG" in call.query]
        self.assertEqual(len(sg_calls), 3)
        self.assertTrue(all(call.netloc == "api.ca.ovhcloud.com" for call in sg_calls))
        self.assertEqual(sum("ovhSubsidiary=FR" in call.query for call in calls), 3)

    def test_incomplete_subsidiary_poll_fails_instead_of_returning_partial_stock(self):
        def get(url, *, timeout):
            if "ovhSubsidiary=SG" in url and "/formatted/baremetalServers?" in url:
                raise RequestFailed("HTTP 503", status=503)
            return ovh_response(url, timeout=timeout)

        with patch("radar.providers.get_json", side_effect=get), self.assertRaisesRegex(RequestFailed, "SG.*503"):
            providers.ovhcloud(("FR", "SG"))

    def test_eco_terms_require_default_monthly_renewal_without_commitment(self):
        monthly = {"mode": "default", "capacities": ["renew"], "intervalUnit": "month", "interval": 1,
                   "commitment": 0}
        page = {"plans": [
            {"planCode": "default-monthly", "pricings": [monthly]},
            {"planCode": "paid-upfront", "pricings": [{**monthly, "mode": "upfront12", "interval": 12,
                                                      "commitment": 12}]},
            {"planCode": "install-only", "pricings": [{**monthly, "capacities": ["installation"]}]},
        ]}
        with patch("radar.providers.get_json", return_value=page):
            self.assertEqual(providers.ovh_eco_terms("FR"), ({"default-monthly"}, {}))
        price = {"monthly": 10_000_000_000, "setup": 2_000_000_000}
        self.assertEqual(providers.ovh_offer_terms({}, price), (10000, 2000, None, False, "未税", None))
        self.assertEqual(providers.ovh_offer_terms({}, price, monthly_plan=True),
                         (10000, 2000, 1, True, "未税", None))

    def test_gross_quote_uses_catalog_vat_and_keeps_published_net_fee(self):
        def get(url, *, timeout):
            data = ovh_response(url, timeout=timeout)
            if "/public/eco?" in url:
                data["locale"] = {"currencyCode": "EUR", "subsidiary": "FR", "taxRate": 20}
            if "/formatted/baremetalServers?" in url:
                row = data["servers"][0]
                row["bandwidthMbps"] = 1000
                row["pricesByDatacenter"]["gra"] = {
                    "currency": "EUR", "monthlyVat": 12_000_000_000, "setup": 2_000_000_000,
                    "promotion": {"discountedMonthly": 3_000_000_000, "minimumDuration": 12},
                }
                row["pricesByDatacenter"]["sbg"] = {
                    "currency": "SGD", "monthlyVat": 12_000_000_000,
                }
            return data

        with patch("radar.providers.get_json", side_effect=get):
            offers = {offer.datacenter: offer for offer in providers.ovhcloud("FR").values()}
        gra = offers["gra"]
        self.assertEqual((gra.monthly_cents, gra.setup_cents, gra.first_three_months_cents), (10000, 2000, 32000))
        self.assertEqual((gra.tax, gra.tax_note, gra.min_contract_months), ("未税", "月租按目录 VAT 20% 换算", 1))
        self.assertEqual((offers["sbg"].monthly_cents, offers["sbg"].tax), (12000, "含税"))
        filters, _, _ = load_config(Path("radar.toml"))
        self.assertTrue(filters.matches(gra))
        state = new_state()
        update_inventory(state, "ovhcloud", {gra.id: gra}, filters, "2026-12-06T00:00:00+00:00")
        _, message = next(batches(state))
        self.assertIn("月租按目录 VAT 20% 换算", message)
        self.assertIn("前三个月预估：320.00 EUR", message)

    def test_setup_can_be_converted_without_changing_published_net_monthly(self):
        price = {"monthly": 10_123_000_000, "monthlyVat": 12_147_600_000, "setupVat": 219_261_000}
        terms = providers.ovh_offer_terms({}, price, monthly_plan=True, vat_rate=Decimal(20))
        self.assertEqual(terms, (10123, 183, 1, True, "未税", "安装费按目录 VAT 20% 换算"))
        conflict = {**price, "monthlyVat": 12_000_000_000}
        terms = providers.ovh_offer_terms({}, conflict, monthly_plan=True, vat_rate=Decimal(20))
        self.assertEqual(terms, (10123, None, 1, True, "未税", None))

    def test_scheduled_launch_has_its_own_nonorderable_status(self):
        self.assertEqual(providers.ovh_stock("comingSoon"), ("coming_soon", "即将上架"))

    def test_ovh_preserves_gross_or_incomplete_quotes_as_diagnostics(self):
        row = {
            "planCode": "advance", "name": "ADVANCE-1", "minCommitment": 0,
            "storageDisks": [{"interface": "NVMe", "number": 2}],
            "price": {"currency": "EUR", "monthly": 9_000_000_000, "setup": 100_000_000},
            "pricesByDatacenter": {
                "gra": {"currency": "EUR", "monthlyVat": 12_000_000_000},
                "fra": {"currency": None, "monthly": None},
            },
        }
        config = ("advance", "", "", "")
        stock = {config: {"gra": "1h-high", "fra": "1h-high"}}
        offers = providers.ovh_offers([row], stock, {}, "https://www.ovhcloud.com/fr/bare-metal/", eco=False)
        sites = {offer.datacenter: offer for offer in offers.values()}
        gra, fra = sites["gra"], sites["fra"]
        self.assertEqual((gra.monthly_cents, gra.setup_cents, gra.tax), (12000, None, "含税"))
        self.assertEqual((fra.monthly_cents, fra.currency, fra.tax), (None, None, None))
        self.assertTrue(gra.standard_monthly)
        self.assertTrue(all(offer.stock == "available" and offer.nvme_gb is None for offer in offers.values()))


if __name__ == "__main__":
    unittest.main()
