"""出装、召唤师技能的富文本（主窗口和浮窗共用）：装备和召唤师技能都只放图标。
图标还没下载好时先显示名字，下载完 IconCache.version 变化后界面重新渲染。"""

from __future__ import annotations

from html import escape
from pathlib import Path
from urllib.parse import quote, unquote

GRAY = "#9aa8be"
GOLD = "#e6c77c"


def _pct(x) -> str:
    return "—" if x is None else f"{x * 100:.1f}%"


def _title(text: str) -> str:
    return f"<b style='color:{GOLD}'>{escape(text)}</b>"


def tooltip_from_href(href: str) -> str:
    """解析图标悬停链接中的装备/召唤师技能名称。"""
    if href and href.startswith("tip:"):
        return unquote(href[4:])
    return ""


def _img_src(path: str) -> str:
    """路径含 # / ? / % 时转为 file:// URI，防止 Qt 富文本按 URL 截断裂图。"""
    if any(ch in path for ch in "#?%"):
        p = Path(path)
        if not p.is_absolute():
            p = p.resolve()
        return p.as_uri()
    return path


def _img(path: str, size: int, tip: str = "") -> str:
    tag = f'<img src="{escape(_img_src(path), quote=True)}" width="{size}" height="{size}" align="middle">'
    if tip:
        return f'<a href="tip:{quote(tip)}" style="text-decoration:none">{tag}</a>'
    return tag


def item(icons, it: dict, size: int) -> str:
    """装备：只放图标（还没下载好时临时用名字），悬停显示装备名。"""
    p = icons.local("item", it.get("id"), it.get("icon")) if icons else None
    name = str(it.get("name") or "")
    return _img(p, size, name) if p else escape(name or str(it.get("id") or ""))


def spell_pair(icons, row: dict, size: int) -> str:
    """召唤师技能组合：只放图标（没下载好时临时用名字），悬停显示技能名。"""
    out = []
    for s in row.get("spells") or []:
        p = icons.local("spell", s.get("id"), s.get("icon")) if icons and s.get("id") else None
        name = str(s.get("name") or "")
        out.append(_img(p, size, name) if p else escape(name))
    return "&nbsp;".join(out)


def skills_line(d: dict, show_win: bool) -> str | None:
    """加点只写主副：「主 Q · 副 E」（不列逐级加点）。"""
    sk = d.get("skills") or []
    mx = [k for k in (sk[0].get("max") or []) if k in "QWE"] if sk else []
    if not mx:
        return None
    order = "主 " + mx[0] + (" · 副 " + mx[1] if len(mx) > 1 else "")
    s = f"{_title('加点')}　<b style='color:#f3ebd8'>{order}</b>"
    if show_win and sk[0].get("win") is not None:
        s += f" <span style='color:{GRAY}'>{_pct(sk[0]['win'])}</span>"
    return s


def lines(d: dict, icons, show_win: bool, size: int = 24, compact: bool = False) -> list[str]:
    """出装相关的几行：召唤师技能（有数据时）、核心三件（最多 3 套）、鞋子、出门装。compact=浮窗（图标小一号、行更紧凑）。"""
    b = d.get("builds") or {}
    wr = (lambda x: f" <span style='color:{GRAY}'>{_pct(x)}</span>") if show_win else (lambda x: "")
    out = []
    sums = d.get("summoners") or []  # panel.sort_summoners 已经筛好（出场 ≥3% 且 ≥1000 局、按胜率、最多三组）
    if sums and d.get("summoner_source"):
        out.append(f"<span style='color:{GRAY};font-size:11px'>召唤师技能：" + escape(d["summoner_source"])
                   + " · " + escape(str(d.get("summoner_source_date") or "日期未知")) + "</span>")

    def stat(s):  # 胜率在前（按胜率排的），排得下就带上出场；关了显示胜率只写出场
        return (f"胜率 {_pct(s.get('win'))} · " if show_win else "") + f"出场 {_pct(s.get('pick'))}"
    if sums and compact:  # 浮窗：一组一行，第一行带标题，第二行对齐
        for i, s in enumerate(sums):
            head = f"{_title('召唤师技能')}　" if i == 0 else "<span style='color:transparent'><b>召唤师技能</b></span>　"
            out.append(head + spell_pair(icons, s, size) + f" <span style='color:{GRAY}'>{stat(s)}</span>")
    elif sums:
        out.append(_title("召唤师技能"))
        out.extend(f"　{spell_pair(icons, s, size)} <span style='color:{GRAY}'>{stat(s)}</span>" for s in sums)

    its = (d.get("item_stats") or [])[: 4 if compact else 6]
    if its:  # 统计数据里的装备（数据里有 hero_items.json 才有）
        out.append(f"{_title('常出装备')}　" + "　".join(item(icons, x["item"], size) + wr(x.get("win")) for x in its))

    def core(c):
        separator = " → " if c.get("ordered") is True else " + "
        return separator.join(item(icons, x, size) for x in c.get("items") or []) + wr(c.get("win"))
    cores = b.get("core") or []
    if cores:  # 选了分段时标出用的是哪档（前 5% 或全体）
        band = d.get("core_band")
        out.append(_title("核心三件") + (f" <span style='color:{GRAY}'>{escape(band)}</span>" if band else ""))
        out.extend("　" + core(c) for c in cores[:3])
    shoes = (b.get("shoes") or [])[:2]
    if shoes:
        out.append(f"{_title('鞋子')}　" + "　".join(item(icons, x["item"], size) + wr(x.get("win")) for x in shoes))
    if b.get("start"):
        s = b["start"][0]
        out.append(f"{_title('出门装')}　" + " + ".join(item(icons, x, size) for x in s.get("items") or []) + wr(s.get("win")))
    return out
