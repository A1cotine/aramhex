"""数据来源一行字（主窗口和浮窗共用），文字都已转义。"""
from datetime import datetime, timedelta, timezone
from html import escape
import re

_PATCH_RE = re.compile(r"^[vV]?(\d+(?:\.\d+)*)")


def _patch_tuple(value) -> tuple[int, ...] | None:
    if value is None:
        return None
    m = _PATCH_RE.match(str(value).strip())
    if not m:
        return None
    return tuple(int(part) for part in m.group(1).split("."))


def _patch_newer(game_patch, dataset_patch) -> bool:
    gv, dv = _patch_tuple(game_patch), _patch_tuple(dataset_patch)
    if gv is None or dv is None:
        return False
    n = max(len(gv), len(dv))
    return gv + (0,) * (n - len(gv)) > dv + (0,) * (n - len(dv))


def _bjt(value, fmt="%m-%d"):
    try:
        stamp = datetime.fromisoformat(str(value))
        if stamp.tzinfo is not None:
            return stamp.astimezone(timezone(timedelta(hours=8))).strftime(fmt)
    except (TypeError, ValueError):
        pass
    return ""


def data_status_html(d):
    if not d.get("dataset"):
        parts = ["没有统计数据"]
    else:
        parts = ([d["dataset_mode_label"]] if d.get("dataset_mode_label") else []) + [f"{d.get('dataset_patch')} 版本"]
        matches = d.get("dataset_matches")
        if isinstance(matches, int) and not isinstance(matches, bool) and matches > 0:
            parts.append(f"{matches:,} 局" if matches < 10000 else f"{matches / 10000:.0f} 万局")
        day = _bjt(d.get("dataset_snapshot"))
        if day:
            parts.append(f"截至 {day}")
        if _patch_newer(d.get("patch"), d.get("dataset_patch")):
            parts.append(f"游戏已更新到 {d['patch']}，统计数据还没更新")
    if d.get("event_fallback") and d.get("event_label"):
        parts.append(f"{d['event_label']}的数据还没出，先用常规")
    if d.get("error"):
        parts.append("官方资料获取失败")
    return escape(" · ".join(parts))
