from copy import deepcopy
from dataclasses import replace
from io import BytesIO
import json
from urllib.error import HTTPError
import unittest
from unittest.mock import Mock, patch

from radar import state, telegram
from radar.__main__ import deliver, run_monitor
from radar.http import RequestFailed, json_request
from radar.model import Filters, Offer


TIME = "2026-12-06T04:03:00+00:00"
FILTERS = Filters("EUR", 10_000, 32, 480, (), ())
OFFER = Offer("sample", "Sample", "AMD Ryzen", 64, 960, 9000, "EUR", 0,
              None, "gra", "available", None, "https://www.ovhcloud.com/fr/bare-metal/")


class DeliveryAuditTests(unittest.TestCase):
    def setUp(self):
        self.state = state.new_state()

    def update(self, offer=None):
        state.update_inventory(self.state, "ovhcloud", {offer.id: offer} if offer else {}, FILTERS, TIME)

    def outage(self, reason):
        for _ in range(state.FAILURE_THRESHOLD):
            state.provider_failed(self.state, "ovhcloud", reason, TIME)

    def test_price_drop_survives_until_stock_is_confirmed(self):
        self.update(OFFER)
        self.state["pending"].clear()
        cheaper = replace(OFFER, monthly_cents=8000)
        self.update(replace(cheaper, stock="unknown"))
        self.assertEqual(list(telegram.batches(self.state)), [])
        self.update(cheaper)
        keys, message = next(telegram.batches(self.state))
        self.assertEqual(keys, ["ovhcloud:sample"])
        self.assertIn("90.00 EUR → 80.00 EUR", message)

    def test_later_outage_preserves_queued_summary_for_earlier_incident(self):
        self.outage("HTTP 503")
        state.provider_failed(self.state, "ovhcloud", "network timeout", TIME)
        self.update()
        self.outage("HTTP 502")
        _, message = next(telegram.batches(self.state))
        self.assertIn("监控恢复", message)
        self.assertIn("监控异常", message)
        self.assertLess(message.index("HTTP 503"), message.index("HTTP 502"))

    def test_archived_health_notices_are_age_and_count_bounded(self):
        for code in (500, 501, 502, 503):
            self.outage(f"HTTP {code}")
            self.update()
        with patch.object(state, "DELIVERY_LIMIT", 2):
            state.trim_history(self.state, TIME)
        self.assertEqual([notice["reason"] for notice in self.state["pending"].values()],
                         ["HTTP 503", "HTTP 501", "HTTP 502"])
        state.trim_history(self.state, "2027-01-07T00:00:00+00:00")
        self.assertEqual(list(self.state["pending"]), ["health:ovhcloud"])

    def test_oversized_provider_text_keeps_batch_and_purchase_link_usable(self):
        self.update(replace(OFFER, model="😀" * telegram.MESSAGE_LIMIT, cpu="CPU\ud800"))
        _, message = next(telegram.batches(self.state))
        self.assertLessEqual(len(message.encode("utf-16-le")) // 2, telegram.MESSAGE_LIMIT)
        self.assertIn("…", message)
        self.assertIn("64 GiB", message)
        self.assertIn(OFFER.url, message)

    def test_notification_escapes_vendor_fields_and_preserves_link(self):
        url = OFFER.url + "?offer=" + "a" * 260 + "&location=gra"
        self.update(replace(OFFER, model="Sample & <special>\nOption", cpu="X > Y", url=url))
        _, message = next(telegram.batches(self.state))
        self.assertIn("<b>Sample &amp; &lt;special&gt; Option</b>", message)
        self.assertIn("X &gt; Y", message)
        self.assertIn(f'<a href="{url.replace("&", "&amp;")}">查看官方报价 ↗</a>', message)

    def test_escaped_offers_keep_complete_notices_across_batches(self):
        offers = {
            f"sample-{index:02d}": replace(
                OFFER, id=f"sample-{index:02d}", model="&" * 200,
                cpu_performance="<" * 200, url=OFFER.url + f"?id={index}&filter=" + "a" * 1500,
            )
            for index in range(20)
        }
        state.update_inventory(self.state, "ovhcloud", offers, FILTERS, TIME)
        messages = list(telegram.batches(self.state))
        self.assertGreater(len(messages), 1)
        self.assertEqual([key for keys, _ in messages for key in keys], [f"ovhcloud:{oid}" for oid in offers])
        for keys, message in messages:
            self.assertLessEqual(telegram.message_size(message), telegram.MESSAGE_LIMIT)
            self.assertLessEqual(len(message.encode("utf-8")), telegram.HTML_BYTES_LIMIT)
            self.assertEqual(message.count("<a href="), len(keys))
            self.assertEqual(message.count("</a>"), len(keys))

    @patch("radar.telegram.telegram_request")
    def test_ambiguous_send_failure_defers_retry_to_next_run(self, request):
        request.side_effect = RequestFailed("HTTP 502", status=502, transient=True)
        with patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "0:fixture", "TELEGRAM_CHAT_ID": "-100"}):
            sender = telegram.Telegram()
        with self.assertRaises(RequestFailed):
            sender.send("测试")
        request.assert_called_once()

    @patch("radar.http.build_opener")
    def test_rate_limit_body_accepts_safe_integer_delays(self, opener):
        url = "https://api.telegram.org/bot0:fixture/sendMessage"
        for delay, expected in ((10**50, None), (True, None), (-1, None), (30, 30)):
            with self.subTest(delay=delay):
                body = json.dumps({"parameters": {"retry_after": delay}}).encode()
                opener.return_value.open.side_effect = HTTPError(url, 429, "rate limit", {}, BytesIO(body))
                with self.assertRaises(RequestFailed) as failure:
                    json_request(url, body={"text": "测试"})
                self.assertEqual(failure.exception.retry_after, expected)
                self.assertNotIn("fixture", str(failure.exception))

    @patch("radar.__main__.collect", return_value=[("ovhcloud", {OFFER.id: OFFER}, None)])
    @patch("radar.__main__.StateBranch")
    def test_missing_telegram_config_preserves_inventory_and_outbox(self, branch_type, _collect):
        store = branch_type.return_value
        store.load.return_value = self.state
        snapshots = []
        store.save.side_effect = lambda snapshot: snapshots.append(deepcopy(snapshot))
        with patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": ""}), self.assertRaises(RequestFailed):
            run_monitor((FILTERS, (), "FR"))
        self.assertEqual(len(snapshots), 1)
        self.assertIn(OFFER.id, snapshots[0]["inventory"]["ovhcloud"])
        self.assertIn("ovhcloud:sample", snapshots[0]["pending"])

    @patch("radar.__main__.now_utc", return_value=TIME)
    def test_cooldown_only_blocks_when_batch_is_ready(self, _now):
        self.state["telegram_retry_at"] = "2026-12-06T04:04:00+00:00"
        store, sender = Mock(), Mock()
        self.assertTrue(deliver(store, self.state, sender))
        self.update(OFFER)
        self.assertFalse(deliver(store, self.state, sender))
        sender.send.assert_not_called()
        store.save.assert_not_called()
