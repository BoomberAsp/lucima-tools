"""QQ queries use the real worker dispatch with a local account and saved game replies."""
from contextlib import nullcontext
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from backend import accounts, appcore, bot_worker, runtime_data, summon_history as history
from backend.game_client import GameError
from tools.test_equipment_fit import gear
from tools.test_equipment_upgrade import hero
from tools.test_summon_history import POOLS, response


class QueryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, ARK_BOT_HISTORY_DIR=str(self.root)))
        registry = runtime_data.Registry()
        registry.loaded = True
        self.enterContext(patch.object(runtime_data, "registry", registry))
        self.enterContext(patch.object(appcore.encyclopedia_service, "catalog", return_value={}))
        self.raw = gear("private_oid", "E0105", "Hit", ("EffectHitRate", .6),
                        [("SpeedValue", 2), ("CriticalRate", .17), ("CriticalDamageRate", .04),
                         ("AttackRate", .07)], rarity=3, enhance=15)
        self.state = {"EquipmentContainer": {"Datas": [self.raw]}, "Artifacts": {"Datas": []},
                      "RoleDataContainer": {"Roles": [hero("owned", "H124")]}}
        self.client = SimpleNamespace(account_state=self.state, aid="player-a", _auth_data=lambda p: p,
                                      call=Mock(return_value=response(["H166"] * 6)))
        self.acc = SimpleNamespace(client=self.client, email="fixture", require_current_day=Mock(),
                                   lock=threading.Lock(), _request_scope=nullcontext)
        self.enterContext(patch.object(accounts, "get", return_value=self.acc))
        self.enterContext(patch.object(accounts, "remove"))
        self.enterContext(patch("backend.portal.access_token_needs_refresh", return_value=False))
        self.boot = self.enterContext(patch.object(appcore, "_bootstrap_and_register", return_value=self.acc))
        self.queue = self.enterContext(patch.object(history.HistoryService, "_queue", return_value=[POOLS["NormalSummon"]]))

    def query(self, task, code="", status="ok"):
        result = bot_worker.dispatch({"action": "run", "task": task, "code": code,
                                      "auth": {"user_id": "fixture", "access_token": "dummy"}})
        self.assertEqual(result["status"], status, result)
        lines = result.get("details", [])
        self.assertLessEqual(len(lines), 8)
        self.assertNotIn("private_oid", str(lines))
        return "\n".join(lines)

    def test_saved_history_survives_new_service_and_sync_is_idempotent(self):
        self.assertIn("新增 6 抽", self.query("draw_history"))
        self.assertTrue((self.root / "records.sqlite3").is_file())
        self.assertIn("紫烟", self.query("draw_history", "常规 角色 1"))
        self.assertIn("第 2/2 页", self.query("draw_history", "常规 明细 2"))
        self.assertEqual(self.client.call.call_count, 1)
        self.assertIn("新增 0 抽", self.query("draw_history", "同步"))
        self.client.aid = "player-b"
        self.client.call.return_value = response([])
        self.assertIn("已保存 0 抽", self.query("draw_history"))
        self.client.aid = "player-a"
        self.assertIn("已保存 6 抽", self.query("draw_history"))

    def test_partial_and_mystic(self):
        self.queue.return_value = [POOLS["NormalSummon"], POOLS["MysticSummon"]]
        self.client.call.side_effect = [response(["H166"]), GameError("not public")]
        lines = self.query("draw_history", status="partial")
        self.assertIn("1/2", lines)
        self.assertNotIn("not public", lines)
        self.client.call.assert_called_with("SummonLogHandler.QueryMysticSummonLogs", {})
        self.assertIsNone(history.HistoryStore(self.root).read(history.account_key(self.acc))[2])
        self.client.call.side_effect = [response(["H166"]), response(["H124"], prefix="m")]
        self.assertIn("已保存 2 抽", self.query("draw_history", "同步"))

    def test_luck_uses_real_rating_and_returns_no_history_on_board_refresh(self):
        now = 1_800_000_000_000
        self.queue.return_value = [POOLS['GalaxySummon'], POOLS['MysticSummon']]
        self.client.call.side_effect = [response(["H166"] * 10, stamp=now, prefix="g"),
                                        response(["H166"] * 20, stamp=now, prefix="m")]
        request = {"action": "run", "task": "draw_history", "code": "榜单", "rateLuck": True,
                   "auth": {"user_id": "fixture", "access_token": "dummy"}}
        with patch.object(history.game_clock, "now_ms", return_value=now):
            result = bot_worker.dispatch(request)
            pools, draws, _ = history.HistoryStore(self.root).read(history.account_key(self.acc))
            _, hits = history.analyze(pools, draws)
            expected = history.recent_rating(pools, draws, hits, now)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["luck"], {"version": 1, "samples": 30, "window": expected["start"],
                                         "asOf": now, "score": round(expected["percentile"] * 100)})
        self.assertEqual(result["details"], ["抽卡记录已同步。"])
        self.client.call.side_effect = GameError("failed")
        self.assertNotIn("luck", bot_worker.dispatch(request))
        self.assertNotIn("luck", bot_worker.dispatch({**request, "code": ""}))

    def test_zero_hits_and_unknown_probabilities_are_distinct(self):
        now = 1_800_000_000_000
        pool = POOLS["NormalSummon"]
        draws = [{"pool_id": pool["id"], "time_ms": now, "id": str(i)} for i in range(30)]
        rating = history.recent_rating([pool], draws, [], now, include_zero=True)
        self.assertGreater(rating["percentile"], 0)
        self.assertLess(rating["percentile"], 50)
        with patch.object(history.gacha, "catalog", return_value={}):
            self.assertIsNone(history.recent_rating([pool], draws, [], now, include_zero=True)["percentile"])

    def test_requires_durable_root(self):
        del os.environ["ARK_BOT_HISTORY_DIR"]
        self.query("draw_history", status="not_started")
        self.client.call.assert_not_called()

    def test_listing_and_real_recommendations(self):
        self.assertIn("匹配 0 件", self.query("gear_list", "传说"))
        lines = self.query("gear_list", "85 命中 戒指 史诗 第1页")
        token = lines.splitlines()[1].split()[0]
        self.assertRegex(token, "^[a-f0-9]{10}$")
        for mode in ("换装", "利用率", "适配", "综合"):
            detail = self.query("gear_fit", token + " " + mode)
            self.assertIn("欧贝恩丝", detail)
            self.assertIn("高速控场", detail)
            self.assertIn("进度" if mode == "换装" else "利用", detail)
        self.assertIn("全部", self.query("gear_fit", token + " 综合 全部"))
        self.client.aid = "other"
        self.query("gear_fit", token, "not_started")
        self.client.aid = "player-a"
        self.raw["Enhance"] = 14
        self.query("gear_fit", token, "not_started")
        self.client.call.assert_not_called()

    def test_invalid_before_login(self):
        for task, code in (("gear_list", "85 75"), ("gear_fit", "0011223344 换装 全部"),
                           ("gear_fit", "private_oid"), ("draw_history", "../other"), ("draw_history", "UP 角色 0")):
            self.query(task, code, "invalid")
        self.boot.assert_not_called()
