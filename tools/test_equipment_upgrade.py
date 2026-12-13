"""Offline API regression for fit sorting and account-scoped single-slot comparisons."""
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from backend import appcore, equipment_fit, runtime_data
from backend.server import _route_api
from backend.tasks import parse_equipment
from tools.test_equipment_fit import gear, sample_items


def hero(oid, sid="H166"):
    return {"_id": {"$oid": oid}, "StaticID": sid, "LV": 60, "Star": 6, "AwakenLV": 6,
            "ImprintLV": 0, "IsSelfImprint": False}


def card(raw):
    return equipment_fit.card_input(parse_equipment(raw))


def rank(equipment, **options):
    return _route_api("POST", "/api/equipment-fit/rank", {"equipment": equipment, **options}, {})


def upgrade(equipment):
    return rank(equipment, mode="upgrade", account="alpha", candidateScope="owned")


def delta(row, stat):
    return next(d for d in row["statDeltas"] if d["stat"] == stat)


class UpgradeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        registry = runtime_data.Registry()
        registry.loaded = True
        cls.enterClassContext(patch.object(runtime_data, "registry", registry))
        cls.enterClassContext(patch.object(appcore.encyclopedia_service, "catalog", return_value={}))

    def setUp(self):
        self.roles = [hero("a")]
        self.items = []
        self.state = {"EquipmentContainer": {"Datas": self.items}, "RoleDataContainer": {"Roles": self.roles},
                      "Artifacts": {"Datas": []}}
        self.client = SimpleNamespace(account_state=self.state)
        accounts = {"alpha": SimpleNamespace(client=self.client),
                    "beta": SimpleNamespace(client=SimpleNamespace(account_state=deepcopy(self.state)))}
        self.enterContext(patch.object(appcore.accounts, "get", side_effect=accounts.get))
        self.piece = card(sample_items()[0])

    def test_sorts_preserve_profiles_and_do_not_pollute_cache(self):
        first = rank(self.piece)
        self.assertEqual(first["sort"], "combined")
        self.assertTrue(any(r["rankPoints"] > r["fitPoints"] for r in first["rows"]))
        for sort, field in (("fit", "fitPoints"), ("usage", "subPoints")):
            rows = rank(self.piece, sort=sort)["rows"]
            self.assertEqual([r["rankPoints"] for r in rows], sorted((r[field] for r in rows), reverse=True))
            self.assertEqual({r["roleId"]: r["profileId"] for r in rows},
                             {r["roleId"]: r["profileId"] for r in first["rows"]})
            self.assertFalse(any(s["code"] == "community_tier" for r in rows for s in r["reasons"]))
            self.assertTrue(all(r["setPoints"] is not None for r in rows))
        self.assertEqual(rank(self.piece), first)
        self.assertEqual(rank({**self.piece, "subs": []}, sort="usage")["sort"], "fit")

    def test_inventory_bound_to_account_and_mode(self):
        self.items.append(sample_items()[0])
        ref = {"source": "inventory", "instanceId": "one", "main": {"type": "AttackValue", "value": 9999}}
        for opts, status in (({"mode": "upgrade"}, 400), ({"sort": "bad"}, 400),
                             ({"mode": "upgrade", "candidateScope": "owned"}, 401),
                             ({"mode": "upgrade", "candidateScope": "owned", "account": "beta"}, 404)):
            with self.assertRaises(appcore.ApiError) as error:
                rank(ref, **opts)
            self.assertEqual(error.exception.status, status)
        self.assertEqual(upgrade(ref)["rows"], upgrade(self.piece)["rows"])

    def test_passive_and_crit_cap_are_instance_specific(self):
        self.roles.append(hero("b"))
        self.items.append(gear("neck", "E0104", "Critical", ("CriticalRate", .55), [], wearer="a"))
        original = deepcopy(self.state)
        result = upgrade(self.piece)
        self.assertEqual(self.state, original)
        first, last = result["rows"]
        self.assertEqual([first["copy"], last["copy"]], [2, 1])
        self.assertEqual(delta(first, "CriticalRate")["before"], 65)
        self.assertEqual(last["critOverflow"], {"before": 20, "after": 24})
        reduced = {**self.piece, "subs": [p for p in self.piece["subs"] if p["type"] != "CriticalRate"]}
        without = {r["copy"]: r for r in upgrade(reduced)["rows"]}
        self.assertEqual(last["upgradePoints"], without[1]["upgradePoints"])
        self.assertGreater(first["upgradePoints"], without[2]["upgradePoints"])
        self.roles.reverse()
        self.assertEqual(upgrade(self.piece)["rows"], result["rows"])
        self.items.clear()
        self.assertNotEqual(upgrade(self.piece)["snapshotFingerprint"], result["snapshotFingerprint"])

    def test_yuri_ignores_both_crits_and_aubrynn_uses_control(self):
        self.roles[:] = [hero("a", "H184"), hero("b", "H124")]
        ring = card(gear("ring", "E0105", "Hit", ("EffectHitRate", .6), [
            ("SpeedValue", 2), ("CriticalRate", .17), ("CriticalDamageRate", .04), ("AttackRate", .07)], rarity=3))
        rows = {r["roleId"]: r for r in upgrade(ring)["rows"]}
        self.assertEqual(rows["H124"]["profileId"], "opener")
        self.assertTrue(rows["H124"]["skillName"])
        yuri = rows["H184"]
        for key in ("CriticalRate", "CriticalDamageRate"):
            self.assertFalse(delta(yuri, key)["weighted"])
        self.assertNotIn("critOverflow", yuri)

    def test_equipped_zero_and_negative_are_preserved(self):
        self.roles.append(hero("b"))
        self.items.extend([gear("old", "E0221", "Destruction", ("AttackValue", 500), [("HPRate", .2)], wearer="a"),
                           gear("new", "E0221", "Destruction", ("AttackValue", 100), [("HPRate", .04)], wearer="b")])
        result = upgrade({"source": "inventory", "instanceId": "new"})
        zero, negative = result["rows"]
        self.assertEqual(result["wearer"], "紫烟")
        self.assertTrue(result["noImprovement"])
        self.assertEqual((zero["upgradeStatus"], zero["upgradePoints"], zero["statDeltas"]), ("equipped", 0, []))
        self.assertLess(negative["upgradePoints"], 0)
        self.assertEqual(delta(negative, "Attack")["delta"], -400)
        self.assertEqual(delta(negative, "HP")["target"], "23000+")

    def test_repeated_two_piece_set_and_break(self):
        self.items.extend(gear(str(i), "E010" + str(i), "Critical", (stat, value), [], wearer="a")
                          for i, stat, value in [(1, "AttackValue", 100), (2, "HPValue", 500), (3, "DefenceValue", 60)])
        self.items.extend([gear("old", "E0165", "Health", ("HPRate", .6), [], wearer="a"),
                           gear("boots", "E0166", "Health", ("SpeedValue", 40), [], wearer="a")])
        row = upgrade(card(gear("ring", "E0105", "Critical", ("HPRate", .6), [])))["rows"][0]
        self.assertEqual(row["setsLost"][0]["setId"], "Health")
        self.assertEqual(row["setsActivated"][0]["setId"], "Critical")
        self.assertEqual(delta(row, "CriticalRate")["delta"], 12)
        self.assertLess(delta(row, "HP")["delta"], 0)

    def test_conditional_sets_retain_known_deltas(self):
        self.items.append(gear("old", "E0281", "Immunity", ("AttackValue", 500), [], wearer="a"))
        result = upgrade(card(gear("ring", "E0285", "Immunity", ("HPRate", .6), [])))
        row = result["rows"][0]
        self.assertEqual(row["upgradeStatus"], "conditional_set")
        self.assertIsNone(row["upgradePoints"])
        self.assertTrue(row["statDeltas"])
        self.assertFalse(result["noImprovement"])

    def test_incomplete_data_is_not_treated_as_empty(self):
        self.roles.append(hero("b"))
        self.items.extend([dict(sample_items()[0], EquipRole="a"), dict(sample_items()[1], EquipRole="a")])
        result = upgrade(self.piece)
        self.assertEqual(result["pendingCount"], 1)
        self.assertIsNone(result["rows"][-1]["upgradePoints"])
        self.items.clear()
        self.state["Artifacts"]["Datas"].append({"StaticID": "unknown", "EquipRole": "b", "LV": 1})
        self.assertEqual(upgrade(self.piece)["pendingCount"], 1)
        self.state["Artifacts"]["Datas"][0]["StaticID"] = "A0001"
        self.assertEqual(upgrade(self.piece)["pendingCount"], 0)
        self.client.connection_status = lambda: {"connected": False}
        self.assertIn("snapshot_incomplete", upgrade(self.piece)["issues"])
        self.client.connection_status = lambda: {"connected": True}
        del self.state["Artifacts"]
        self.assertEqual(upgrade(self.piece)["resolvedMode"], "fit")
        self.assertIn("candidate_incomplete", upgrade({**self.piece, "main": {}})["issues"])

    def test_full_self_imprint_and_progress_breakdown(self):
        ring = card(gear("ring", "E0165", "Health", ("HPRate", .6), [("SpeedValue", 4)]))
        initial = upgrade(ring)["rows"][0]
        self.roles[0].update(ImprintLV=7, IsSelfImprint=True)
        full = upgrade(ring)["rows"][0]
        self.assertGreater(delta(full, "HP")["before"], delta(initial, "HP")["before"])
        self.assertAlmostEqual(sum(d["progressDelta"] for d in full["statDeltas"]),
                               full["upgradePoints"] / 100, delta=.01)

    def test_nonstacking_immunity_does_not_create_second_activation(self):
        self.items.extend(gear(str(i), "E028" + str(i), "Immunity", (stat, value), [], wearer="a")
                          for i, stat, value in [(1, "AttackValue", 100), (2, "HPValue", 500), (3, "DefenceValue", 60)])
        row = upgrade(card(gear("ring", "E0285", "Immunity", ("HPRate", .6), [])))["rows"][0]
        self.assertEqual(row["setsActivated"], [])
        self.assertEqual(row["upgradeStatus"], "ready")

    def test_launch_level_cards(self):
        for raw in sample_items():
            result = upgrade(card(raw))
            self.assertEqual(result["resolvedMode"], "upgrade")
            self.assertEqual(result["rows"][0]["upgradeStatus"], "ready")


if __name__ == "__main__":
    unittest.main()
