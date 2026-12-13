"""Account-bound, read-only QQ queries. Only draw history survives a worker exit."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time

import httpx

from . import appcore, game_clock, summon_history
from .game_client import DuplicateLoginError, GameError, MaintenanceError, TaskDeferred, _instance_id
from .tasks import CLASSLV_TIER, SET_CN, SLOT_CN, item_name, parse_equipment

TASKS = {"draw_history", "gear_list", "gear_fit"}
CATEGORIES = {"常规": "normal", "UP": "up", "神秘": "mystic", "银河": "galaxy"}
SORT = {"综合": "combined", "利用率": "usage", "适配": "fit", "换装": "upgrade"}
FILTERS = {label: (key, value) for key, options in
           (("set_id", SET_CN), ("rarity", CLASSLV_TIER), ("slot", SLOT_CN))
           for value, label in options.items()}
SIZE = 5


def parse(task, code):
    if task == "draw_history":
        if code in ("", "同步", "榜单"):
            return {"refresh": bool(code), "board": code == "榜单"}
        match = re.fullmatch(r"(常规|UP|神秘|银河)(?: (角色|羁绊|明细))?(?: ([1-9][0-9]{0,4}))?", code)
        if match:
            return {"category": CATEGORIES[match[1]], "kind": match[2] or "角色", "page": int(match[3] or 1)}
    elif task == "gear_fit":
        match = re.fullmatch(r"([0-9a-f]{10})(?: (综合|适配|利用率|换装))?(?: (全部|持有))?", code)
        if match and not (match[2] == "换装" and match[3] == "全部"):
            return {"token": match[1], "sort": SORT[match[2] or "综合"],
                    "scope": "all" if match[3] == "全部" else "owned"}
    elif task == "gear_list":
        options = {}
        for word in code.split():
            if match := re.fullmatch(r"第([1-9][0-9]{0,3})页", word):
                key, value = "page", int(match[1])
            elif re.fullmatch(r"[1-9][0-9]?", word):
                key, value = "level", int(word)
            elif word in FILTERS:
                key, value = FILTERS[word]
            else:
                return None
            if key in options:
                return None
            options[key] = value
        return options
    return None


def _date(stamp):
    return datetime.fromtimestamp(stamp / 1000, timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")


def _luck(account, pools, draws, hits):
    now = game_clock.now_ms(account.client)
    rating = summon_history.recent_rating(pools, draws, hits, now, account.client.account_state,
                                          include_zero=True)
    percentile = rating["percentile"]
    # The model can include pre-window pity. Only actual recent pulls qualify for entry.
    samples = sum(rating["start"] <= row["time_ms"] <= now for row in draws)
    return {"version": 1, "window": rating["start"], "asOf": now, "samples": samples,
            "score": round(100 * percentile) if percentile is not None else None}


def _history(account, args, cancel, extra):
    directory = os.environ.get("ARK_BOT_HISTORY_DIR", "")
    if not Path(directory).is_absolute() or not account.client.aid:
        return "not_started", ["未配置抽卡归档目录或账号信息不完整。"]
    store = summon_history.HistoryStore(directory)
    service = summon_history.HistoryService(store)
    key = summon_history.account_key(account)
    pools, draws, last = store.read(key)
    details = []
    status = "ok"
    syncing = args.get("refresh") or not last
    if syncing:
        added = done = 0
        deadline = time.monotonic() + 65
        queue = service._queue(account)
        if not queue:
            return "not_started", ["当前没有可同步的卡池资料。"]
        for pool in queue:
            if cancel is not None and cancel.is_set():
                return "cancelled", ["已停止同步，之前保存的记录仍然保留。"]
            if time.monotonic() >= deadline:
                break
            try:
                added += service.sync_pool(account, pool)
            except (DuplicateLoginError, MaintenanceError, TaskDeferred):
                raise
            except (GameError, httpx.HTTPError):
                break
            done += 1
        if done == len(queue):
            store.complete(key)
        else:
            status = "partial"
        details.append(f"已同步 {done}/{len(queue)} 池，新增 {added} 抽" +
                       ("。未完成，请重试同步抽卡。" if status != "ok" else "。"))
        pools, draws, last = store.read(key)
    summary, hits = summon_history.analyze(pools, draws)
    if syncing and status == "ok" and extra is not None:
        extra["luck"] = _luck(account, pools, draws, hits)
    if args.get("board"):
        # A leaderboard refresh must never post the user's draw history in chat.
        return status, (["抽卡记录已同步。"] if status == "ok" else ["未完整同步，榜单暂不更新。"])
    stamp = _date(last) if last else "暂无"
    if not args.get("category"):
        details.append(f"已保存 {len(draws)} 抽 · 上次完整同步 {stamp}")
        details.extend(f"{s['name']} {s['total']} 抽 · 五星角色 {s['roles']} · 五星羁绊 {s['artifacts']}" for s in summary)
        details.append("/璐茜玛 抽卡记录 UP 角色 1 · 可换羁绊或明细")
        details.append("/璐茜玛 同步抽卡 更新当前开放池及常驻池")
    else:
        category, kind = args["category"], args["kind"]
        if kind == "明细":
            names = {p["id"]: p["name"] for p in pools if p["category"] == category}
            rows = [r for r in reversed(draws) if r["pool_id"] in names]
        else:
            target = "role" if kind == "角色" else "artifact"
            rows = [r for r in hits if r["category"] == category and r["kind"] == target]
        pages = max(1, (len(rows) + SIZE - 1) // SIZE)
        page = min(args["page"], pages)
        details.append(f"{summon_history.CATEGORIES[category]} · {kind} · 第 {page}/{pages} 页 · 完整同步 {stamp}")
        for row in rows[(page - 1) * SIZE:page * SIZE]:
            if kind == "明细":
                details.append(f"{_date(row['time_ms'])} {item_name(row['sid'])} · {names[row['pool_id']]}")
            else:
                mark = " · 歪" if row.get("offBanner") else ""
                details.append(f"{_date(row['time'])} {row['name']} · {row['count']} 抽{mark} · {row['poolName']}")
        if not rows:
            details.append("暂无已保存记录，可用 /璐茜玛 同步抽卡 更新。")
    return status, details


def _token(key, oid, card):
    # Include the rolls so an enhanced item cannot silently reuse an earlier code.
    content = [key, oid, card["staticID"], card["classLV"], card["enhance"], card["set"],
               card["mainProp"], card["subProps"]]
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()[:10]


def _list(account, args):
    result = appcore.equipment_fit_items(account.email, **args, sort="score-desc", page_size=SIZE)
    pages = max(1, (result["total"] + SIZE - 1) // SIZE)
    lines = [f"匹配 {result['total']} 件 · 第 {result['page']}/{pages} 页 · 附属分降序"]
    key = summon_history.account_key(account)
    for item in result["items"]:
        card = item["card"]
        token = _token(key, item["instanceId"], card)
        main = card["mainProp"] or {}
        score = card["auxScore"] if card["auxScore"] is not None else "?"
        lines.append(f"{token} · {card['level']}级{card['tierName']}{card['setCN']}{card['slotCN']} +{card['enhance']} "
                     f"{main.get('label', '')}{main.get('text', '')} · {score}分")
    if result["items"]:
        lines.append("/璐茜玛 装备推荐 短码 [综合|利用率|适配|换装] [持有|全部]")
    return "ok", lines


def _rank(account, args):
    key = summon_history.account_key(account)
    inventory = appcore._fit_account_equipment(account.client.account_state)
    ids = [oid for raw in inventory if (oid := _instance_id(raw))
           and _token(key, oid, parse_equipment(raw)) == args["token"]]
    if len(ids) != 1:
        return "not_started", ["短码已失效或不唯一，请重新查询 /璐茜玛 推荐装备。"]
    sort = args["sort"]
    result = appcore.equipment_fit_rank({
        "account": account.email, "candidateScope": args["scope"], "sort": sort,
        "mode": "upgrade" if sort == "upgrade" else "fit",
        "equipment": {"source": "inventory", "instanceId": ids[0]},
    })
    card = result["equipmentCard"]
    order = next(name for name, value in SORT.items() if value == result["sort"])
    scope = "持有" if args["scope"] == "owned" else "全部"
    main = card["mainProp"] or {}
    lines = [f"{card['name']} +{card['enhance']} · {card['setCN']}套 · "
             f"{main.get('label', '')}{main.get('text', '')} · {order} · {scope} {len(result['rows'])} 位"]
    if result["sort"] != sort:
        lines.append("资料不足，已改按纯适配度展示。")
    elif sort == "upgrade":
        lines.append((f"当前穿戴 {result['wearer']}。" if result.get("wearer") else "") +
                     ("已评估角色暂无净提升。" if result["noImprovement"] else "") +
                     "仅估算接收方单人面板目标进度，未计战斗触发。")
    elif sort == "combined":
        lines.append("综合排序考虑社区强度，适配分为加权前分数。")
    for row in result["rows"][:SIZE]:
        if result["resolvedMode"] == "upgrade":
            points = row["upgradePoints"]
            text = ("当前穿戴" if row["upgradeStatus"] == "equipped" else
                    "收益待估" if points is None else f"进度 {points / 100:+.2f} 个百分点")
            for label, field in (("成", "setsActivated"), ("拆", "setsLost")):
                for change in row.get(field, []):
                    text += f" · {label}{change['name']}套"
            if overflow := row.get("critOverflow", {}).get("after"):
                text += f" · 暴击溢出 {overflow:g}%"
        else:
            text = f"适配 {row['fitPoints'] / 100:.1f}"
            if row["rolls"]:
                text += f" · 利用 {row['subPoints'] / 100:.1f}%"
            if row["invalidRolls"]:
                text += f" · 无效 {row['invalidRolls']:.1f} 次"
            if row.get("skillName"):
                text += f" · {row['skillName']}"
        copy = f" #{row['copy']}" if row.get("copy") else ""
        lines.append(f"{row['rank']}. {row['name']}{copy} · {row['profileLabel']} · {text}")
    if not result["rows"]:
        lines.append("暂无适配角色，可尝试综合 全部。")
    return "ok", lines


def run(account, task, args, cancel=None, *, extra=None):
    try:
        if task == "draw_history":
            return _history(account, args, cancel, extra)
        if task == "gear_list":
            return _list(account, args)
        return _rank(account, args)
    except (sqlite3.Error, OSError):
        return "not_started", ["无法完成查询，请检查归档目录及服务状态。"]
    except appcore.ApiError:
        return "not_started", ["装备条件无效或账号资料不完整，请重新查询。"]
