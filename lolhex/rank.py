"""查自己的水平：名字#编号 → 区内前百分之几 + 分段（aramhex.com/api/rank）。

只返回前百分比、分段、近 30 天局数和数据日期，不返回分数。查询有次数限制。
"""

from __future__ import annotations

import html
import math
import re

import requests

from . import __version__, cloud

# 从游戏客户端复制的名字前后带看不见的方向控制符（⁦名字⁩#⁦编号⁩），不去掉永远查不到（10-23 日志里 5 个人反复查不到）
_INVISIBLE = re.compile("[​-‏‪-‮⁠-⁩﻿]")


class RankError(Exception):
    """查不了：消息直接给用户看。"""


def normalize(riot_id: str) -> str:
    """去掉看不见的字符；全角＃换成 #，# 两边的空格去掉（和官网查分页一样）。"""
    s = _INVISIBLE.sub("", riot_id or "").replace("＃", "#")
    return re.sub(r"\s*#\s*", "#", s).strip()


def lookup(riot_id: str, timeout: float = 10) -> dict:
    """返回 {"as_of", "results": [...]}；查不到或失败抛 RankError。"""
    riot_id = normalize(riot_id)
    name, sep, tag = riot_id.rpartition("#")
    if not sep or not name.strip() or not tag.strip():
        raise RankError("请填「名字#编号」，比如：提莫#12345")
    cfg = cloud.get().get("rank") or {}
    if not cfg.get("enabled", True):
        raise RankError(cfg.get("message") or "查询暂时关闭，请稍后再试")
    try:
        r = requests.get(cfg.get("api") or cloud.DEFAULT["rank"]["api"], params={"id": riot_id},
                         headers={"X-AramHex": __version__, "User-Agent": f"aramhex/{__version__}"}, timeout=timeout)
    except requests.RequestException:
        raise RankError("连不上查询服务，请稍后再试")
    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.status_code == 200 and body.get("results"):
        return body
    raise RankError(body.get("error") or ("查询服务暂时不可用，请稍后再试" if r.status_code >= 500 else f"查询失败（{r.status_code}）"))


def top_pct(x: float) -> str:
    v = x * 100
    return f"{v:.2f}%" if v < 1 else f"{v:.1f}%" if v < 10 else f"{v:.0f}%"


def _finite_number(v) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v) if math.isfinite(v) else None


def describe(res: dict) -> str:
    """一句话：前 3.1%（高分）· 艾欧尼亚 · 近 30 天 120 局 · 数据截至 10-16"""
    if not isinstance(res, dict):
        return ""
    results = res.get("results")
    if not isinstance(results, list) or not results or not isinstance(results[0], dict):
        return ""
    r = results[0]
    top = _finite_number(r.get("top"))
    games = _finite_number(r.get("games"))
    band_name = r.get("band_name")
    region_name = r.get("region_name")
    if (top is None or games is None
            or not isinstance(band_name, str) or not isinstance(region_name, str)):
        return ""
    s = (f"前 {top_pct(top)}（{html.escape(band_name)}）· {html.escape(region_name)}"
         f" · 近 30 天 {int(games)} 局")
    as_of = res.get("as_of")
    if isinstance(as_of, str) and as_of[5:10]:
        s += f" · 数据截至 {html.escape(as_of[5:10])}"
    solo_top = _finite_number(r.get("solo_top"))
    if solo_top:
        solo_games = _finite_number(r.get("solo_games"))
        s += f"<br>单排对局水平：相当于区内前 {top_pct(solo_top)}（近 30 天单排 {int(solo_games) if solo_games is not None else 0} 局）"
    extras = []
    for x in results[1:3]:
        if isinstance(x, dict) and isinstance(x.get("region_name"), str) and isinstance(x.get("band_name"), str):
            extras.append(f"{html.escape(x['region_name'])} {html.escape(x['band_name'])}")
    if extras:
        s += "<br>另有：" + "、".join(extras)
    return s
