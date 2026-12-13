"""Read-only, single-item equipment fit using the pinned game-data snapshot."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
import math
import re

from . import equipment_profiles as profiles
from . import runtime_data as resources
from .tasks import CLASSLV_TIER, PROP_CN, SET_CN, SLOT_CN, _aux_score, _oid


ALGORITHM_VERSION = "4"
FIT_SORTS = ("combined", "usage", "fit")
ACCESSORY_MAIN = {
    "necklace": {"CriticalRate", "CriticalDamageRate"},
    "ring": {"EffectHitRate", "ResistanceRate"},
    "boots": {"SpeedValue"},
}
FIXED_MAIN = {"weapon": "AttackValue", "helmet": "HPValue", "armor": "DefenceValue"}
BASE_MAIN = {"AttackValue", "AttackRate", "DefenceValue", "DefenceRate", "HPValue", "HPRate"}
SET_ALIASES = {"Defence": "Defense", "Resistance": "Resist", "Flanking": "Pinch", "Riptide": "Torrent"}
SET_CONDITIONS = {
    "Rage": "target_debuff", "Penetration": "single_target", "Revenge": "lost_health",
    "Pinch": "flanking_attack", "Counter": "eligible_hit", "Immunity": "battle_start",
    "Injury": "injury_target", "Lifesteal": "damage_healing",
}


def inventory_filter_options(references):
    levels = {ref["level"] for ref in references.values() if type(ref.get("level")) is int}
    return {
        "levels": sorted(levels, reverse=True),
        "sets": [{"value": key, "label": label} for key, label in SET_CN.items()],
        "rarities": [{"value": key, "label": CLASSLV_TIER[key]} for key in sorted(CLASSLV_TIER, reverse=True)],
    }


def inventory_enhance_count(item):
    for key in ("LV", "Enhance", "EnhanceLevel"):
        value = item.get(key)
        if isinstance(value, str) and value.isdecimal() and len(value) <= 2:
            value = int(value)
        if type(value) in (int, float) and 0 <= value <= 15 and int(value) == value:
            return int(value) // 3
    return None


def inventory_aux_score(item):
    values = (item.get("SubProps") or {}).get("SourceValues")
    return _aux_score(values) if isinstance(values, list) else None


def _inventory_timestamp(value):
    if isinstance(value, dict):
        value = value.get("$date")
        if isinstance(value, dict):
            value = value.get("$numberLong")
    try:
        if isinstance(value, str) and not value.isdecimal():
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            value = parsed.timestamp() * 1000
        if not isinstance(value, bool) and 0 < float(value) < 253402300800000:
            return int(float(value))
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    return None


def inventory_obtained_time(item):
    for key in ("ObtainTime", "AcquireTime", "ObtainedAt", "CreateTime"):
        stamp = _inventory_timestamp(item.get(key))
        if stamp is not None:
            return stamp, key == "CreateTime"
    identifier = _oid(item.get("_id"))
    if isinstance(identifier, str) and re.fullmatch(r"[0-9a-fA-F]{24}", identifier):
        stamp = int(identifier[:8], 16) * 1000
        if stamp:
            return stamp, True
    return None, False


INVENTORY_SORTS = {
    "enhance": inventory_enhance_count,
    "score": inventory_aux_score,
    "obtained": lambda item: inventory_obtained_time(item)[0],
}
INVENTORY_SORT_ORDERS = {"level", *(f"{field}-{direction}" for field in INVENTORY_SORTS
                                  for direction in ("asc", "desc"))}


def inventory_sort_key(field, descending, item):
    value = INVENTORY_SORTS[field](item)
    if value is None:
        return True, 0
    return False, -value if descending else value


@dataclass(frozen=True)
class FitItem:
    slot: str
    main: str
    set_id: str
    rolls: tuple[tuple[str, float, float], ...]
    issues: tuple[str, ...]
    precision: str
    level: int = 0
    rarity: int | None = None


def card_input(card):
    """Project old and new display cards into the fit endpoint contract."""
    result = {
        "staticId": card.get("staticID"), "slot": card.get("slot"), "level": card.get("level"),
        "rarity": card.get("classLV"), "enhance": card.get("enhance"), "main": card.get("mainProp"),
    }
    if card.get("subPropsKnown", "subProps" in card):
        result["subs"] = card.get("subProps")
    if card.get("setKnown", "set" in card):
        result["setId"] = card.get("set")
    return result


def _prop(prop):
    if prop is None or prop == {}:
        return "", None, False
    if not isinstance(prop, dict):
        raise ValueError("装备词条格式无效")
    kind = prop.get("type", "")
    if not isinstance(kind, str) or len(kind) > 60:
        raise ValueError("装备词条类型无效")
    value = prop.get("value")
    approximate = False
    if value is None and kind in PROP_CN and isinstance(prop.get("text"), str):
        match = re.fullmatch(r"([0-9]{1,7})(%?)", prop["text"])
        if match and bool(match[2]) == PROP_CN[kind][1]:
            value = int(match[1]) / (100 if match[2] else 1)
            approximate = True
    if value is not None and (type(value) not in (int, float) or not 0 <= value <= 1_000_000):
        raise ValueError("装备词条数值无效")
    return kind, value, approximate


def _points(value):
    return math.floor(value * 10_000 + 0.5)


class FitEngine:
    def __init__(self, snapshot):
        self.profile_config = snapshot.read("assets/equipment_fit_profiles.json")
        self.rules = snapshot.read("assets/equipment_roll_rules.json")
        self.community = snapshot.read("assets/equipment_fit_meta.json", {})
        battle = snapshot.read("assets/abyss_battle_static.json")
        self.tables = battle["tables"]
        self.definitions = self.tables["Equipment"]
        self.set_counts = {key: int(row["Count"]) for key, row in self.tables["EquipmentSet"].items()}
        self.references = snapshot.read("backend/equip_ref.json", {})
        self.catalog_ids = frozenset(self.profile_config["catalogRoles"])
        self.templates = profiles.templates(self.profile_config)
        self.guide = snapshot.read("assets/equipment_fit_builds.json")
        texts = snapshot.read("assets/localization/loc_CHS_FINAL.json", {})
        self.skill_names = {sid: texts.get("T_Skill_NAME_" + sid) for sid in self.tables["Skill"]}
        baseline = frozenset(self.profile_config["baselineAttackSkills"])
        heroes = {role_id: role for role_id, role in self.tables["Role"].items() if role.get("IsHero") == "1"}
        self.mechanics = {key: profiles.analyze(key, role, self.tables, baseline, texts)
                          for key, role in heroes.items()}
        self.profiles = {key: profiles.builds(role, self.mechanics[key], self.templates,
                                              self.guide["roles"].get(key, {}))
                         for key, role in heroes.items()}
        self.versions = {"dataVersion": snapshot.version if snapshot.version != "bundled" else battle["version"],
                         "profileVersion": self.profile_config["version"], "rulesVersion": self.rules["version"],
                         "algorithmVersion": ALGORITHM_VERSION,
                         "buildVersion": self.guide["version"], "communityVersion": self.community.get("updatedOn")}

    @lru_cache(maxsize=64)
    def reference_rolls(self, level, rarity):
        for band in self.rules["bands"]:
            low, high = band["levels"]
            if low <= level <= high:
                values = band["grades"].get(str(rarity), [])
                maxima = {kind: column[-1] / (100 if PROP_CN[kind][1] else 1)
                          for kind, column in zip(self.rules["propertyOrder"], values)}
                maxima.update({kind: maxima[alias] for kind, alias in self.rules["sameRange"].items() if alias in maxima})
                return maxima
        return {}

    def prepare(self, data):
        static_id = data.get("staticId")
        if not isinstance(static_id, str) or not static_id or len(static_id) > 60:
            raise ValueError("装备静态 ID 无效")
        ref = self.references.get(static_id, {})
        level, slot = ref.get("level"), ref.get("slot")
        if type(level) is not int or slot not in SLOT_CN:
            return FitItem("", "", "", (), ("equipment_unknown",), "raw")
        if (data.get("slot") not in (None, "", slot) or data.get("level") not in (None, level)):
            raise ValueError("装备等级或部位与当前资料不符")
        rarity = data.get("rarity")
        if rarity is not None and (type(rarity) is not int or rarity not in range(5)):
            raise ValueError("装备品阶无效")
        issues = []
        main, main_value, approximate = _prop(data.get("main"))
        allowed = {FIXED_MAIN[slot]} if slot in FIXED_MAIN else BASE_MAIN | ACCESSORY_MAIN[slot]
        if main in PROP_CN and main not in allowed:
            raise ValueError("该部位的装备主属性无效")
        if slot in ACCESSORY_MAIN and (main_value is None or main not in allowed):
            issues.append("main_unknown")
            main = ""

        set_id = data.get("setId", "")
        if set_id is not None and (not isinstance(set_id, str) or len(set_id) > 60):
            raise ValueError("装备套装格式无效")
        set_id = SET_ALIASES.get(set_id, set_id)
        if "setId" not in data or set_id is None or (set_id and set_id not in self.set_counts):
            issues.append("set_unknown")
            set_id = ""
        allowed_sets = self.definitions.get(static_id, {}).get("Sets", "")
        if set_id and allowed_sets and set_id not in {SET_ALIASES.get(s, s) for s in allowed_sets.split("~")}:
            issues.append("set_conflict")
            set_id = ""

        source = data.get("subs")
        if source is not None and (not isinstance(source, list) or len(source) > 4):
            raise ValueError("装备副属性列表无效")
        known = source is not None
        seen, rolls = set(), []
        maxima = self.reference_rolls(level, rarity)
        for value in source or ():
            prop, amount, approx = _prop(value)
            approximate |= approx
            if prop and (prop in seen or prop == main or prop == FIXED_MAIN.get(slot)):
                raise ValueError("装备属性重复")
            seen.add(prop)
            if prop not in maxima or amount is None:
                known = False
            elif amount > 0:
                rolls.append((prop, amount, amount / maxima[prop]))
        if not known:
            issues.append("roll_rules_unknown" if source and not maxima else "subs_unknown")
            rolls = []
        precision = "display" if approximate or data.get("inputPrecision") == "display" else "raw"
        if precision == "display":
            issues.append("display_precision")
        return FitItem(slot, main, set_id, tuple(sorted(rolls)), tuple(issues), precision, level, rarity)

    def _set_fit(self, build, set_id, facts):
        if ((set_id == "Critical" and "CriticalRate" in facts.unused) or
                (set_id == "Destruction" and "CriticalDamageRate" in facts.unused)):
            return 0, "invalid_set"
        if any(set_id in plan for plan in build.sets):
            return 1, "preferred_set"
        template = self.templates[build.key]
        for group, value in (("preferred", 1), ("alternative", .6)):
            if any(set_id in plan and sum(self.set_counts.get(part, 7) for part in plan) <= 6
                   for plan in template[group]):
                if build.sets:
                    return value * .6, "alternative_set" if group == "preferred" else "low_set_fit"
                return value, group + "_set"
        return .18, "low_set_fit"

    def _main_fit(self, item, build, facts):
        template = self.templates[build.key]
        slot, stat = item.slot, item.main
        if stat in facts.unused:
            return 0
        if build.weights[stat] == 0:
            return .12
        index = self.guide["mainOrder"].index(slot)
        explicit = {plan[index] for plan in build.guide.get("main", []) if plan[index]}
        if stat in explicit:
            score = 1
        else:
            if stat not in template.get("requiredMain", {}).get(slot, [stat]):
                return 0
            preferred, alternate = template["main"][slot]
            score = 1 if stat in preferred else .62 if stat in alternate else .12
            if explicit:
                score *= .62
        if stat in ("AttackValue", "DefenceValue", "HPValue"):
            # Compare at +15 for both mains, including unfinished gear. A guide
            # explicitly recommending the flat main is evidence in its favour.
            family = stat.removesuffix("Value")
            maximum = self.rules.get("maxMain", {}).get(str(item.level), {})
            base = facts.base.get(family)
            percent = maximum.get(family + "Rate")
            if base and percent and maximum.get(stat):
                relative = maximum[stat] / (base * percent)
                score = min(score, relative) if stat in explicit else score * min(1, relative)
        if stat == "CriticalRate":
            maximum = self.rules.get("maxMain", {}).get(str(item.level), {}).get(stat)
            if maximum:
                score *= min(1, (1 - facts.base.get("CriticalRate", .15)) / maximum)
        return score

    def _score(self, item, role_id, build):
        facts = self.mechanics[role_id]
        accessory = item.slot in ACCESSORY_MAIN
        total = weight = 0.
        reasons, detail = [], []
        main_fit = None
        if accessory and item.main:
            main_fit = self._main_fit(item, build, facts)
            if main_fit <= 0:
                return None
            total += .35 * main_fit
            weight += .35
            code = "main_fit" if main_fit >= .8 else "main_alternative" if main_fit >= .5 else "main_low"
            reasons.append({"code": code, "stat": item.main})

        subscore = effective = rolls = invalid = 0.
        contributions = []
        if item.rolls:
            max_roll = self.reference_rolls(item.level, item.rarity)
            for stat, amount, roll in item.rolls:
                use = build.weights[stat]
                if stat in ("HPValue", "AttackValue", "DefenceValue"):
                    family = stat.removesuffix("Value")
                    base = facts.base.get(family)
                    if base:
                        rate = family + "Rate"
                        use = min(1, build.weights[rate] * max_roll[stat] / (base * max_roll[rate]))
                if stat == "CriticalRate":
                    use *= min(1, max(0, 1 - facts.base.get(stat, .15)) / amount)
                rolls += roll
                effective += roll * use
                if stat in facts.unused:
                    invalid += roll
                contributions.append({"stat": stat, "value": amount, "rolls": round(roll, 4),
                                      "usage": round(use, 4), "effective": round(roll * use, 4),
                                      "wasted": round(roll * (1 - use), 4)})
            subscore = effective / rolls
            sub_weight = .40 if accessory else .70
            total += sub_weight * subscore
            weight += sub_weight
            for entry in sorted(contributions, key=lambda e: -e["effective"]):
                stat, use = entry["stat"], entry["usage"]
                if stat in facts.unused:
                    code = "invalid_stat"
                elif use >= .55:
                    code = "stat_helpful"
                elif use <= .35:
                    code = "low_use"
                else:
                    continue
                (reasons if use >= .55 else detail).append({"code": code, "stat": stat, "value": entry["value"]})

        set_points = None
        if item.set_id:
            value, code = self._set_fit(build, item.set_id, facts)
            set_points = _points(value)
            set_weight = .25 if accessory else .30
            total += set_weight * value
            weight += set_weight
            explanation = {"code": code, "setId": item.set_id, "pieces": self.set_counts[item.set_id]}
            (reasons if value >= .6 else detail).insert(0, explanation)
            if condition := SET_CONDITIONS.get(item.set_id):
                detail.append({"code": "set_condition", "condition": condition})

        if not weight or total <= 0:
            return None
        # A low-priority accessory main cannot be rescued by perfect subs or popularity.
        # Hard exclusions also discount the value of a matching main/set.
        # Merely low-priority stats only affect the weighted subscore.
        fit = total / weight
        if invalid:
            fit *= 1 - .60 * invalid / rolls
        limit = 1.
        if main_fit is not None:
            if main_fit < .5:
                limit = .40 + .30 * main_fit
                fit *= .72
            elif main_fit < .8:
                limit = .78
                fit *= .90
        if build.source_row:
            detail.append({"code": "community_build", "row": build.source_row,
                           "updatedOn": self.guide["updatedOn"]})
        if build.skill:
            detail.append({"code": "skill_evidence", "skillId": build.skill, "profileId": build.key,
                           "awakened": build.skill in facts.awakened})
        if facts.crit and (item.set_id in {"Critical", "Destruction"} or
                           any(stat in facts.unused for stat, _, _ in item.rolls)):
            detail.append({"code": "no_crit" if facts.crit == "never" else "guaranteed_crit",
                           "skillId": facts.crit_source})
        if facts.debuffs and (item.main == "EffectHitRate" or any(s == "EffectHitRate" for s, _, _ in item.rolls)):
            detail.append({"code": "debuff_evidence", "skillId": sorted(facts.debuffs)[-1]})
        return {"profileId": build.key, "profileLabel": build.label,
                "setPoints": set_points, "skillName": self.skill_names.get(build.skill),
                "evidenceLevel": "community" if build.source_row else "inferred",
                "fitPoints": _points(min(fit, limit)), "subPoints": _points(subscore),
                "mainPoints": None if main_fit is None else _points(main_fit),
                "rankLimit": _points(limit) if limit < 1 else None,
                "rolls": round(rolls, 4), "effectiveRolls": round(effective, 4),
                "invalidRolls": round(invalid, 4),
                "wastedRolls": round(rolls - effective, 4), "statUsage": contributions,
                "reasons": reasons + detail}

    @lru_cache(maxsize=64)
    def ranking(self, item, candidates):
        rows, evaluated = [], set()
        for role_id in candidates:
            profiles = self.profiles.get(role_id, ())
            if not profiles:
                continue
            evaluated.add(role_id)
            best = None
            for profile in profiles:
                result = self._score(item, role_id, profile)
                if result and (best is None or (result["fitPoints"], result["subPoints"]) >
                               (best["fitPoints"], best["subPoints"])):
                    best = result
            if best:
                rating = self.community.get("roles", {}).get(role_id, {})
                tier = rating.get("tier")
                configured = self.community.get("bonusBps", {}).get(tier, 0)
                bonus = max(0, min(500, configured)) if type(configured) is int else 0
                points = best["fitPoints"]
                adjusted = points + (points * bonus + 5000) // 10000
                if best["rankLimit"] is not None:
                    adjusted = min(best["rankLimit"], adjusted)
                row = {"roleId": role_id, **best, "rankPoints": adjusted}
                if adjusted > points:
                    row["reasons"] = [*row["reasons"], {"code": "community_tier", "tier": tier,
                                                         "updatedOn": self.community.get("updatedOn")}]
                rows.append(row)
        rows.sort(key=lambda row: (-row["rankPoints"], -row["fitPoints"], -row["subPoints"], row["roleId"]))
        return rows, frozenset(evaluated)


def ordered_rows(rows, sort):
    """Keep the winning build fixed. Never change cached scores or explanations."""
    if sort == "combined":
        return rows
    def key(row):
        fit, usage = row["fitPoints"], row["subPoints"]
        return (-usage, -fit, row["roleId"]) if sort == "usage" else (-fit, -usage, row["roleId"])

    return [{**row, "rankPoints": row["subPoints"] if sort == "usage" else row["fitPoints"],
             "reasons": [r for r in row["reasons"] if r["code"] != "community_tier"]}
            for row in sorted(rows, key=key)]


@resources.cached
def engine():
    return FitEngine(resources.snapshot())
