"""Regression coverage for equipment fit and account-scoped equipment reads."""
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from backend import appcore, equipment_fit, runtime_data
from backend.server import _route_api
from backend.tasks import parse_equipment


def gear(instance, static_id, set_id, main, subs, *, rarity=4, enhance=0, wearer=None):
    return {"_id": {"$oid": instance}, "StaticID": static_id, "Set": set_id, "ClassLV": rarity,
            "Enhance": enhance, "EquipRole": {"$oid": wearer} if wearer else None,
            "MainProp": {"PropertyType": main[0], "Value": main[1]}, "SubProps": {
                "SourceValues": [{"PropertyType": stat, "Value": amount} for stat, amount in subs]}}


def sample_items():
    return [
        gear("one", "E0221", "Destruction", ("AttackValue", 100),
             [("HPValue", 179), ("SpeedValue", 2), ("CriticalRate", .04), ("CriticalDamageRate", .06)]),
        gear("two", "E0421", "Immunity", ("AttackValue", 475),
             [("DefenceRate", .22), ("HPRate", .19), ("SpeedValue", 11)], enhance=15, wearer="a"),
        gear("three", "E0404", "Attack", ("CriticalDamageRate", .6),
             [("AttackRate", .24), ("CriticalRate", .08)], enhance=15),
        gear("four", "E0096", "Speed", ("SpeedValue", 35),
             [("HPRate", .13), ("EffectHitRate", .09)], rarity=3, enhance=15),
    ]


class EquipmentFitTests(unittest.TestCase):
    def setUp(self):
        self.registry = runtime_data.Registry()
        self.registry.loaded = True
        self.enterContext(patch.object(runtime_data, "registry", self.registry))
        self.enterContext(patch.object(appcore.encyclopedia_service, "catalog", return_value={}))
        self.items = sample_items()
        self.state = {"EquipmentContainer": {"Datas": self.items}, "RoleDataContainer": {"Roles": [
            {"_id": {"$oid": "a"}, "StaticID": "H134"}, {"_id": {"$oid": "b"}, "StaticID": "H142"},
        ]}}
        beta = {"EquipmentContainer": {"Datas": []}, "RoleDataContainer": {"Roles": []}}
        self.accounts = {key: SimpleNamespace(client=SimpleNamespace(account_state=state))
                         for key, state in (("alpha", self.state), ("beta", beta))}
        self.enterContext(patch.object(appcore.accounts, "get", side_effect=self.accounts.get))

    def card_result(self, raw, **kwargs):
        equipment = equipment_fit.card_input(parse_equipment(raw))
        return _route_api("POST", "/api/equipment-fit/rank", {"equipment": equipment, **kwargs}, {})

    def test_launch_levels_and_extended_event_rolls(self):
        expected_levels = [85, 78, 75, 70]
        for raw, level in zip(self.items, expected_levels):
            with self.subTest(level=level):
                card = parse_equipment(raw)
                self.assertEqual(card["level"], level)
                rank = self.card_result(raw)
                self.assertEqual(rank["status"], "ready")
                self.assertGreater(rank["evaluatedCount"], 100)
                self.assertGreater(len(rank["rows"]), 5)
                self.assertEqual(rank["rows"], self.card_result(raw)["rows"])
                self.assertEqual([row["rankPoints"] for row in rank["rows"]],
                                 sorted((row["rankPoints"] for row in rank["rows"]), reverse=True))
        fit = equipment_fit.engine()
        self.assertEqual(fit.reference_rolls(85, 4), fit.reference_rolls(78, 4))
        self.assertEqual(fit.reference_rolls(85, 4), fit.reference_rolls(75, 4))
        self.assertEqual(fit.reference_rolls(70, 3)["HPRate"], .07)
        self.assertEqual(fit.reference_rolls(70, 2)["HPRate"], .06)
        card = parse_equipment(self.items[0])
        self.assertEqual(card["auxScore"], 35)
        card["subProps"][1]["value"] = 5
        item = fit.prepare(equipment_fit.card_input(card))
        self.assertIn(("SpeedValue", 5, 1.25), item.rolls)

    def test_owned_filter_preserves_order_and_profile_evidence(self):
        all_roles = self.card_result(self.items[0])["rows"]
        owned = self.card_result(self.items[0], account="alpha", candidateScope="owned")["rows"]
        self.assertEqual([row["roleId"] for row in owned],
                         [row["roleId"] for row in all_roles if row["roleId"] in {"H134", "H142"}])
        self.assertEqual([row["rank"] for row in owned], [1, 2])
        self.assertEqual({row["roleId"]: row["profileId"] for row in owned}, {"H134": "defence", "H142": "fixed"})
        erica = next(row for row in all_roles if row["roleId"] == "H011")
        self.assertTrue(any(reason["code"] == "guaranteed_crit" for reason in erica["reasons"]))
        noncritical = next(row for row in all_roles if row["roleId"] == "H202")
        self.assertTrue(any(reason["code"] == "no_crit" for reason in noncritical["reasons"]))
        self.assertEqual(self.card_result(self.items[0], account="beta", candidateScope="owned")["status"], "empty")

    def test_inventory_filters_and_scope(self):
        saved = deepcopy(self.state)
        items = _route_api("GET", "/api/equipment-fit/items", {}, {"account": "alpha", "level": "78", "slot": "weapon"})
        self.assertEqual(items["total"], 1)
        self.assertEqual(items["items"][0]["instanceId"], "two")
        self.assertEqual(items["items"][0]["wearer"], "奥柏丝蒂恩")
        body = {"account": "alpha", "equipment": {"source": "inventory", "instanceId": "two"}}
        self.assertEqual(_route_api("POST", "/api/equipment-fit/rank", body, {})["rows"],
                         self.card_result(self.items[1])["rows"])
        with self.assertRaises(appcore.ApiError) as denied:
            _route_api("POST", "/api/equipment-fit/rank", {**body, "account": "beta"}, {})
        self.assertEqual(denied.exception.status, 404)
        with self.assertRaises(appcore.ApiError) as login:
            _route_api("GET", "/api/equipment-fit/items", {}, {})
        self.assertEqual(login.exception.status, 401)
        self.assertEqual(self.state, saved)

    def test_inventory_combined_filters_sort_all_pages(self):
        for index in range(30):
            item = gear(f"bulk-{index:02}", "E0221", "Destruction", ("AttackValue", 100),
                        [("SpeedValue", index)], rarity=4)
            item.pop("Enhance")
            item["LV"] = index % 16
            self.items.append(item)
        other = gear("other", "E0221", "Destruction", ("AttackValue", 100), [], rarity=3)
        self.items.append(other)
        filters = {"account": "alpha", "level": "85", "slot": "weapon", "set": "Destruction",
                   "rarity": "4", "sort": "score-desc"}
        first = _route_api("GET", "/api/equipment-fit/items", {}, filters)
        second = _route_api("GET", "/api/equipment-fit/items", {}, {**filters, "page": "2"})
        self.assertEqual((first["total"], len(first["items"]), len(second["items"])), (31, 24, 7))
        both = first["items"] + second["items"]
        self.assertEqual(len({item["instanceId"] for item in both}), 31)
        scores = [item["card"]["auxScore"] for item in both]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertEqual(first["items"][0]["instanceId"], "bulk-29")
        self.assertEqual(first["items"][0]["card"]["enhance"], 13)
        self.assertEqual(first["items"][0]["enhanceCount"], 4)
        self.assertTrue({85, 78, 75, 70, 88}.issubset(first["filters"]["levels"]))
        self.assertEqual(first["filters"], second["filters"])
        for invalid in ({"level": "999"}, {"set": "bad"}, {"rarity": "5"}, {"sort": "unknown"}):
            with self.assertRaises(appcore.ApiError) as rejected:
                _route_api("GET", "/api/equipment-fit/items", {}, {**filters, **invalid})
            self.assertEqual(rejected.exception.status, 400)

    def test_inventory_orders_and_unknown_metrics(self):
        oldest, explicit, unknown = self.items[:3]
        oldest["_id"]["$oid"] = "659200800000000000000001"
        explicit["ObtainTime"] = {"$date": {"$numberLong": "1735689600000"}}
        unknown["CreateTime"] = {"$date": "invalid"}
        unknown.pop("Enhance")
        unknown.pop("SubProps")
        self.items.pop()

        def listing(sort):
            return appcore.equipment_fit_items("alpha", sort=sort)["items"]

        for metric in ("obtained", "score", "enhance"):
            with self.subTest(metric=metric):
                desc, asc = listing(f"{metric}-desc"), listing(f"{metric}-asc")
                self.assertEqual([item["instanceId"] for item in desc], ["two", oldest["_id"]["$oid"], "three"])
                self.assertEqual([item["instanceId"] for item in asc], [oldest["_id"]["$oid"], "two", "three"])
        newest, older, missing = listing("obtained-desc")
        self.assertEqual((newest["obtainedAt"], newest["obtainedAtEstimated"]), (1735689600000, False))
        self.assertEqual((older["obtainedAt"], older["obtainedAtEstimated"]), (1704067200000, True))
        self.assertIsNone(missing["obtainedAt"])
        self.assertIsNone(missing["card"]["auxScore"])
        self.assertIsNone(missing["enhanceCount"])

    def test_missing_legacy_and_invalid_inputs(self):
        fixture = equipment_fit.card_input(parse_equipment(self.items[0]))
        fixture.pop("subs")
        self.assertIn("subs_unknown", appcore.equipment_fit_rank({"equipment": fixture})["issues"])
        legacy = {"staticId": "E0221", "rarity": 4, "setId": "Destruction",
                  "subs": [{"type": "CriticalRate", "text": "4%"}]}
        result = appcore.equipment_fit_rank({"equipment": legacy})
        self.assertEqual(result["inputPrecision"], "display")
        self.assertIn("display_precision", result["issues"])
        unknown = appcore.equipment_fit_rank({"equipment": {"staticId": "NO_SUCH_ITEM"}})
        self.assertEqual(unknown["status"], "unavailable")
        invalid = {**legacy, "subs": [{"type": "CriticalRate", "value": float("inf")}]}
        with self.assertRaises(appcore.ApiError) as error:
            appcore.equipment_fit_rank({"equipment": invalid})
        self.assertEqual(error.exception.status, 400)
        invalid["subs"] = legacy["subs"] * 2
        with self.assertRaises(appcore.ApiError) as error:
            appcore.equipment_fit_rank({"equipment": invalid})
        self.assertEqual(error.exception.status, 400)

    def test_community_tiers_boost_only_existing_matches(self):
        fit = equipment_fit.engine()
        rated = fit.community["roles"]
        self.assertEqual(len(rated), 66)
        self.assertEqual(rated["H142"]["sourceRow"], 52)
        item = fit.prepare(equipment_fit.card_input(parse_equipment(self.items[0])))
        roles = ("H134", "H167", "H202", "H999")
        neutral = equipment_fit.FitEngine(runtime_data.snapshot())
        neutral.community = {}
        baseline, _ = neutral.ranking(item, roles)
        rows, _ = fit.ranking(item, roles)
        self.assertEqual({row["roleId"]: row["fitPoints"] for row in rows},
                         {row["roleId"]: row["fitPoints"] for row in baseline})
        by_id = {row["roleId"]: row for row in rows}
        for role_id, bps in (("H134", 200), ("H167", 500), ("H202", 0)):
            row = by_id[role_id]
            points = row["fitPoints"]
            self.assertEqual(row["rankPoints"], points + (points * bps + 5000) // 10000)
            self.assertEqual(any(reason["code"] == "community_tier" for reason in row["reasons"]), bps > 0)
        self.assertNotIn("H999", by_id)
