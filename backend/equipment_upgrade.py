"""Read-only single-slot swaps against a detached account projection."""
from collections import Counter, defaultdict
from copy import deepcopy
import hashlib
import json
import time

from . import abyss_properties as props
from .equipment_fit import ACCESSORY_MAIN, BASE_MAIN, FIXED_MAIN, SET_ALIASES, SET_CONDITIONS, _points, _prop
from .game_client import GameError, _instance_id, _object_id
from .inventory_sale import MAX_IMPRINT
from .tasks import PROP_CN, SET_CN, item_name


# Goals are expressed in panel units (percentage points for rates). They are
# benchmarks for comparing progress, not battle caps or a damage simulation.
GOALS = {
    "Attack": ("AttackRate", 3300), "HP": ("HPRate", 20000),
    "Defence": ("DefenceRate", 1700), "Speed": ("SpeedValue", 260),
    "CriticalRate": ("CriticalRate", 100), "CriticalDamageRate": ("CriticalDamageRate", 330),
    "EffectHitRate": ("EffectHitRate", 150), "ResistanceRate": ("ResistanceRate", 200),
}


def snapshot(client):
    # Called under the same serialization boundary as login and game settlements.
    state = client.account_state or {}
    fields = {
        "RoleDataContainer": ("Roles", ("_id", "StaticID", "LV", "Star", "AwakenLV",
                                        "ImprintLV", "IsSelfImprint", "Skills")),
        "EquipmentContainer": ("Datas", ("_id", "StaticID", "LV", "ClassLV", "Enhance", "EnhanceLevel",
                                         "Set", "EquipRole", "MainProp", "SubProps")),
        "Artifacts": ("Datas", ("_id", "StaticID", "EquipRole", "LV")),
    }
    result = {"snapshotAsOf": int(time.time() * 1000)}
    for container, (key, keys) in fields.items():
        section = state.get(container)
        rows = section.get(key) if isinstance(section, dict) else None
        if isinstance(rows, list):
            if any(not isinstance(row, dict) or not isinstance(row.get("StaticID"), str)
                   or (row.get("EquipRole") and not _object_id(row.get("EquipRole"))) for row in rows):
                result["incomplete"] = True
            result[container] = {key: [{k: deepcopy(row[k]) for k in keys if k in row}
                                       for row in rows if isinstance(row, dict)]}
    if getattr(client, "_equipment_sale_pending", None) or getattr(client, "_inventory_sale_pending", None):
        result["incomplete"] = True
    return result


def candidate(item, data):
    """Use only normalized fields (inventory input has already been re-read by ID)."""
    if set(item.issues) - {"display_precision"} or not item.slot:
        return None
    stat, amount, _ = _prop(data.get("main"))
    if not amount or not stat or stat != FIXED_MAIN.get(item.slot, item.main):
        return None
    return {"StaticID": data["staticId"], "Set": item.set_id,
            "MainProp": {"PropertyType": stat, "Value": amount},
            "SubProps": {"SourceValues": [{"PropertyType": k, "Value": v} for k, v, _ in item.rolls]}}


def _validate_piece(piece, fit):
    slot = fit.references.get(piece.get("StaticID"), {}).get("slot")
    subs = (piece.get("SubProps") or {}).get("SourceValues")
    if not slot or not isinstance(subs, list) or len(subs) > 4 or "Set" not in piece:
        raise ValueError
    kind = SET_ALIASES.get(piece["Set"], piece["Set"])
    if kind != "" and kind not in fit.set_counts:
        raise ValueError
    seen = set()
    for prop in [piece["MainProp"], *subs]:
        stat, val = prop["PropertyType"], prop["Value"]
        if stat not in PROP_CN or stat in seen or type(val) not in (int, float) or not 0 <= val <= 1_000_000:
            raise ValueError
        seen.add(stat)
    allowed = {FIXED_MAIN[slot]} if slot in FIXED_MAIN else BASE_MAIN | ACCESSORY_MAIN[slot]
    if not piece["MainProp"]["Value"] or piece["MainProp"]["PropertyType"] not in allowed:
        raise ValueError
    return slot, {**piece, "Set": kind}


def _loadout(pieces, fit):
    result = {}
    for piece in pieces:
        slot, normalized = _validate_piece(piece, fit)
        if slot in result:
            raise ValueError
        result[slot] = normalized
    return result


def _sets(gear, fit):
    counts = Counter(p["Set"] for p in gear.values() if p["Set"])
    active = Counter({s: n // fit.set_counts[s] for s, n in counts.items()})
    for name in ("Immunity", "Penetration"):
        active[name] = min(1, active[name])
    return active


def _changes(changes, fit):
    return [{"setId": s, "name": SET_CN.get(s, s), "count": changes[s], "pieces": fit.set_counts[s],
             "condition": SET_CONDITIONS.get(s)} for s in sorted(changes)]


def _panel(unit, gear, skills, tables):
    values = props.role_properties({**unit, "EquipmentMap": gear}, tables)
    values.merge(skills)
    final = props.final_literal_values(values.values)
    return {k: round(final.get(k, 0) * (100 if k.endswith("Rate") else 1), 4) for k in GOALS}


def _progress(key, value, goal, upper):
    if key == "CriticalRate":
        value = min(100, value)
        if goal >= 100:
            return value / 100
    ratio = max(0, value / goal)
    if upper:
        return 1 / max(1, ratio)
    # Beyond the community goal, further investment has diminishing value.
    return .9 * ratio if ratio <= 1 else 1 - .1 / ratio


def _evaluate(before, after, build, guide):
    targets = guide.get("targets", {}) if build.source_row else {}
    details, delta = [], 0.
    total = sum(build.weights[stat] for stat, _ in GOALS.values())
    if total <= 0:
        raise ValueError
    for key, (stat, default) in GOALS.items():
        weight = build.weights[stat]
        raw = targets.get(key, "")
        upper = raw.endswith("-")
        goal = int(raw.rstrip("+-~")) if raw else default
        old, new = before[key], after[key]
        if old == new:
            continue
        gain = _progress(key, new, goal, upper) - _progress(key, old, goal, upper)
        contribution = weight * gain / total
        delta += contribution
        details.append({"stat": key, "before": old, "after": new, "delta": round(new - old, 4),
                        "progressDelta": round(100 * contribution, 3),
                        "target": raw or str(goal), "guide": bool(raw), "weighted": weight > 0})
    points = _points(abs(delta)) * (-1 if delta < 0 else 1)
    return points, details


def _compare(fit, role, build, pieces, artifacts, slot, new, current):
    if (type(role.get("LV")) is not int or not 1 <= role["LV"] <= 60
            or type(role.get("Star")) is not int or not 1 <= role["Star"] <= 6
            or not 0 <= role.get("AwakenLV", 0) <= 6 or not 0 <= role.get("ImprintLV", 0) <= MAX_IMPRINT
            or len(artifacts) > 1 or artifacts and not 1 <= artifacts[0]["LV"] <= 30):
        raise ValueError
    old = _loadout(pieces, fit)
    updated = {**old, slot: new}
    old_sets, new_sets = _sets(old, fit), _sets(updated, fit)
    gained, lost = _changes(new_sets - old_sets, fit), _changes(old_sets - new_sets, fit)
    sid = role["StaticID"]
    skills = (role.get("Skills") or {}).get("Skills") or []
    if not all(1 <= s.get("Level", 1) <= 100 for s in skills):
        raise ValueError
    levels = {s["StaticID"]: s.get("Level", 1) for s in skills}
    ids = [s.split(":")[0] for s in fit.tables["Role"][sid].get("SkillIDs", "").split("~") if s]
    unit = {**role, "ArtifactData": artifacts[0] if artifacts else None,
            "Skills": {"Skills": [{"StaticID": s, "Level": levels.get(s, 1)} for s in ids]}}
    passive = props.permanent_skill_properties(unit, fit.tables)
    before = _panel(unit, old, passive, fit.tables)
    after = _panel(unit, updated, passive, fit.tables)
    points, details = _evaluate(before, after, build, fit.guide["roles"].get(sid, {}))
    pending = any(s["condition"] or s["setId"] == "Torrent" for s in gained + lost)
    previous = old.get(slot)
    result = {"statDeltas": details, "setsActivated": gained, "setsLost": lost,
              "previous": item_name(previous["StaticID"]) if previous else None,
              "upgradePoints": None if pending else points, "skillLevelsAssumed": not set(ids) <= levels.keys(),
              "upgradeStatus": "equipped" if current else "conditional_set" if pending else "ready"}
    if "CriticalRate" not in fit.mechanics[sid].unused:
        result["critOverflow"] = {k: round(max(0, panel["CriticalRate"] - 100), 4)
                                  for k, panel in (("before", before), ("after", after))}
    return result


def compare(fit, rows, state, slot, new, instance):
    roles = state["RoleDataContainer"]["Roles"]
    owners = {_instance_id(r): r.get("StaticID") for r in roles if _instance_id(r)}
    by_role, artifacts = defaultdict(list), defaultdict(list)
    wearer = None
    for container, index in (("EquipmentContainer", by_role), ("Artifacts", artifacts)):
        for record in state[container]["Datas"]:
            owner = _object_id(record.get("EquipRole"))
            if owner:
                index[owner].append(record)
            if instance and container == "EquipmentContainer" and _instance_id(record) == instance:
                wearer = owner

    ranked = {r["roleId"]: r for r in rows}
    counts = Counter(r.get("StaticID") for r in roles)
    duplicates = Counter(_instance_id(r) for r in roles)
    copies = Counter()
    output = []
    for role in sorted(roles, key=lambda r: _instance_id(r) or ""):
        sid, oid = role.get("StaticID"), _instance_id(role)
        row = ranked.get(sid)
        if not row:
            continue
        copies[sid] += 1
        build = next(b for b in fit.profiles[sid] if b.key == row["profileId"])
        try:
            if not oid or duplicates[oid] > 1:
                raise ValueError
            change = _compare(fit, role, build, by_role[oid], artifacts[oid], slot, new, oid == wearer)
        except (GameError, KeyError, TypeError, ValueError, AttributeError, OverflowError):
            change = {"upgradePoints": None, "upgradeStatus": "incomplete"}
        output.append({**row, **change, "level": role.get("LV"), "stars": role.get("Star"),
                       "copy": copies[sid] if counts[sid] > 1 else None})
    output.sort(key=lambda r: (r["upgradePoints"] is None, -(r["upgradePoints"] or 0),
                               -r["fitPoints"], r["roleId"], r["copy"] or 0))
    scores = [r["upgradePoints"] for r in output if r["upgradePoints"] is not None]
    projection = {k: state[k] for k in ("RoleDataContainer", "EquipmentContainer", "Artifacts")}
    digest = hashlib.sha256(json.dumps(projection, sort_keys=True, default=str).encode()).hexdigest()
    return output, {"snapshotAsOf": state["snapshotAsOf"], "snapshotFingerprint": digest,
                    "wearer": item_name(owners[wearer]) if owners.get(wearer) else ("已穿戴" if wearer else None),
                    "noImprovement": bool(scores) and max(scores) <= 0,
                    "pendingCount": len(output) - len(scores)}
