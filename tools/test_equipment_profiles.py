"""Offline regression checks for the November guide and observed inventory cards."""
from dataclasses import replace
import unittest

from backend import equipment_fit, equipment_profiles, runtime_data


class ProfileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.snapshot = runtime_data.Snapshot()
        cls.fit = equipment_fit.FitEngine(cls.snapshot)
        cls.heroes = tuple(sorted(cls.fit.catalog_ids))

    def ring(self, set_id, main, subs, *, rarity=4, enhance=15):
        static = "E0105" if set_id in ("Hit", "Speed") else "E0225"
        return self.fit.prepare({"staticId": static, "setId": set_id, "enhance": enhance, "rarity": rarity,
                                 "main": {"type": main, "value": 1188 if main == "HPValue" else .60},
                                 "subs": [{"type": stat, "value": amount} for stat, amount in subs.items()]})

    def hit_ring(self):
        return self.ring("Hit", "EffectHitRate", {"SpeedValue": 2, "CriticalDamageRate": .04,
                                                   "CriticalRate": .17, "AttackRate": .07}, rarity=3)

    def rank(self, item):
        rows, _ = self.fit.ranking(item, self.heroes)
        return {row["roleId"]: {**row, "rank": index} for index, row in enumerate(rows, 1)}

    def test_hit_ring_selects_control_and_identifies_wasted_double_crit(self):
        rows = self.rank(self.hit_ring())
        aubrynn, yuri = rows["H124"], rows["H184"]
        self.assertEqual(aubrynn["profileId"], "opener")
        self.assertEqual(aubrynn["mainPoints"], 10000)
        self.assertIn({"code": "skill_evidence", "skillId": "H124S3", "profileId": "opener",
                       "awakened": True}, aubrynn["reasons"])
        self.assertEqual(yuri["profileId"], "dot")
        self.assertGreater(yuri["rank"], 5)
        self.assertAlmostEqual(yuri["invalidRolls"], .17 / .05 + .04 / .07, places=4)
        self.assertAlmostEqual(yuri["invalidRolls"] / yuri["rolls"], .7428, places=4)
        self.assertLessEqual(yuri["subPoints"], 2572)
        self.assertIn({"code": "no_crit", "skillId": "H184S2"}, yuri["reasons"])
        self.assertGreater(len({r["fitPoints"] for r in rows.values()}), 100)
        self.assertTrue(all(r["mainPoints"] >= 5000 for r in list(rows.values())[:5]))

    def test_build_changes_with_item_and_waste_reduces_rank(self):
        attack = self.ring("Destruction", "AttackRate", {"CriticalRate": .14, "CriticalDamageRate": .08,
                                                         "SpeedValue": 11, "HPValue": 170})
        self.assertEqual(self.rank(attack)["H124"]["profileId"], "fastCrit")
        better = self.ring("Hit", "EffectHitRate", {"SpeedValue": 12, "HPRate": .1, "AttackRate": .15,
                                                     "DefenceRate": .07}, rarity=3)
        a, b = self.rank(better)["H184"], self.rank(self.hit_ring())["H184"]
        self.assertLess(a["rank"], b["rank"])
        self.assertGreater(a["fitPoints"], b["fitPoints"])
        self.assertEqual(a["invalidRolls"], 0)

    def test_shien_is_not_a_healer(self):
        speed = self.ring("Speed", "HPValue", {"DefenceRate": .12, "ResistanceRate": .06,
                                                "SpeedValue": 5, "DefenceValue": 30}, enhance=6)
        counter = self.ring("Counter", "HPRate", {"CriticalRate": .13, "CriticalDamageRate": .22,
                                                   "DefenceRate": .08, "SpeedValue": 3})
        low, high = self.rank(speed)["H166"], self.rank(counter)["H166"]
        self.assertEqual(low["profileId"], "counterHP")
        self.assertGreater(low["rank"], 5)
        self.assertLessEqual(high["rank"], 5)
        self.assertGreater(high["subPoints"], low["subPoints"])
        facts = self.fit.mechanics["H166"]
        self.assertEqual(facts.evidence["conditionalRevive"], "H166S3")
        self.assertNotIn("support", facts.evidence)
        self.assertAlmostEqual(facts.base["CriticalRate"], .65)
        self.assertGreater(self.fit.profiles["H166"][0].weights["CriticalRate"], .55)
        self.assertGreater(self.fit.profiles["H166"][0].weights["CriticalDamageRate"], .85)

    def test_global_crit_constraints_and_skill_local_flags(self):
        never = {"H148", "H179", "H184", "H186", "H189", "H206", "H611", "H804", "H202"}
        for role in never:
            facts = self.fit.mechanics[role]
            self.assertEqual(facts.crit, "never")
            for build in self.fit.profiles[role]:
                self.assertEqual(build.weights["CriticalRate"], 0)
                self.assertEqual(build.weights["CriticalDamageRate"], 0)
                self.assertNotIn(build.key, equipment_profiles.OFFENSIVE)
                for name in ("Critical", "Destruction"):
                    self.assertEqual(self.fit._set_fit(build, name, facts)[0], 0)
        necklace = self.fit.prepare({"staticId": "E0404", "setId": "Attack", "rarity": 4,
                                    "main": {"type": "CriticalDamageRate", "value": .6}, "subs": []})
        self.assertFalse(never.intersection(self.rank(necklace)))
        for role in ("H011", "H171"):
            self.assertEqual(self.fit.mechanics[role].unused, {"CriticalRate"})
            self.assertGreater(self.fit.profiles[role][0].weights["CriticalDamageRate"], .7)
        for role in ("H007", "H031", "H113"):
            self.assertFalse(self.fit.mechanics[role].unused)
        self.assertEqual(self.fit.mechanics["H113"].attacks["H113S4"], "guaranteed")
        self.assertEqual(self.fit.mechanics["H156"].evidence["support"], "H156S4")

    def test_ignore_resist_awakening_and_passive_text(self):
        # The normal HitRate buff is unrelated to EffectHitRate on gear.
        self.assertAlmostEqual(self.fit.mechanics["H124"].base["EffectHitRate"], .18)
        skill = {"AttRate": "1", "TargetType": "All", "Dynamic": {"DynamicField1": {
            "name": "Fun", "value": {"Fun": "AddStatus", "FID": "Stun", "IgnoreResist": 1}}}}
        tables = {"Skill": {"S1": skill, "S2": {"SkillType": "Passive"}}, "RoleProperty": {},
                  "Status": {"Stun": {"Group": "Stun"}}}
        role = {"SkillIDs": "S1~S2"}
        facts = equipment_profiles.analyze("X", role, tables, (), {"T_Skill_Description_S2": "攻击时不会发生暴击。"})
        self.assertEqual(facts.crit, "never")
        self.assertFalse(facts.debuffs)
        self.assertNotIn("opener", facts.evidence)
        tables["RoleAwaken"] = {"X": {"3": {"EnhanceSkill": "S1", "Dynamic": {"SkillProp.DynamicField2": {
            "name": "Fun", "value": {"Fun": "AddStatus", "FID": "Stun"}}}}}}
        facts = equipment_profiles.analyze("X", role, tables, (), {})
        self.assertEqual(facts.evidence["opener"], "S1")
        self.assertEqual(facts.debuffs, {"S1"})

    def test_guide_matches_catalog_and_legal_slots(self):
        guide = self.fit.guide
        catalog = {row["id"]: row["name"] for row in self.snapshot.read("assets/encyclopedia/index.json")["characters"]}
        rows = guide["emptyRows"][:]
        self.assertEqual(len(guide["roles"]), 124)
        for key, record in guide["roles"].items():
            self.assertEqual(catalog[key], record["name"])
            rows.append(record["sourceRow"])
            if key in self.fit.community["roles"]:
                self.assertEqual(record["sourceRow"], self.fit.community["roles"][key]["sourceRow"])
            for plan in record["sets"]:
                self.assertLessEqual(sum(self.fit.set_counts[s] for s in plan), 6)
            for build in record["builds"]:
                self.assertIn(build["profile"], self.fit.templates)
                self.assertTrue(set(build["useful"]) <= equipment_fit.PROP_CN.keys())
                for plan in build["main"]:
                    for slot, stat in zip(guide["mainOrder"], plan, strict=True):
                        self.assertIn(stat, equipment_fit.BASE_MAIN | equipment_fit.ACCESSORY_MAIN[slot] | {None})
        self.assertEqual(sorted(rows), list(range(1, guide["sourceRows"] + 1)))
        self.assertEqual(guide["roles"]["H166"]["targets"]["HP"], "23000+")
        self.assertEqual(guide["roles"]["H184"]["targets"]["EffectHitRate"], "150+")
        self.assertTrue(all(self.fit.profiles[i] for i in self.heroes))

    def test_fixed_main_and_roll_accounting(self):
        ring = self.hit_ring()
        for level in (85, 78, 75, 70):
            item = replace(ring, main="HPValue", level=level, rolls=())
            profile = self.fit.profiles["H166"][0]
            facts = self.fit.mechanics["H166"]
            self.assertLess(self.fit._main_fit(item, profile, facts),
                            self.fit._main_fit(replace(item, main="HPRate"), profile, facts))
        for row in self.rank(ring).values():
            self.assertAlmostEqual(row["rolls"], row["effectiveRolls"] + row["wastedRolls"], delta=.00011)
            self.assertLessEqual(row["invalidRolls"], row["wastedRolls"])
            self.assertTrue(all(0 <= entry["usage"] <= 1 for entry in row["statUsage"]))
            if row["rankLimit"] is not None:
                self.assertLessEqual(row["rankPoints"], row["rankLimit"])
