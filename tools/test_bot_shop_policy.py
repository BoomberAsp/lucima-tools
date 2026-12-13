"""Offline shop quotes and one-shot worker checks. Never contact the game."""
import json
import os
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from backend import bot_long_tasks as tasks, bot_shop_policy as policy, bot_shop_purchase, bot_views
from backend.game_client import GameClient


class ShopPolicyTests(unittest.TestCase):
    def setUp(self):
        self.base = json.loads(policy.BASELINE.read_bytes())
        self.secret = json.loads(tasks.SECRET_SHOP_QUOTE.read_bytes())
        self.client = Mock(spec=GameClient)
        self.client.login_version = self.base["gameVersion"]
        self.client.login_catalog = self.base["catalog"]
        self.client.account_state = {"VIPInfo": {"LV": 0}, "AccountSaveData": {"RandomStoreDayRefreshCount": 2}}
        self.client._auth_data = lambda data: data
        self.cancel = threading.Event()
        self.account = SimpleNamespace(client=self.client, prepare_guild_for_qq_locked=Mock())

    def test_baseline_and_quote_are_consistent(self):
        self.assertEqual(self.secret["vipDailyLimits"], self.base["secret"])
        self.assertEqual(bot_shop_purchase.star_quote()["equipment"], self.base["equipment"])
        with patch("backend.tasks.star_source_query", return_value={"ok": True, "refreshCount": 7}):
            details = bot_views.view(self.account, bot_views.parse_view("shop_quote"))
        self.assertIn("3/5", details[1])
        self.assertIn("23/30", details[2])
        self.client.call.assert_not_called()

    def test_new_catalog_validates_before_use_and_uses_latest_vip(self):
        self.client.login_catalog = "catalog_999998"
        latest = dict(self.base, secret=[12])
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, ARK_BOT_SHOP_DIR=root), \
                patch.object(policy, "fetch", return_value=latest) as fetch, \
                patch("backend.tasks.star_source_query", return_value={"ok": False}):
            self.assertIn("10/12", policy.describe(self.client)[1])
            self.assertEqual(policy.rules(self.client, self.secret)["secret"], [12])
            fetch.assert_called_once()
            self.client.login_catalog = "catalog_999999"
            fetch.return_value = dict(latest, shopHash="changed")
            self.assertIsNone(policy.rules(self.client, self.secret))
            fetch.side_effect = OSError
            self.assertIsNone(policy.rules(self.client, self.secret))
            self.client.login_version = "unknown"
            self.assertIsNone(policy.rules(self.client, self.secret))
            self.assertEqual(fetch.call_count, 3)

    def test_hourly_purchase_records_only_confirmed_gains(self):
        item = {"Item": {"StaticID": "5", "Count": 5}}
        stamp = int(time.time() * 1000)
        record = {"Store": "SecretShop", "StaticID": "SecretShop2", "LastResetTime": {"$date": stamp},
                  "DropResult": {"Items": [item]}}
        self.client.call.side_effect = [{"Records": [record]}, {"Drop": {"Items": [item]},
                                       "CostItems": [{"Item": {"StaticID": "1", "Count": 184000}}]}]
        report = {}
        outcome, _ = tasks.refresh_shop(self.client, "refresh_secret", self.cancel, targets=["5"], report=report)
        self.assertEqual(outcome, "ok")
        self.assertEqual(report, {"refreshes": 1, "nextFreeMs": stamp + 3601000,
                                  "items": {"5": 5}, "costs": {"1": 184000}})
        self.assertEqual(self.client.call.call_args_list[0].args[1]["IsUseGold"], 0)

    def test_cooling_hourly_no_purchase_or_diamond_fallback(self):
        stamp = int(time.time() * 1000)
        self.client.account_state["StoreRecordContainer"] = {"Records": [
            {"Store": "SecretShop", "StaticID": "SecretShop2", "LastResetTime": stamp,
             "DropResult": {"Items": [{"Item": {"StaticID": "5", "Count": 5}}]}}]}
        report = {}
        self.assertEqual(tasks.refresh_shop(self.client, "refresh_secret", self.cancel, report=report)[0], "skipped")
        self.assertEqual(report["nextFreeMs"], stamp + 3601000)
        self.client.call.assert_not_called()

    def test_unverified_gold_price_prohibits_purchase(self):
        record = {"Store": "SecretShop", "StaticID": "SecretShop2",
                  "CostItems": [{"Item": {"StaticID": "2", "Count": 100}}],
                  "DropResult": {"Items": [{"Item": {"StaticID": "5", "Count": 5}}]}}
        self.client.account_state["StoreRecordContainer"] = {"Records": [record]}
        result = tasks.refresh_shop(self.client, "refresh_secret", self.cancel, targets=["5"], report={})
        self.assertEqual(result[0], "unconfirmed")
        self.client.call.assert_not_called()

    def test_hit_pauses_without_replacing_shelf_and_ack_skips_same_match(self):
        records = [{"Store": "SecretShop", "StaticID": "SecretShop1_1", "LastResetTime": 1}]
        self.client.account_state["StoreRecordContainer"] = {"Records": records}
        report = {}
        with patch("backend.tasks._equipment_matches_in_shelf", return_value=[{}]), \
                patch.object(tasks, "secret_hits", return_value=["命中"]), \
                patch("backend.tasks.shop_reset", return_value={"ok": False, "error": "CantReset"}) as reset:
            args = (self.client, "refresh_secret", self.cancel)
            self.assertEqual(tasks.refresh_shop(*args, scheme={"slots": {}}, report=report)[0], "shop_hit")
            reset.assert_not_called()
            ack = {"seen": report["hitShelf"]}
            self.assertEqual(tasks.refresh_shop(*args, scheme={"slots": {}}, report=ack)[0], "skipped")
            self.assertFalse(reset.call_args.kwargs["use_gold"])

    def test_star_no_refresh_at_quota(self):
        with patch("backend.tasks.star_source_query", return_value={"ok": True, "refreshCount": 30}), \
                patch("backend.tasks.star_source_refresh") as reset:
            args = (1, bot_shop_purchase.star_quote(), {})
            self.assertEqual(tasks.refresh_star_source(self.client, args, self.cancel, Mock())[0], "skipped")
            reset.assert_not_called()
