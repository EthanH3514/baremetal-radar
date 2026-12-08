from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from radar.__main__ import reply_to_checks, run_monitor, telegram_check, telegram_status
from radar.http import RequestFailed
from radar.model import Offer, load_config
from radar.state import new_state, parse_state
from radar.telegram import Telegram, query_summary


CONFIG = load_config(Path("radar.toml"))
FILTERS = CONFIG[0]
OFFER = Offer(
    "offer", "Advance & Friends", "AMD EPYC 4345P", 64, 1920, 19999, "EUR", 0, None, "fra", "available",
    None, "https://www.ovhcloud.com/fr/bare-metal/", nvme_drives_gb=(960, 960), bandwidth_mbps=1000,
    min_contract_months=1,
)
RESULTS = [("ovhcloud", {OFFER.id: OFFER}, None)]


class TelegramQueryTests(unittest.TestCase):
    @patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "0:fixture", "TELEGRAM_CHAT_ID": "-100"})
    @patch("radar.telegram.telegram_request")
    def test_commands_are_limited_to_the_configured_chat_and_bot(self, request):
        def update(update_id, chat_id, text, kind="message"):
            return {"update_id": update_id, kind: {"chat": {"id": chat_id}, "text": text}}

        request.side_effect = [
            [update(1, -100, "/check"), update(2, -200, "/check"), update(3, -100, "/check@OtherBot"),
             update(4, -100, "/CHECK@RadarBot"), update(5, -100, "/check", "edited_message"),
             update(6, -100, "/check", "channel_post"), update(7, -100, "check")],
            {"username": "radarbot"},
            [],
        ]
        bot = Telegram()
        self.assertEqual(bot.check_requests(), (8, [1, 4, 6]))
        bot.acknowledge(8)
        calls = request.call_args_list
        self.assertEqual([call.args[1] for call in calls], ["getUpdates", "getMe", "getUpdates"])
        self.assertNotIn("offset", calls[0].args[2])
        self.assertEqual(calls[-1].args[2]["offset"], 8)

    def test_summary_prioritizes_germany_and_distinguishes_failed_sources(self):
        other = replace(OFFER, id="other", model="Cheaper option", datacenter="gra", monthly_cents=15000)
        unknown = replace(OFFER, id="unknown", model="Unconfirmed", stock="selectable")
        results = [("ovhcloud", {item.id: item for item in (other, unknown, OFFER)}, None),
                   ("scaleway", None, "HTTP 503")]
        summary = query_summary(results, FILTERS)
        self.assertIn("<b>2 项</b>", summary)
        self.assertIn("Scaleway · 采集失败", summary)
        self.assertNotIn("Unconfirmed", summary)
        self.assertLess(summary.index("Advance &amp; Friends"), summary.index("Cheaper option"))
        self.assertIn("暂无匹配", query_summary([("ovhcloud", {}, None), results[-1]], FILTERS))
        self.assertIn("当前库存待确认", query_summary([results[-1]], FILTERS))

    def test_success_is_saved_before_acknowledgment_and_duplicate_is_ignored(self):
        state = new_state()
        bot, store = Mock(), Mock()
        bot.check_requests.return_value = (10, [8, 9])
        actions = []
        bot.send.side_effect = lambda _: actions.append("send")
        store.save.side_effect = lambda _: actions.append("save")
        bot.acknowledge.side_effect = [RequestFailed("HTTP 503"), None]
        with redirect_stderr(StringIO()), redirect_stdout(StringIO()):
            self.assertTrue(reply_to_checks(store, state, bot, RESULTS, FILTERS))
            self.assertTrue(reply_to_checks(store, state, bot, RESULTS, FILTERS))
        self.assertEqual(actions, ["send", "save"])
        self.assertEqual(state["telegram_query_ids"], [8, 9])
        self.assertEqual([call.args for call in bot.acknowledge.call_args_list], [(10,), (10,)])

    def test_failed_reply_leaves_the_command_unacknowledged(self):
        state = new_state()
        bot, store = Mock(), Mock()
        bot.check_requests.return_value = (3, [2])
        bot.send.side_effect = RequestFailed("HTTP 503")
        with redirect_stderr(StringIO()):
            self.assertFalse(reply_to_checks(store, state, bot, RESULTS, FILTERS))
        bot.acknowledge.assert_not_called()
        store.save.assert_not_called()
        self.assertNotIn("telegram_query_ids", state)

    @patch("radar.__main__.collect", return_value=[("ovhcloud", {}, None)])
    @patch("radar.__main__.Telegram")
    @patch("radar.__main__.StateBranch")
    def test_scheduled_query_reuses_the_scan_and_replies_without_matches(self, branch, bot, collect):
        branch.return_value.load.return_value = parse_state(json.dumps(new_state()))
        bot.return_value.check_requests.return_value = (12, [11])
        with redirect_stdout(StringIO()):
            self.assertEqual(run_monitor(CONFIG, poll_telegram=True), 0)
        collect.assert_called_once_with(CONFIG)
        bot.return_value.send.assert_called_once()
        self.assertIn("当前没有符合筛选条件", bot.return_value.send.call_args.args[0])
        bot.return_value.acknowledge.assert_called_once_with(12)

    @patch("radar.__main__.collect", return_value=RESULTS)
    @patch("radar.__main__.Telegram")
    @patch("radar.__main__.StateBranch")
    def test_manual_query_sends_a_summary_without_writing_state(self, branch, bot, collect):
        with redirect_stdout(StringIO()):
            self.assertEqual(telegram_check(CONFIG), 0)
        branch.assert_not_called()
        collect.assert_called_once_with(CONFIG)
        bot.return_value.check_requests.assert_not_called()
        self.assertIn("当前库存查询", bot.return_value.send.call_args.args[0])

    @patch("radar.__main__.collect", return_value=RESULTS)
    @patch("radar.__main__.Telegram")
    @patch("radar.__main__.StateBranch")
    def test_status_setup_saves_card_and_updates_it_on_subsequent_setup(self, branch, telegram, collect):
        state = new_state()
        store, bot = branch.return_value, telegram.return_value
        store.load.return_value = state
        bot.send.return_value = 42
        actions = []
        bot.send.side_effect = lambda _: actions.append("send") or 42
        store.save.side_effect = lambda _: actions.append("save")
        bot.pin.side_effect = lambda _: actions.append("pin")
        with redirect_stdout(StringIO()):
            self.assertEqual(telegram_status(CONFIG), 0)
            self.assertEqual(telegram_status(CONFIG), 0)
        self.assertEqual(actions, ["send", "save", "pin", "pin"])
        self.assertEqual(state["telegram_status_message_id"], 42)
        self.assertEqual(bot.edit.call_args.args[0], 42)
        self.assertIn("最近库存", bot.edit.call_args.args[1])
        self.assertEqual(collect.call_count, 2)

    @patch("radar.__main__.collect", return_value=[("ovhcloud", {}, None)])
    @patch("radar.__main__.Telegram")
    @patch("radar.__main__.StateBranch")
    def test_scheduled_monitor_edits_the_status_card_without_sending_a_new_one(self, branch, telegram, collect):
        state = new_state()
        state["telegram_status_message_id"] = 42
        branch.return_value.load.return_value = state
        bot = telegram.return_value
        with redirect_stdout(StringIO()):
            self.assertEqual(run_monitor(CONFIG), 0)
        bot.send.assert_not_called()
        bot.pin.assert_not_called()
        bot.edit.assert_called_once()
        self.assertEqual(bot.edit.call_args.args[0], 42)
        self.assertIn("当前没有符合筛选条件", bot.edit.call_args.args[1])
        collect.assert_called_once_with(CONFIG)
