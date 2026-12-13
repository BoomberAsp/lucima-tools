"""Compile equipment preferences from a pinned, fully awakened hero snapshot.

Only permanent mechanics restrict every build. A conditional follow-up can add
evidence, but cannot make a hero a healer or disable crit on unrelated attacks.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import re


CONTROL = {"Silence", "Taunt", "Sleep", "Stun", "ReduceDef", "ReduceSpeed", "SealPassive",
           "CannotBuff", "Restrict", "Seal", "Suppress", "Freeze", "Provoke"}
OFFENSIVE = {"critical", "fastCrit", "burst", "bruiser", "counter", "guaranteed"}
STAT_FAMILY = {"AttackRate": "Attack", "DefenceRate": "Defence", "HPRate": "HP", "SpeedValue": "Speed"}
REFERENCE = {"Attack": 1100, "Defence": 600, "HP": 5200, "Speed": 115}


@dataclass
class Mechanics:
    base: dict
    evidence: dict = field(default_factory=dict)
    attacks: dict = field(default_factory=dict)
    debuffs: set = field(default_factory=set)
    awakened: set = field(default_factory=set)
    crit: str = ""
    crit_source: str = ""

    @property
    def unused(self):
        if self.crit == "never":
            return {"CriticalRate", "CriticalDamageRate"}
        if self.crit == "guaranteed" or self.base.get("CriticalRate", 0) >= 1:
            return {"CriticalRate"}
        return set()


@dataclass
class Build:
    key: str
    label: str
    weights: dict
    skill: str
    guide: dict
    source_row: int | None
    sets: list


def _effects(node, camp, target, conditional=False):
    """Pass target scope down effect chains. Never interpret conditions as actions."""
    if not isinstance(node, dict):
        return
    camp = node.get("TargetCamp", camp)
    target = node.get("Target", target)
    conditional = conditional or bool(node.get("Condition") or node.get("Conditions") or node.get("Trigger"))
    yield node, camp, target, conditional
    for key, values in node.items():
        if key.endswith("Funs") and isinstance(values, list):
            for child in values:
                yield from _effects(child, camp, target, conditional)
        elif key in ("ContinueFun", "SubFun") and isinstance(values, dict):
            yield from _effects(values, camp, target, conditional)


def _effect(facts, sid, node, camp, target, conditional, active):
    ev = facts.evidence
    fun = node.get("Fun")
    scale = node.get("ConstAttack") or {}
    if isinstance(scale, dict) and scale.get("Who", "Source") in ("Source", "Self"):
        kind = {"Defence": "defence", "MaxHP": "health", "HP": "health", "Speed": "speedDamage"}.get(scale.get("Property"))
        if kind:
            ev.setdefault(kind, sid)
    if fun == "DirectHPValueHit" and "FixedDamage" in str(node.get("Tags", "")):
        ev.setdefault("fixed", sid)
    if fun == "DirectHit" and isinstance(node.get("ValueConvert"), dict) and node["ValueConvert"].get("Property") == "Attack":
        ev.setdefault("additional", sid)
    if camp == "My" or target == "Self":
        if target == "Self":
            if fun == "AddHP":
                ev.setdefault("selfHeal", sid)
            return
        if fun == "Revive" and (conditional or sid in facts.attacks):
            ev.setdefault("conditionalRevive", sid)
        elif fun in ("AddHP", "Revive"):
            ev.setdefault("support", sid)
        elif fun == "RemoveDeBuf":
            ev.setdefault("cleanse", sid)
        elif (fun == "AddTime" and active and not conditional and
              isinstance(node.get("Value"), (float, int)) and node["Value"] > 0):
            ev.setdefault("push", sid)
        return
    if fun in ("RemoveBuf", "TransferBuff") and target == "All":
        ev.setdefault("strip", sid)
    if fun == "AddStatus":
        status = node.get("FID")
    elif fun == "AddAllSkillCoolDown" or (fun == "AddTime" and
            isinstance(node.get("Value"), (float, int)) and node["Value"] < 0):
        status = "delay"
    elif fun in ("RemoveBuf", "TransferBuff"):
        status = "strip"
    else:
        return
    if status in ("Burn", "Bomb", "Bleed"):
        ev.setdefault("dot", sid)
    if float(node.get("IgnoreResist", 0) or 0) >= 1:
        return
    facts.debuffs.add(sid)
    if active and not conditional and target == "All" and (status in CONTROL or status == "delay"):
        ev.setdefault("opener", sid)


def analyze(role_id, role, tables, baseline, texts):
    level = tables["RoleProperty"].get(role.get("RolePropertyID"), {}).get("60", {})
    facts = Mechanics({k: float(level[k]) * float(role.get(k, 1))
                       for k in (*REFERENCE, "CriticalRate", "CriticalDamageRate", "EffectHitRate", "ResistanceRate")
                       if k in level})
    ev = facts.evidence
    upgrades = {}
    for row in tables.get("RoleAwaken", {}).get(role_id, {}).values():
        if sid := row.get("EnhanceSkill"):
            upgrades.setdefault(sid, {}).update(row.get("Dynamic", {}))
        for key in ("CriticalRate", "CriticalDamageRate", "EffectHitRate", "ResistanceRate", "SpeedValue"):
            stat = STAT_FAMILY.get(key, key)
            facts.base[stat] = facts.base.get(stat, 0) + float(row.get(key, 0) or 0)

    for raw in role.get("SkillIDs", "").split("~"):
        sid, _, suffix = raw.partition(":")
        skill = tables["Skill"].get(sid)
        if not skill:
            continue
        passive = skill.get("SkillType") == "Passive"
        active = not passive and suffix != "Hide"
        camp = skill.get("TargetCamp", "")
        target = skill.get("TargetType", "")
        text = texts.get("T_Skill_Description_" + sid, "")
        fields = {**skill.get("Dynamic", {}), **upgrades.get(sid, {})}
        if sid in upgrades:
            facts.awakened.add(sid)

        # Only direct, unconditional flags have skill-wide or hero-wide scope.
        mode = ""
        for key, entry in fields.items():
            if not isinstance(entry, dict) or entry.get("Condition") or entry.get("Conditions"):
                continue
            name, value = entry.get("name"), entry.get("value")
            permanent = passive or key.startswith("PassiveProp.")
            if permanent and name in ("CriticalRate", "EffectHitRate", "ResistanceRate") and isinstance(value, (int, float)):
                facts.base[name] = facts.base.get(name, 0) + value
                ev.setdefault(name, sid)
            if name in ("NoCritical", "MustCritical") and value == 1:
                mode_value = "never" if name == "NoCritical" else "guaranteed"
                if permanent:
                    facts.crit, facts.crit_source = mode_value, sid
                else:
                    mode = mode_value
        if passive and not facts.crit and re.search(r"(?:^|<br>|。)攻击时不会发生暴击", text):
            facts.crit, facts.crit_source = "never", sid
        attack = (float(skill["AttRate"] or 0) > 0 if "AttRate" in skill else
                  sid in baseline or bool(re.search(r"攻击(?:全体)?敌人|进行攻击|打击敌人", text)))
        if not passive and camp != "My" and (attack or mode):
            facts.attacks[sid] = mode
            ev.setdefault("attack", sid)
        if "伤害量根据速度" in text or "伤害量根据自身速度" in text:
            ev.setdefault("speedDamage", sid)
        if "伤害量根据自身最大生命力" in text:
            ev.setdefault("health", sid)
        if "伤害量根据自身防" in text:
            ev.setdefault("defence", sid)
        if "反击时" in text or "[反击:Counterattack:" in text:
            ev.setdefault("counter", sid)
        for key, entry in fields.items():
            if not isinstance(entry, dict) or entry.get("name") != "Fun":
                continue
            direct = active and not key.startswith("PassiveProp.")
            for node, owner, to, condition in _effects(entry.get("value"), camp, target, not direct):
                if node.get("Fun") == "AddStatus":
                    status = tables["Status"].get(str(node.get("FID")))
                    if not status or status.get("IsBuffType") in ("Buff", "None"):
                        continue
                    node = {**node, "FID": status.get("Group") or node.get("FID")}
                _effect(facts, sid, node, owner, to, condition, direct)

    if not facts.crit and facts.attacks and len(set(facts.attacks.values())) == 1:
        facts.crit = next(iter(facts.attacks.values()))
        if facts.crit:
            facts.crit_source = next(iter(facts.attacks))
    return facts


def templates(config):
    result = dict(config["templates"])
    for key, variant in config["variants"].items():
        parent = result[variant["base"]]
        result[key] = {**parent, **variant, "weights": {**parent["weights"], **variant["weights"]},
                       "main": {**parent["main"], **variant.get("main", {})}}
    return result


def _inferred(facts, job):
    ev = facts.evidence
    if "opener" in ev:
        yield "opener"
    if "dot" in ev:
        yield "dot"
    for key in ("defence", "health", "fixed"):
        if key in ev:
            yield key
    if "support" in ev:
        yield "support"
    if "cleanse" in ev and ("support" in ev or job == "Medic"):
        yield "cleanse"
    if "push" in ev:
        yield "push"
    if "additional" in ev:
        yield "additional"
    if job == "Defender":
        yield "tank"
    if not facts.attacks or any(k in ev for k in ("health", "defence", "fixed", "support")):
        return
    if facts.crit == "never":
        yield "noncritical"
    elif facts.crit == "guaranteed":
        yield "guaranteed"
    elif "counter" in ev:
        yield "counter"
    elif "speedDamage" in ev:
        yield "fastCrit"
    elif job not in ("Medic", "Defender") or not ev.keys() & {"cleanse", "push", "opener"}:
        yield "critical"


def _weights(template, facts, guide, targets):
    """Estimate demand at level 60, without assuming anything about the other five pieces."""
    base = facts.base
    useful = guide.get("useful", [])
    weights = template["weights"].copy()
    if "speedDamage" in facts.evidence:
        weights["SpeedValue"] = 1
    if facts.debuffs:
        weights["EffectHitRate"] = max(weights["EffectHitRate"], min(.65, .28 + .14 * len(facts.debuffs)))
    elif "EffectHitRate" not in useful:
        weights["EffectHitRate"] = min(weights["EffectHitRate"], .12)
    if "additional" in facts.evidence:
        weights["AttackRate"] = max(weights["AttackRate"], .65)
    if "selfHeal" in facts.evidence:
        weights["HPRate"] = max(weights["HPRate"], .35)
    for stat, weight in weights.items():
        if stat in facts.unused:
            weights[stat] = 0
            continue
        # Flat values are compared to percent rolls on the hero's base in the scorer.
        if stat.endswith("Value") and stat != "SpeedValue":
            continue
        attr = STAT_FAMILY.get(stat, stat)
        if useful:
            weight = .55 * weight + .45 if stat in useful else .55 * weight
        if attr in targets:
            raw = targets[attr]
            target = int(raw.rstrip("+-~"))
            if raw.endswith("-"):
                weight *= .1
            else:
                # How large is the remaining gap relative to a typical endgame build?
                scale = 1 if attr in REFERENCE else 100
                need = max(0, target - base.get(attr, 0) * scale)
                reference = {"HP": 15000, "Attack": 2200, "Defence": 1100, "Speed": 145,
                             "CriticalRate": 85, "CriticalDamageRate": 180,
                             "ResistanceRate": 200, "EffectHitRate": 150}[attr]
                weight = .8 * weight + .2 * min(1, need / reference)
        elif attr in REFERENCE:
            # Percentage rolls gain more stats on high bases. Faster units need
            # slightly less flat speed to reach the same turn order.
            ratio = base.get(attr, REFERENCE[attr]) / REFERENCE[attr]
            weight *= max(.88, min(1.10, 1 + (.35 if attr != "Speed" else -.35) * (ratio - 1)))
        if stat == "CriticalRate":
            weight *= min(1, max(0, (1 - base.get("CriticalRate", .15)) / .45))
        if stat in ("CriticalRate", "CriticalDamageRate") and facts.attacks:
            # A guaranteed hit still benefits from crit damage. Keep partial
            # coverage soft because the actual skill rotation is unknown.
            excluded = {"never", "guaranteed"} if stat == "CriticalRate" else {"never"}
            count = sum(mode in excluded for mode in facts.attacks.values())
            weight *= 1 - .6 * count / len(facts.attacks)
        weights[stat] = min(1, weight)
    return weights


def builds(role, facts, templates_by_id, community):
    ev = facts.evidence
    options = list(community.get("builds", []))
    if not options:
        options = [{"profile": key} for key in _inferred(facts, role.get("Job"))]
    elif ("opener" in ev and ev["opener"] == ev.get("strip") and facts.debuffs and
          not any(b["profile"] in {"opener", "control", "hybrid", "dot"} for b in options)):
        # A damage-oriented community example need not rule out strip + control.
        options.append({"profile": "opener"})
    result = []
    for guide in options:
        key = guide["profile"]
        row = community.get("sourceRow") if "main" in guide else None
        sets = community["sets"] if row else []
        if key == "health" and any("Counter" in plan for plan in sets) and not facts.crit:
            key = "counterHP"
        if key in OFFENSIVE and facts.crit:
            key = "noncritical" if facts.crit == "never" else "guaranteed"
        if key == "guaranteed" and facts.crit != "guaranteed":
            key = "critical"
        template = templates_by_id[key]
        label = template["label"]
        if facts.crit == "never" and key in ("health", "defence"):
            label = "非暴击" + label
        weights = _weights(template, facts, guide, community.get("targets", {}) if row else {})
        if row:
            for stat in community.get("avoid", ()):
                weights[stat] = 0.
        sid = ev.get(key) or (ev.get("health") if key == "counterHP" else None)
        if not sid:
            sid = facts.crit_source or ev.get("attack") or next(iter(ev.values()), "")
        result.append(Build(key, label, weights, sid, guide, row, sets))
    return tuple(result)
