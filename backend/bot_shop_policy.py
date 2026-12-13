"""Verify shop economics independently of unrelated asset releases."""
from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import urljoin

from .unity_text import text_assets

BASELINE = Path(__file__).resolve().parents[1] / "assets" / "shop_rules.json"


def extract(bundle):
    tables = text_assets(bundle, names={"Store", "VIP", "Commodity", "PublicVariable"})

    def rows(name):
        return csv.DictReader(tables[name].decode("utf-8-sig").splitlines(), delimiter="@")

    vip = sorted(rows("VIP"), key=lambda r: int(r["LV"]))
    if not vip or [int(r["LV"]) for r in vip] != list(range(len(vip))):
        raise ValueError("VIP 等级不完整")
    limits = [[int(r[k]) for r in vip] for k in ("DayRefreshStoreByDiamondCount", "CustomEquipRefreshTimes")]
    if any(n < 0 for column in limits for n in column):
        raise ValueError("VIP 次数无效")
    stores = [r for r in rows("Store") if r["ID"] in {"SecretShop", "RainbowStarSource"}]
    goods = [r for r in rows("Commodity") if r["Store"] in {"SecretShop", "RainbowStarSource"}]
    variables = [r for r in rows("PublicVariable") if re.search("store|shop|refresh|customequip|rainbowstar", r["ID"], re.I)]
    star, = [r for r in goods if r["ID"] == "RainbowStarSourceBox10"]
    gold = {r["ID"]: int(r["Price"]) for r in goods if r["Store"] == "SecretShop"
            and r["PriceItemID"] == "1" and r["Price"].isdigit() and int(r["Price"]) > 0}
    if not gold or not stores:
        raise ValueError("缺少商店数据")
    # Neither refresh fee is a Commodity purchase. Keep the reviewed fees pinned
    # to the client version and fail closed on a change in shop configuration.
    relevant = json.dumps([stores, goods, variables], sort_keys=True, separators=(",", ":")).encode()
    return {"shopHash": hashlib.sha256(relevant).hexdigest(), "secret": limits[0], "star": limits[1],
            "equipment": {"currency": star["PriceItemID"], "amount": int(star["Price"])}, "gold": gold}


def fetch(catalog):
    from .resource_update import catalog_sources, service

    bulletin = service._bulletin()
    if bulletin["NewCatalogName"] != catalog:
        raise ValueError("公告与本次登录目录不一致")
    base = service._domain(bulletin)
    raw = service._http("GET", urljoin(base, "Android/" + catalog + ".json"), limit=40 * 1024 * 1024)
    return extract(service._bundle(base, catalog_sources(raw)["staticdata"]))


def rules(client, quote):
    if not isinstance(quote, dict) or client.login_version != quote.get("gameVersion"):
        return None
    catalog = client.login_catalog
    try:
        base = json.loads(BASELINE.read_bytes())
        if (base["gameVersion"], base["catalog"]) != (quote["gameVersion"], quote["catalog"]):
            return None
        if "refresh" in quote:
            if quote["refresh"] != {"currency": "", "amount": 0} or quote.get("equipment") != base["equipment"]:
                return None
        elif quote.get("currency") != "2" or quote.get("unitPrice") != 3:
            return None
        if catalog == quote["catalog"]:
            return base
        # Only the bridge supplies a private cache for online policy checks.
        cache = os.getenv("ARK_BOT_SHOP_DIR")
        if (not cache or not isinstance(catalog, str)
                or not re.fullmatch(r"catalog_[0-9]{1,12}", catalog)
                or int(catalog[8:]) <= int(base["catalog"][8:])):
            return None
        path = Path(cache) / "verified.json"
        if path.is_file():
            try:
                entry = json.loads(path.read_bytes())
                if (entry["catalog"] == catalog and entry["gameVersion"] == client.login_version
                        and entry["shopHash"] == base["shopHash"] and entry["gold"] == base["gold"]
                        and entry["equipment"] == base["equipment"]
                        and all(isinstance(entry[k], list) and entry[k] and
                                all(type(x) is int and x >= 0 for x in entry[k]) for k in ("secret", "star"))
                        and 0 <= time.time() - entry["checked"] < 86400):
                    return entry
            except (KeyError, TypeError, ValueError, OSError):
                pass
        data = fetch(catalog)
        if data["shopHash"] != base["shopHash"] or data["equipment"] != base["equipment"]:
            return None
        data.update(catalog=catalog, gameVersion=client.login_version, checked=int(time.time()))
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(path)
        return data
    except Exception:
        # Network, unsupported bundle layout, missing policy or malformed price.
        return None


def quota(state, limits, used):
    vip = state.get("VIPInfo") or {}
    level = vip.get("LV") if isinstance(vip, dict) else None
    if type(level) is int and 0 <= level < len(limits) and type(used) is int and used >= 0:
        return max(0, limits[level] - used), limits[level]
    return None


def describe(client):
    from .bot_long_tasks import SECRET_SHOP_QUOTE
    from .bot_shop_purchase import star_quote
    from .tasks import secret_shop_next_free, star_source_query
    from datetime import datetime, timedelta, timezone

    state = client.account_state or {}
    try:
        secret = json.loads(SECRET_SHOP_QUOTE.read_bytes())
    except (OSError, ValueError):
        secret = None
    star = star_quote()
    data = rules(client, secret)
    due = secret_shop_next_free(state)
    if not due:
        free = "货架时间未知，免费资格以服务器为准"
    elif due <= time.time() * 1000:
        free = "预计现在可用"
    else:
        free = datetime.fromtimestamp(due / 1000, timezone(timedelta(hours=8))).strftime("北京时间 %m-%d %H:%M:%S")
    lines = ["秘密商店下次免费刷新 · " + free]
    if data:
        remaining = quota(state, data["secret"], (state.get("AccountSaveData") or {}).get("RandomStoreDayRefreshCount"))
        limit = "今日剩余 %d/%d 次" % remaining if remaining else "今日剩余未知"
        lines.append(f"秘密商店 · 每次 {secret['unitPrice']} 钻石，{limit}")
    else:
        lines.append("秘密商店钻石报价待核实，暂停付费刷新。")
    if star and (star_data := rules(client, star)):
        info = star_source_query(client)
        remaining = quota(state, star_data["star"], info.get("refreshCount")) if info.get("ok") else None
        limit = "今日剩余 %d/%d 次" % remaining if remaining else "今日剩余未知"
        lines.append(f"星源商店 · 免费刷新，{limit}，每件装备 {star_data['equipment']['amount']} 彩虹星源")
    else:
        lines.append("星源商店报价待核实，暂停刷新。")
    return lines
