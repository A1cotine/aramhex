"""单英雄资料面板：胜率与评级、海克斯全表、出装、加点。主窗口和游戏内浮窗共用。"""

from __future__ import annotations

from . import recommend

MIN_SHARE = 0.1     # 旧的非核心出装栏目仍按现有规则过滤低出场组合。

# 召唤师技能组合：出场率 ≥3% 且至少 1000 局的，按胜率排，最多三组（用户 10-23 定，和官网数据页一致）。
# 以前是 ≥10%、最多两组：一半英雄只剩一组，格温的疾跑+雪球（5%、胜率最高、1 万多局）被挡掉。
# 一组都不够时（极少见）放出场最多的那一组。
SUMMONER_MIN_PICK = 0.03
SUMMONER_MIN_GAMES = 1000
SUMMONER_SHOW = 3


def sort_summoners(rows: list[dict]) -> list[dict]:
    enough = sorted((r for r in rows if r["pick"] >= SUMMONER_MIN_PICK and r["games"] >= SUMMONER_MIN_GAMES),
                    key=lambda r: -r["win"])
    return enough[:SUMMONER_SHOW] or sorted(rows, key=lambda r: -r["games"])[:1]


def by_win(rows: list[dict], min_games: int = 0) -> list[dict]:
    """非核心出装栏目保持原有的出场筛选和胜率排序。"""
    def share(x):
        return x.get("pick") or x.get("games") or 0
    top = max((share(x) for x in rows), default=0)
    keep = [x for x in rows if x.get("win") is not None and share(x) >= top * MIN_SHARE
            and (x.get("games") is None or x["games"] >= min_games)]
    return sorted(keep, key=lambda x: -x["win"])


def hero_panel(store, hero_key, k: int = 300, *, allow_network: bool = True) -> dict | None:
    hid = store.resolve_hero(hero_key)
    if not hid:
        return None
    data = store.hero(hid, allow_network=allow_network) or {}
    ag = store.win_data(hid, allow_network=allow_network) or {}
    ag_augs = ag.get("augments") or {}
    augments = store.augments
    excluded = store.excluded_augments() if hasattr(store, "excluded_augments") else {}
    # 测试服数据的新海克斯：只显示测试服胜率，不算 Δ，不进「推荐海克斯」排行（不是同一个版本的数据）
    provisional = store.provisional_augments() if hasattr(store, "provisional_augments") else {}
    blend = recommend.band_blend(store, hid, ag, k)  # 选了分段：Δ 和三选一一样按分段、全体综合

    augs = []
    seen_ids: set[str] = set()

    def build_aug_row(a: dict) -> dict | None:
        aid = a["id"]
        if aid in recommend.HIDDEN_AUGMENTS or aid in excluded:
            return None
        meta = augments.get(aid, {})
        raw_name = meta.get("name")
        if not raw_name:
            from .i18n import chinese_augment_name
            raw_name = chinese_augment_name(aid) or aid
        x = ag_augs.get(aid) or {}
        bl = (blend or {}).get(aid)
        d = None
        if aid in provisional:
            pass
        elif blend is not None:
            d = bl.get("delta") if bl else None
        elif x.get("win") is not None and x.get("games") and ag.get("sample_win") is not None:
            d = recommend.smoothed_delta(x["win"], x["games"], ag["sample_win"], k)
        if aid in provisional:
            source = "pbe" if x else None
        elif x or bl:
            source = "public"
        else:
            source = None
        row = {**a, "rarity": a.get("rarity") or meta.get("rarity"),
               "name": recommend.display_name(aid, raw_name), "icon": meta.get("icon"),
               "desc": meta.get("desc"), "win": x.get("win"), "games": x.get("games"),
               "source": source,
               "delta": None if d is None else round(d, 2),
               "sample": recommend.sample_level((bl or {}).get("games_all") or x.get("games"))}
        if bl is not None:
            row["win_all"] = bl.get("win_all")
            row["games_all"] = bl.get("games_all")
        return row

    for a in data.get("augments", []):
        seen_ids.add(a["id"])
        row = build_aug_row(a)
        if row is not None:
            augs.append(row)
    # 选分段时，对本段 0 局但全体有数据（存在于 blend）且不在官方海克斯列表中的条目进行补齐
    if blend:
        for aid in blend:
            if aid in seen_ids:
                continue
            seen_ids.add(aid)
            row = build_aug_row({"id": aid})
            if row is not None:
                augs.append(row)

    items = store.items

    def item(i, name=None):
        it = items.get(str(i), {})
        return {"id": str(i), "name": it.get("name") or name or str(i), "icon": it.get("icon")}

    b = data.get("builds") or {}
    # 核心三件由资料包完成样本筛选和推荐排序；其他旧栏目保持原有客户端规则。
    # 1.1.7：选了前 5% 且这个英雄前 5% 有够格路线时换成前 5% 的，否则用资料包里的全体（选了分段时标「全体」）。
    band_core = store.core_builds(hid) if hasattr(store, "core_builds") else None
    core = band_core or b.get("core", [])
    core_band = store.equipment_label(bool(band_core)) if hasattr(store, "equipment_label") and core else None
    builds = {
        "full": [{**x, "items": [item(i) for i in x["items"]]} for x in by_win(b.get("full", []))],
        "core": [{**x, "items": [item(i) for i in x["items"]]} for x in core],
        "first": [{**x, "item": item(x["item"])} for x in by_win(b.get("first", []))],
        "shoes": [{**x, "item": item(x["item"])} for x in by_win(b.get("shoes", []))],
        "start": [{**x, "items": [item(i) for i in x["items"]]} for x in by_win(b.get("start", []))],
    }
    # 统计数据里的召唤师技能、装备（数据里有 hero_spells.json / hero_items.json 才有）
    summoners, sum_src, item_stats = [], "", []
    if hasattr(store, "hero_spells"):
        spells = store.spells
        rows, sum_src = store.hero_spells(hid)
        summoners = [{**r, "spells": [{"id": x, "name": (spells.get(x) or {}).get("name") or x,
                                       "icon": (spells.get(x) or {}).get("icon")} for x in r["spells"]]}
                     for r in sort_summoners(rows)]
        rows, _ = store.hero_items(hid)
        item_stats = [{**r, "item": item(r["item"])} for r in rows[:6]]
    rank = (store.ranks.get("heroes") or {}).get(hid, {})
    n_heroes = len(store.ranks.get("heroes") or {}) or None
    status = store.status()
    official = status.get("official") or {}
    return {
        "hero": store.heroes.get(hid),
        "rank": {**rank, "total": n_heroes},
        "augments": augs, "builds": builds, "core_band": core_band, "skills": data.get("skills", []), "spells": data.get("spells", {}),
        "partners": [{**p, "hero": store.heroes.get(p["hero"], {"id": p["hero"]})}
                     for p in data.get("partners", [])],
        "date": data.get("date"), "patch": store.static.get("patch"),
        "data_patch": ag.get("patch"), "data_revision": status.get("dataset_revision"),
        "official_revision": official.get("official_revision"), "official_origin": official.get("official_origin"),
        "splash": data.get("splash"),
        "win_source": ag.get("label") or "暂无统计数据", "summoners": summoners,
        "summoner_source": sum_src if summoners else "", "summoner_source_date": str(getattr(getattr(store, "dataset", None), "snapshot_at", "") or "")[:10] or None,
        "item_stats": item_stats,
    }
