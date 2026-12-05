from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path
import unittest

from radar.__main__ import compare_filters, report
from radar.cpu import lookup_cpu
from radar.model import Filters, Offer, load_config
from radar.state import new_state, update_inventory
from radar.telegram import batches


def offer(model, cpu, monthly, setup=0, *, oid="offer", **changes):
    row = Offer(oid, model, cpu, 64, 1920, monthly, "EUR", setup, None, "gra", "available", None,
                "https://example.test/", nvme_drives_gb=(960, 960), bandwidth_mbps=1000, min_contract_months=1)
    return replace(row, **changes)


class TieredFilterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.filters, _, cls.subsidiary = load_config(Path("radar.toml"))

    def test_target_cpus_qualify_within_their_standard_price_budget(self):
        examples = (
            offer("EX63", "Intel® Core™ Ultra 7 processor 265", 14900, 7400),
            offer("AX102", "AMD Ryzen™ 9 7950X3D", 24900, 12900, ram_gib=128,
                  nvme_gb=3840, nvme_drives_gb=(1920, 1920)),
            offer("ADVANCE-2", "AMD EPYC 4345P 8 c / 16 t", 19999, 19999, bandwidth_mbps=3000),
            offer("Worldstream", "AMD Ryzen 9 9900X", 24700),
        )
        for item in examples:
            with self.subTest(model=item.model):
                self.assertTrue(self.filters.matches(item))
        self.assertEqual(self.filters.rejection_reason(replace(examples[1], monthly_cents=25900)), "monthly_modern")

    def test_price_tiers_and_repeated_legacy_stock_do_not_enqueue(self):
        modern = offer("modern", "AMD Ryzen 9 9900X", 24500)
        value = offer("value", "AMD Ryzen 7 3700X", 18000)
        legacy = offer("legacy", "Intel Core i7-8700", 10000)
        for item in (modern, value, legacy):
            self.assertTrue(self.filters.matches(item))
        self.assertEqual(self.filters.rejection_reason(replace(value, monthly_cents=18001)), "monthly_value")
        expensive = replace(legacy, monthly_cents=12000)
        self.assertEqual(self.filters.rejection_reason(expensive), "monthly_legacy")
        state = new_state()
        for minutes, stock in enumerate(("available", "unavailable", "low", "available")):
            update_inventory(state, "hetzner", {expensive.id: replace(expensive, stock=stock)}, self.filters,
                             f"2026-12-06T04:{minutes:02d}:00+00:00")
        self.assertFalse(state["pending"])

    def test_bandwidth_term_and_three_month_cost(self):
        base = offer("ADVANCE", "AMD EPYC 4345P", 24900, 20000)
        self.assertEqual(base.first_three_months_cents, 94700)
        self.assertTrue(self.filters.matches(base))
        cases = (
            (replace(base, setup_cents=20400), "three_months"),
            (replace(base, monthly_cents=15000, setup_cents=25001), "setup"),
            (replace(base, setup_cents=None), "setup_unknown"),
            (replace(base, bandwidth_mbps=999), "bandwidth"),
            (replace(base, bandwidth_mbps=None), "bandwidth_unknown"),
            (replace(base, min_contract_months=12), "contract"),
            (replace(base, min_contract_months=None), "contract_unknown"),
            (replace(base, monthly_cents=10000, min_contract_months=12, standard_monthly=False), "nonstandard_price"),
        )
        for item, reason in cases:
            with self.subTest(reason=reason):
                self.assertEqual(self.filters.rejection_reason(item), reason)

    def test_optional_exact_fuzzy_and_datacenter_filters(self):
        item = offer("ADVANCE-2", "AMD EPYC 4345P 8 c / 16 t", 19999)
        self.assertEqual(self.subsidiary, "FR")
        self.assertTrue(self.filters.matches(item))
        self.assertTrue(replace(self.filters, cpu_models=("epyc-4345p",), cpu_contains=("amd",)).matches(item))
        self.assertEqual(replace(self.filters, cpu_models=("epyc 4345",)).rejection_reason(item), "cpu_model")
        self.assertEqual(replace(self.filters, cpu_contains=("ryzen",)).rejection_reason(item), "cpu_contains")
        self.assertEqual(replace(self.filters, datacenters=("bhs",)).rejection_reason(item), "datacenter")
        one_drive = replace(item, nvme_drives_gb=(1920,))
        self.assertEqual(self.filters.rejection_reason(one_drive), "storage")
        self.assertTrue(replace(self.filters, nvme_raid0=False).matches(one_drive))

    def test_performance_tier_overrides_the_historical_group(self):
        item = offer("Xeon", "Intel Xeon E-2386G", 17000)
        profile = lookup_cpu(item.cpu)
        self.assertEqual(profile.tier, "legacy")
        self.assertEqual(self.filters.cpu_tier(profile), "value")
        self.assertTrue(self.filters.matches(item))
        self.assertEqual(replace(self.filters, cpu_thresholds=None).rejection_reason(item), "monthly_legacy")

    def test_decimal_bytes_and_independent_missing_fields(self):
        item = offer("EPYC", "AMD EPYC 4345P", 19999,
                     nvme_gb=1921, nvme_drives_gb=(274,) * 7, nvme_drives_bytes=(274_500_000_000,) * 7)
        self.assertEqual(item.nvme_raid0_gb, 1921)
        self.assertTrue(self.filters.matches(item))
        missing = replace(item, currency=None, ram_gib=None, nvme_gb=None, nvme_drives_gb=(),
                          nvme_drives_bytes=(), bandwidth_mbps=None, tax=None, monthly_cents=None,
                          setup_cents=None, min_contract_months=None)
        self.assertIsNone(missing.first_three_months_cents)
        self.assertEqual(set(self.filters.rejection_reasons(missing)), {
            "currency_unknown", "ram_unknown", "storage_unknown", "bandwidth_unknown",
            "tax_unknown", "contract_unknown", "monthly_unknown", "setup_unknown",
        })
        self.assertEqual(self.filters.rejection_reason(replace(item, tax="含税")), "tax")
        self.assertEqual(self.filters.rejection_reasons(replace(item, currency="SGD", monthly_cents=30000)),
                         ("currency",))

    def test_priority_orders_notifications_and_selectable_offers_do_not_alert(self):
        base = offer("ADVANCE", "AMD EPYC 4345P", 19999, 19999, delivery="约 72 小时")
        primary = replace(base, id="z", model="Primary", datacenter="fra")
        secondary = replace(base, id="b", model="Secondary", datacenter="pl-waw-2", stock="orderable")
        third = replace(base, id="a", model="Third", datacenter="hel1")
        selectable = replace(base, id="q", model="Selectable", datacenter="fsn1", stock="selectable")
        ignored = replace(base, id="x", model="Ignored", datacenter="bhs")
        state = new_state()
        items = {item.id: item for item in (primary, secondary, third, selectable, ignored)}
        update_inventory(state, "ovhcloud", items, self.filters, "2026-12-06T05:00:00+00:00")
        keys, message = next(batches(state))
        self.assertEqual(keys, ["ovhcloud:z", "ovhcloud:b", "ovhcloud:a"])
        self.assertEqual(self.filters.priority_for("nl-ams-1"), 1)
        self.assertEqual(self.filters.priority_for("gra"), 1)
        self.assertIn("高性能 · PassMark", message)
        self.assertIn("前三个月预估：799.96 EUR", message)
        self.assertIn("最低 1 个月", message)
        self.assertIn("约 72 小时", message)
        self.assertEqual(self.filters.rejection_reason(ignored), "region")

    def test_outside_europe_leaves_inventory_and_diagnostics(self):
        base = offer("ADVANCE", "AMD EPYC 4345P", 19999, 19999)
        asian = {dc: replace(base, id=dc, model=dc, datacenter=dc) for dc in ("hkg", "sgp", "tyo")}
        all_offers = {base.id: base, **asian}
        previous_filter = replace(self.filters, region_priority=(("de", "fr", "nl"),
                                                                 ("europe", "tokyo", "singapore", "hong_kong")))
        self.assertEqual(previous_filter.priority_for("waw"), 1)
        state = new_state()
        time = "2026-12-06T05:00:00+00:00"
        update_inventory(state, "ovhcloud", all_offers, previous_filter, time)
        self.assertEqual(set(state["inventory"]["ovhcloud"]), set(all_offers))
        update_inventory(state, "ovhcloud", all_offers, self.filters, time)
        self.assertEqual(set(state["inventory"]["ovhcloud"]), {base.id})
        self.assertEqual(set(state["pending"]), {f"ovhcloud:{base.id}"})
        self.assertFalse(any(event["to"] == "unlisted" for event in state["events"]))
        capture = StringIO()
        with redirect_stdout(capture):
            report("ovhcloud", all_offers, None, self.filters)
        self.assertIn("地区范围内 1 项", capture.getvalue())
        self.assertTrue(all(dc not in capture.getvalue() for dc in asian))

    def test_missing_quote_fields_and_delivery_status_flaps_do_not_requeue(self):
        item = offer("EPYC", "AMD EPYC 4345P", 19999, 10000)
        state = new_state()
        time = "2026-12-06T05:00:00+00:00"
        update_inventory(state, "ovhcloud", {item.id: item}, self.filters, time)
        state["pending"].clear()
        for row in (replace(item, setup_cents=None), replace(item, stock="orderable"), item):
            update_inventory(state, "ovhcloud", {item.id: row}, self.filters, time)
        self.assertFalse(state["pending"])

    def test_diagnostics_count_multiple_reasons_and_print_closest_offer(self):
        item = offer("Closest", "AMD EPYC 4345P", 25001)
        other = replace(item, id="other", model="Other", bandwidth_mbps=900)
        capture = StringIO()
        with redirect_stdout(capture):
            report("ovhcloud", {item.id: item, other.id: other}, None, self.filters)
        output = capture.getvalue()
        self.assertIn("高性能档月租=2", output)
        self.assertIn("公网带宽=1", output)
        self.assertLess(output.index("接近达标 Closest"), output.index("接近达标 Other"))

    def test_unknown_cpu_does_not_hide_costs_that_exceed_all_tiers(self):
        item = offer("GPU", "Unknown CPU QX", 1_999_999, 1_999_999)
        self.assertEqual(self.filters.rejection_reasons(item),
                         ("cpu_unknown", "monthly", "setup", "three_months"))
        within_best_tier = replace(item, monthly_cents=23000, setup_cents=0)
        self.assertEqual(self.filters.rejection_reasons(within_best_tier), ("cpu_unknown",))

    def test_unknown_cpu_report_and_same_snapshot_comparison(self):
        known = offer("EX63", "Intel Core Ultra 7 265", 13000, oid="known")
        expensive_legacy = offer("i7", "Intel Core i7-8700", 13000, oid="legacy")
        unknown = offer("unmatched", "Unknown ZX-010-2", 10000, oid="unknown")
        stock_unknown = replace(known, id="unconfirmed", stock="unknown")
        offers = {item.id: item for item in (known, expensive_legacy, unknown, stock_unknown)}
        self.assertEqual(self.filters.rejection_reason(unknown), "cpu_unknown")
        capture = StringIO()
        with redirect_stdout(capture):
            report("hetzner", offers, None, self.filters)
        self.assertIn("CPU 性能库未收录", capture.getvalue())
        self.assertIn("库存待确认", capture.getvalue())
        baseline = Filters("EUR", 20000, 64, 1920, (), (), True, ("i7-8700",))
        self.assertEqual(compare_filters(offers, baseline, self.filters), {
            "before": 1, "after": 1, "kept": 0, "added": 1, "removed": 1,
            "removed_reasons": {"monthly_legacy": 1},
        })
