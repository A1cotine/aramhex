"""统计数据（公开数据仓库 github.com/czgreat/aramhex-data 的格式）。

一份数据 = 一个目录：
    latest.json                      清单：版本、样本时间、文件列表（SHA-256、大小）
    meta.json                        口径、样本时间窗、局限
    heroes.json / hero_augments.json 全体
    bands/<casual|mid|high|top>/heroes.json、hero_augments.json   分段（可选）

两个来源，用样本更新的那份：
- 安装包内置：lolhex/data/bundled/（发版时由 scripts/update_data.py 放进来）；
- 下载的：<app_home>/data/public/（启动时查数据仓库的 latest.json，有新数据就下载，逐个文件校验 SHA-256）。
  官方安装包先用官网，连不上用 GitHub 数据仓库；公开源码只用 GitHub 数据仓库。

官方资料（英雄、海克斯字典、出装、加点）仍由父类 DataStore 直接从腾讯取。
"""

from __future__ import annotations

from contextlib import nullcontext
import hashlib
import json
import logging
import math
import shutil
import sys
import threading
import time
from pathlib import Path
from urllib.parse import unquote

import requests

from .. import DATA_REPO, cloud, official
from . import http
from .store import DataStore, _read

log = logging.getLogger(__name__)
_ORIG_CLOUD_FETCH = cloud.fetch
_ORIG_REQUESTS_GET = requests.get

# 1.1.1 起只分三档（数据里 high、top 早就合成了「前 5%」，bands/top 和 bands/high 内容相同）
BANDS = {"casual": "娱乐", "mid": "中分", "high": "前 5%"}
BAND_ALIASES = {"top": "high"}  # 老设置文件、查分服务里的 top 当 high


def norm_band(band):
    return BAND_ALIASES.get(band, band) if band else band


# 1.1.6：装备推荐（核心三件、命运之武器首件装备）只有「全体」和「前 5%」两档，数据从 seq18 起有
# bands/high/core_builds.json、bands/high/hero_augment_items.json。选了前 5% 就用前 5% 的；
# 这个英雄前 5% 没有够格的（样本不够门槛）就用全体，并标明「全体」。中分、娱乐没有单独的装备推荐，用全体。
EQUIPMENT_BANDS = ("high",)
ALL_LABEL = "全体"
BUNDLED_DIR = Path(__file__).with_name("bundled")
RAW_BASE = f"https://raw.githubusercontent.com/{DATA_REPO}/main"
DATA_SOURCES: list[str] = [RAW_BASE]
# 旧版的 tag 探测只对显式传入的测试地址启用；正式默认配置没有外部 tag 主机。
DATA_TAG_HOSTS: tuple[str, ...] = ()
DATA_TAG_FMT = "https://{host}/gh/" + DATA_REPO + "@data-v{seq}"
SYNC_EVERY_S = 6 * 3600
SCHEMA_VERSION = 1


class DatasetError(ValueError):
    pass


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _relative_json(name: str) -> str:
    # Use the same path spelling on Windows and on the data server. In
    # particular, pathlib on Windows discards the root for drive-qualified paths.
    if (not isinstance(name, str) or not name or not name.endswith(".json")
            or unquote(name) != name or any(c in name for c in '\\:?#<>"|*')
            or any(ord(c) < 32 for c in name)):
        raise DatasetError(f"数据清单里有不合法的文件名：{name!r}")
    for part in name.split("/"):
        stem = part.split(".", 1)[0].upper()
        if (part in ("", ".", "..") or part.endswith((" ", "."))
                or stem in {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
                or stem in {f"{p}{n}" for p in ("COM", "LPT") for n in "123456789¹²³"}):
            raise DatasetError(f"数据清单里有不合法的文件名：{name!r}")
    return name


def _dataset_file(root: Path, name: str) -> Path:
    target = root / _relative_json(name)
    if not target.resolve().is_relative_to(root.resolve()):
        raise DatasetError(f"数据文件路径超出目录：{name!r}")
    return target


def check_manifest(manifest: dict) -> dict:
    if not isinstance(manifest, dict) or manifest.get("schema_version") != SCHEMA_VERSION:
        raise DatasetError("数据清单版本不支持")
    files = manifest.get("files")
    if not isinstance(files, dict) or "meta.json" not in files or "heroes.json" not in files \
            or "hero_augments.json" not in files:
        raise DatasetError("数据清单缺文件")
    for name, f in files.items():
        _relative_json(name)
        if not isinstance(f, dict) or len(str(f.get("sha256", ""))) != 64:
            raise DatasetError(f"数据清单里 {name} 没有 SHA-256")
        if "size" in f and f["size"] is not None:
            size = f["size"]
            if type(size) is not int or not 0 <= size <= PACK_MAX_UNPACKED:
                raise DatasetError(f"数据清单里 {name} 的大小无效")
    return manifest


def _required_number(value, *, integer: bool = False, minimum=None, maximum=None) -> bool:
    if integer and type(value) is not int:
        return False
    if not integer and (type(value) not in (int, float) or isinstance(value, bool)):
        return False
    try:
        finite = math.isfinite(value)
    except OverflowError:
        return False
    if not finite:
        return False
    return ((minimum is None or value >= minimum) and
            (maximum is None or value <= maximum))


def _validate_table_shape(name: str, value, *, augment: bool = False) -> None:
    if not isinstance(value, dict) or not value:
        raise DatasetError(f"{name} 顶层必须是对象")
    for hid, row in value.items():
        if not isinstance(hid, str) or not hid.isdigit() or not isinstance(row, dict):
            raise DatasetError(f"{name} 有无效英雄记录")
        if augment:
            for aid, stats in row.items():
                if not isinstance(aid, str) or not aid.isdigit() or not isinstance(stats, dict):
                    raise DatasetError(f"{name} 有无效海克斯记录")
                _validate_stats(name, stats)
        else:
            _validate_stats(name, row, require_win_rate=True)


def _validate_stats(name: str, stats: dict, *, require_win_rate: bool = True) -> None:
    required = ("games", "wins") + (("win_rate",) if require_win_rate else ())
    if any(k not in stats for k in required):
        raise DatasetError(f"{name} 缺少统计字段")
    if not _required_number(stats["games"], integer=True, minimum=1):
        raise DatasetError(f"{name} 局数字段无效")
    if not _required_number(stats["wins"], integer=True, minimum=0, maximum=stats["games"]):
        raise DatasetError(f"{name} 胜场字段无效")
    if require_win_rate and not _required_number(stats["win_rate"], minimum=0, maximum=1):
        raise DatasetError(f"{name} 胜率字段无效")


def _check_bands_manifest(manifest: dict) -> None:
    band_files = {name for name in manifest["files"] if name.startswith("bands/")}
    expected_bands = {f"bands/{band}/{kind}.json" for band in (*BANDS, "top")
                      for kind in ("heroes", "hero_augments")}
    if manifest.get("bands") is True and not expected_bands <= set(manifest["files"]):
        raise DatasetError("分段数据缺少完整表")
    if manifest.get("bands") is not True and band_files:
        raise DatasetError("清单声明无分段但包含分段数据")


def _validate_file_shape(name: str, value) -> None:
    if name == "meta.json":
        if not isinstance(value, dict):
            raise DatasetError("meta.json 顶层必须是对象")
        for key in ("provisional_augments", "removed_augments", "excluded_augments"):
            if key in value and not isinstance(value[key], dict):
                raise DatasetError(f"meta.json 的 {key} 必须是对象")
    elif name == "heroes.json" or (name.startswith("bands/") and name.endswith("/heroes.json")):
        _validate_table_shape(name, value)
    elif name == "hero_augments.json" or (name.startswith("bands/") and name.endswith("/hero_augments.json")):
        _validate_table_shape(name, value, augment=True)
    elif name.rsplit("/", 1)[-1] in ("hero_spells.json", "hero_items.json"):
        # 可选表（含分段里的）只校验到「英雄 → 对象」这一层；每行坏数据由面板过滤，保留能用的行
        if not isinstance(value, dict):
            raise DatasetError(f"{name} 顶层必须是对象")
        for hid, rows in value.items():
            if not isinstance(hid, str) or not hid.isdigit() or not isinstance(rows, dict):
                raise DatasetError(f"{name} 有无效英雄记录")


def _needs_shape_check(name: str) -> bool:
    return (name in ("meta.json", "heroes.json", "hero_augments.json")
            or (name.startswith("bands/") and (name.endswith("/heroes.json") or name.endswith("/hero_augments.json")))
            or name.rsplit("/", 1)[-1] in ("hero_spells.json", "hero_items.json"))


def _validate_dataset_shape(folder: Path, manifest: dict) -> None:
    """校验下载资料的实际消费形状，避免正确 SHA 的坏 JSON 被激活。"""
    _check_bands_manifest(manifest)
    for name in manifest["files"]:
        if _needs_shape_check(name):
            _validate_file_shape(name, _read(folder / name))


class Dataset:
    """读进内存的一份数据。构造时单次读盘逐个文件核对 SHA-256 并校验核心结构，不对就整份不用。"""

    def __init__(self, folder: Path, origin: str):
        self.folder, self.origin = Path(folder), origin
        manifest = _read(self.folder / "latest.json")
        if manifest is None:
            raise DatasetError(f"{folder} 没有 latest.json")
        self.manifest = check_manifest(manifest)
        _check_bands_manifest(self.manifest)
        meta: dict | None = None
        heroes_all: dict | None = None
        augs_all: dict | None = None
        for name, f in self.manifest["files"].items():
            p = _dataset_file(self.folder, name)
            if not p.is_file():
                raise DatasetError(f"{name} 缺失或校验不对")
            raw = p.read_bytes()
            if hashlib.sha256(raw).hexdigest() != f["sha256"]:
                raise DatasetError(f"{name} 缺失或校验不对")
            if _needs_shape_check(name):
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeError):
                    parsed = None
                _validate_file_shape(name, parsed)
                if name == "meta.json":
                    meta = parsed
                elif name == "heroes.json":
                    heroes_all = parsed
                elif name == "hero_augments.json":
                    augs_all = parsed
        self._init_fields(manifest, meta, heroes_all, augs_all)

    def _init_fields(self, manifest: dict, meta: dict | None, heroes_all: dict | None, augs_all: dict | None) -> None:
        self.manifest = manifest
        self.meta = meta or {}
        self.patch = str(self.manifest.get("patch") or self.meta.get("patch") or "")
        self.snapshot_at = str(self.manifest.get("snapshot_at") or "")
        self.seq = int(self.manifest.get("seq") or 0)  # 数据更新序号，对应 tag data-v<seq>
        self.mode = str(self.manifest.get("mode") or "normal")       # normal / first-prismatic 等
        self.mode_label = str(self.manifest.get("mode_label") or "")
        # 数据版本号：整份清单（全部文件的 SHA-256 + 样本时间）的摘要，任何一个文件变了都会变
        ident = json.dumps([self.patch, self.snapshot_at, self.manifest["files"]], sort_keys=True)
        self.revision = hashlib.sha256(ident.encode("utf-8")).hexdigest()[:12]
        self._tables: dict[str, tuple[dict, dict]] = {}
        if heroes_all is not None and augs_all is not None:
            self._tables[""] = (heroes_all, augs_all)
        self._shrink: dict[str, int] = {}

    @classmethod
    def from_verified(cls, folder: Path, origin: str, manifest: dict,
                      meta: dict | None, heroes_all: dict | None, augs_all: dict | None) -> "Dataset":
        """用内存中已完成全部 SHA-256 与结构校验的数据构造 Dataset，避免重复全量读盘。"""
        obj = cls.__new__(cls)
        obj.folder = Path(folder)
        obj.origin = origin
        obj._init_fields(manifest, meta, heroes_all, augs_all)
        return obj

    def bands_available(self) -> bool:
        return all(f"bands/{b}/heroes.json" in self.manifest["files"] for b in BANDS)

    def band_shrink(self, band: str) -> int:
        if band not in self._shrink:
            self._shrink[band] = _band_shrink(self.table(None), self.table(band))
        return self._shrink[band]

    def optional_table(self, name: str, band: str | None = None) -> dict:
        """可选的数据文件（hero_spells.json、hero_items.json，1.1.1 起读）：清单里有就读，没有返回 {}。
        选了分段且有分段文件时读分段的。老版本客户端不认这些文件，忽略。"""
        for prefix in ((f"bands/{band}/",) if band else ()) + ("",):
            if prefix + name in self.manifest["files"]:
                key = "opt:" + prefix + name
                if key not in self._tables:
                    data = _read(self.folder / (prefix + name))
                    self._tables[key] = data if isinstance(data, dict) else {}
                return self._tables[key]
        return {}

    def band_table(self, name: str, band: str) -> dict | None:
        """只读分段自己的文件（bands/<band>/<name>），不退回全体；清单里没有返回 None。"""
        if f"bands/{band}/{name}" not in self.manifest["files"]:
            return None
        return self.optional_table(name, band)

    def table(self, band: str | None) -> tuple[dict, dict]:
        """(heroes, hero_augments)；band=None 为全体。"""
        key = band or ""
        if key not in self._tables:
            prefix = f"bands/{band}/" if band else ""
            self._tables[key] = (_read(self.folder / f"{prefix}heroes.json") or {},
                                 _read(self.folder / f"{prefix}hero_augments.json") or {})
        return self._tables[key]


SHRINK_DEFAULT, SHRINK_MIN, SHRINK_MAX = 3000, 1000, 30000


def _band_shrink(tables_all: tuple[dict, dict], tables_band: tuple[dict, dict]) -> int:
    """分段和全体综合时的 K（局数）：分段里有 K 局时，「这个海克斯比英雄平均高多少」分段和全体各信一半。
    按这份数据自己估：同英雄同海克斯，分段的优势减全体的优势，方差扣掉随机误差就是真实差别 τ²，K = 0.25 / τ²。
    16.20 估出来：娱乐、中分约 1.1 万，前 5% 约 3400。格子太少（新版本刚开始）用默认值。"""
    heroes_all, augs_all = tables_all
    heroes_b, augs_b = tables_band
    sq = noise = 0.0
    n = 0
    for hid, augs in augs_b.items():
        hb, ha = heroes_b.get(hid), heroes_all.get(hid)
        if not hb or not ha:
            continue
        for aid, x in augs.items():
            y = (augs_all.get(hid) or {}).get(aid)
            if not y or x.get("games", 0) < 1000 or not y.get("games"):
                continue
            d = (x["win_rate"] - hb["win_rate"]) - (y["win_rate"] - ha["win_rate"])
            p = x["win_rate"]
            sq += d * d
            noise += p * (1 - p) * max(1 / x["games"] - 1 / y["games"], 1 / y["games"])
            n += 1
    if n < 200:
        return SHRINK_DEFAULT
    tau2 = sq / n - noise / n
    if tau2 <= 0:
        return SHRINK_MAX
    return int(min(SHRINK_MAX, max(SHRINK_MIN, 0.25 / tau2)))


def load_best(folders: list[tuple[Path, str]]) -> Dataset | None:
    """在几个候选目录里挑样本最新、校验通过的一份。"""
    best = None
    for folder, origin in folders:
        try:
            ds = Dataset(folder, origin)
        except (DatasetError, OSError, ValueError) as e:
            if (Path(folder) / "latest.json").exists():
                log.warning("统计数据 %s 不能用：%s", folder, e)
            continue
        if best is None or (ds.snapshot_at, ds.patch, ds.seq) > (best.snapshot_at, best.patch, best.seq):
            best = ds
    return best


def _previous_folders(dest: Path) -> list[Path]:
    """收集与 dest 对应的所有历史 .previous-<时间戳> 残留目录。"""
    prefix = dest.name + ".previous-"
    if not dest.parent.is_dir():
        return []
    return [folder for folder in sorted(dest.parent.glob(prefix + "*"), reverse=True)
            if folder.is_dir() and folder.name.removeprefix(prefix).isdecimal()]


def _cached_folders(dest: Path) -> list[tuple[Path, str]]:
    """切换中断后，现用目录可能还没就位，先用已保存的上一个版本。"""
    if dest.exists():
        return [(dest, "downloaded")]
    return [(folder, "downloaded") for folder in _previous_folders(dest)]


def _rename_with_retry(src: Path, dst: Path, attempts: int = 5) -> None:
    """目录重命名：Windows 遇到杀毒/索引短暂占用时退避重试。"""
    for attempt in range(attempts):
        try:
            src.rename(dst)
            return
        except PermissionError:
            if sys.platform != "win32" or attempt == attempts - 1:
                raise
            time.sleep(0.05 * (attempt + 1))


def newer_manifest(remote: dict, current: Dataset | None) -> bool:
    """样本时间优先；同快照按发布序号防回退，再兼容同序号内容修订。"""
    if current is None:
        return True
    remote_time = (str(remote.get("snapshot_at") or ""), str(remote.get("patch") or ""))
    current_time = (current.snapshot_at, current.patch)
    if remote_time != current_time:
        return remote_time > current_time
    remote_seq = int(remote.get("seq") or 0)
    if remote_seq != current.seq:
        return remote_seq > current.seq
    ident = json.dumps([remote_time[1], remote_time[0], remote["files"]], sort_keys=True)
    return hashlib.sha256(ident.encode("utf-8")).hexdigest()[:12] != current.revision


PACK_FORMAT = "aramhex-pack-1"
PACK_MAX_UNPACKED = 128 * 1024 * 1024
PACK_MAX_COMPRESSED = 32 * 1024 * 1024
MANIFEST_MAX_BYTES = 256 * 1024
_UNSET = object()
_VERIFIED_LOCK = threading.Lock()
_RECENT_VERIFIED: dict[Path, tuple[int, int, Dataset]] = {}


def _remember_verified(folder: Path, ds: Dataset) -> None:
    try:
        st = (folder / "latest.json").stat()
        key = folder.resolve()
    except OSError:
        return
    with _VERIFIED_LOCK:
        if len(_RECENT_VERIFIED) > 16:
            _RECENT_VERIFIED.clear()
        _RECENT_VERIFIED[key] = (st.st_mtime_ns, st.st_size, ds)


def _take_verified(folder: Path) -> Dataset | None:
    try:
        st = (folder / "latest.json").stat()
        key = folder.resolve()
    except OSError:
        return None
    with _VERIFIED_LOCK:
        entry = _RECENT_VERIFIED.pop(key, None)
    if entry is None:
        return None
    mtime_ns, size, ds = entry
    if mtime_ns == st.st_mtime_ns and size == st.st_size:
        ds.folder = folder
        return ds
    return None


def _dump_json(obj) -> bytes:
    """和数据仓库导出时完全一样的写法，还原出的文件和原文件逐字节一致。"""
    return (json.dumps(obj, ensure_ascii=False, indent=1, sort_keys=True) + "\n").encode("utf-8")


def make_pack(folder: Path, manifest: dict) -> bytes:
    """一份数据 → 压缩包（官网镜像生成，和 unpack 配对）。"""
    import lzma
    files = {}
    for name in manifest["files"]:
        obj = json.loads(_dataset_file(Path(folder), name).read_text(encoding="utf-8"))
        if name.endswith("hero_augments.json"):
            obj = {h: [[int(a), s["games"], s["wins"], 1 if s.get("low_sample") else 0] for a, s in sorted(d.items())]
                   for h, d in obj.items()}
        files[name] = obj
    raw = json.dumps({"format": PACK_FORMAT, "files": files}, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return lzma.compress(raw.encode("utf-8"), preset=9 | lzma.PRESET_EXTREME)


def unpack(blob: bytes) -> dict[str, bytes]:
    """官网镜像上的压缩包（xz）→ {文件名: 原文件字节}。hero_augments 在包里是 [海克斯ID, 局数, 胜场, 样本少]，
    胜率按导出时的算法 round(胜场/局数, 6) 还原。限制解压上限 128 MB，防压缩炸弹。"""
    import lzma
    decomp = lzma.LZMADecompressor()
    raw = decomp.decompress(blob, max_length=PACK_MAX_UNPACKED)
    if not decomp.eof:
        if decomp.decompress(b"", max_length=1) or not decomp.eof:
            raise DatasetError("压缩包解压超过大小上限" if not decomp.needs_input else "压缩包不完整")
    pack = json.loads(raw)
    if not isinstance(pack, dict) or pack.get("format") != PACK_FORMAT or not isinstance(pack.get("files"), dict):
        raise DatasetError("压缩包格式不支持")
    out = {}
    for name, obj in pack["files"].items():
        if name.endswith("hero_augments.json"):
            obj = {h: {str(a): {"games": g, "low_sample": bool(low), "win_rate": round(w / g, 6) if g else 0.0, "wins": w}
                       for a, g, w, low in rows} for h, rows in obj.items()}
        out[name] = _dump_json(obj)
    return out


def _fetch_json(url: str, *, session: requests.Session | None = None,
                max_bytes: int = MANIFEST_MAX_BYTES):
    """拉取 latest.json / index.json：非 official:// 限制最大字节、使用拆分超时 (5, 15) 并复用连接，
    同时兼容测试对 cloud.fetch / requests.get 的 monkeypatch。"""
    if official.is_resource(url) or cloud.fetch is not _ORIG_CLOUD_FETCH:
        r = cloud.fetch(url)
        r.raise_for_status()
        content = getattr(r, "content", None)
        if isinstance(content, (bytes, bytearray)) and len(content) > max_bytes:
            raise DatasetError(f"清单超过大小上限（{max_bytes} 字节）：{url}")
        return r.json()
    if requests.get is not _ORIG_REQUESTS_GET:
        r = requests.get(url, headers=cloud.headers(), timeout=(5, 15))
        r.raise_for_status()
        content = getattr(r, "content", None)
        if isinstance(content, (bytes, bytearray)) and len(content) > max_bytes:
            raise DatasetError(f"清单超过大小上限（{max_bytes} 字节）：{url}")
        return r.json()
    sess_ctx = nullcontext(session) if session is not None else requests.Session()
    with sess_ctx as sess:
        raw = http.fetch(url, timeout=(5, 15), headers=cloud.headers(), session=sess,
                         max_bytes=max_bytes, total_timeout=30.0)
    return json.loads(raw.decode("utf-8"))


def _fetch_file(url: str, timeout: float, on_bytes, maximum: int | None = None, *, session=None) -> bytes:
    if official.is_resource(url):
        kind, name = official.split(url)
        return official.download(kind, name, cloud.sites(), on_bytes, maximum)
    kw = {"timeout": timeout, "headers": cloud.headers(), "on_bytes": on_bytes}
    if session is not None:
        kw["session"] = session
    if maximum is not None:
        kw["max_bytes"] = maximum
    return http.fetch(url, **kw)


def _fetch_file_with_retry(url: str, timeout: float, on_bytes, maximum: int | None,
                           *, session=None, retries: int = 2) -> bytes:
    """开源/HTTP 单文件下载带短重试：official:// 由官方模块自行管理重试；4xx（非 429）、协议/大小超限立即失败。"""
    if official.is_resource(url):
        return _fetch_file(url, timeout, on_bytes, maximum, session=session)
    for attempt in range(retries + 1):
        got = [0]

        def track(n):
            got[0] += n
            if on_bytes:
                on_bytes(n)

        try:
            return _fetch_file(url, timeout, track, maximum, session=session)
        except (requests.exceptions.ContentDecodingError, requests.exceptions.InvalidURL):
            if on_bytes and got[0]:
                on_bytes(-got[0])
            raise
        except requests.HTTPError as e:
            if on_bytes and got[0]:
                on_bytes(-got[0])
            status = getattr(getattr(e, "response", None), "status_code", None)
            if attempt >= retries or (status is not None and 400 <= status < 500 and status != 429):
                raise
        except http.FetchError as e:
            if on_bytes and got[0]:
                on_bytes(-got[0])
            if attempt >= retries or "大小上限" in str(e):
                raise
        except (requests.RequestException, OSError):
            if on_bytes and got[0]:
                on_bytes(-got[0])
            if attempt >= retries:
                raise
        time.sleep(0.3 * (attempt + 1))
    raise AssertionError("unreachable")


def _try_reuse_file(reuse_from: Path | None, name: str, file_info: dict) -> bytes | None:
    """若当前已下载目录中存在同名且 SHA-256（与长度）一致的文件，直接复用免重下。"""
    if reuse_from is None or not reuse_from.is_dir():
        return None
    try:
        prev = _dataset_file(reuse_from, name)
        if not prev.is_file():
            return None
        want_size = file_info.get("size")
        if type(want_size) is int and prev.stat().st_size != want_size:
            return None
        body = prev.read_bytes()
    except (OSError, DatasetError):
        return None
    if hashlib.sha256(body).hexdigest() != file_info["sha256"]:
        return None
    if "size" in file_info and file_info["size"] is not None and len(body) != file_info["size"]:
        return None
    return body


def _line_name(base: str) -> str:
    """线路名，写在「没连上」的说明里。"""
    return "官网" if official.is_resource(base) else base.split("/")[2]


def download(base_url: str, manifest: dict, dest: Path, timeout: float = 30, progress=None,
             *, session: requests.Session | None = None, reuse_from: Path | None = None) -> None:
    """按清单下载一份数据到 dest（先写到旁边的临时目录，全部校验通过才换上）。progress(已下载字节, 总字节)。
    先试官网镜像上的压缩包（约小一半），还原后按清单逐个核对 SHA-256；没有或不对就逐个文件下载。"""
    check_manifest(manifest)
    _check_bands_manifest(manifest)
    path = str(manifest.get("path") or "").strip("/")
    if not path or ".." in path:
        raise DatasetError("数据清单没有 path")
    tmp = dest.with_name(dest.name + ".new")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    total = sum(int(f.get("size") or 0) for f in manifest["files"].values())
    done = [0]

    def on_bytes(n):
        done[0] = max(0, done[0] + n)
        if progress:
            progress(done[0], total)
    files = None
    if official.is_resource(base_url):
        sess_ctx = nullcontext(None)
    elif session is not None:
        sess_ctx = nullcontext(session)
    else:
        sess_ctx = requests.Session()
    meta: dict | None = None
    heroes_all: dict | None = None
    augs_all: dict | None = None
    try:
        with sess_ctx as sess:
            try:
                files = unpack(_fetch_file(f"{base_url}/{path}.pack.xz", timeout,
                                           lambda n: progress and progress(0, 0),
                                           PACK_MAX_COMPRESSED, session=sess))
                log.info("统计数据用压缩包下载：%s", base_url)
            except Exception as e:
                log.debug("没有可用的压缩包（%s），逐个文件下载", e)
            for name, f in manifest["files"].items():
                body = files.get(name) if files else None
                digest = hashlib.sha256(body).hexdigest() if body is not None else None
                if body is None or digest != f["sha256"]:
                    if files:
                        log.info("压缩包里的 %s 对不上，改为逐个文件下载", name)
                        files = None
                    reused = _try_reuse_file(reuse_from, name, f)
                    if reused is not None:
                        body = reused
                        digest = f["sha256"]
                        on_bytes(len(body))
                    else:
                        file_size = f.get("size")
                        max_dl = min(file_size, PACK_MAX_UNPACKED) if type(file_size) is int and file_size >= 0 else PACK_MAX_UNPACKED
                        body = _fetch_file_with_retry(f"{base_url}/{path}/{name}", timeout, on_bytes, max_dl, session=sess)
                        digest = hashlib.sha256(body).hexdigest()
                if digest != f["sha256"] or ("size" in f and f["size"] is not None and len(body) != f["size"]):
                    raise DatasetError(f"{name} 校验不对（下载不完整或文件被改过）")
                if _needs_shape_check(name):
                    try:
                        parsed = json.loads(body.decode("utf-8"))
                    except (ValueError, UnicodeError):
                        parsed = None
                    _validate_file_shape(name, parsed)
                    if name == "meta.json":
                        meta = parsed
                    elif name == "heroes.json":
                        heroes_all = parsed
                    elif name == "hero_augments.json":
                        augs_all = parsed
                out = _dataset_file(tmp, name)
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(body)
        (tmp / "latest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        old = dest.with_name(dest.name + ".old")
        if dest.exists():
            shutil.rmtree(old, ignore_errors=True)
            _rename_with_retry(dest, old)
        try:
            _rename_with_retry(tmp, dest)
        except OSError:
            if not dest.exists() and old.exists():
                _rename_with_retry(old, dest)
            raise
        shutil.rmtree(old, ignore_errors=True)
        _remember_verified(dest, Dataset.from_verified(dest, "downloaded", manifest, meta, heroes_all, augs_all))
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


class PublicStore(DataStore):
    def __init__(self, root: Path, refresh_hours: float = 6.0, bundled: Path | None = None,
                 check_updates: bool = True, base_url: str | list[str] | None = None,
                 tag_hosts=None, tag_fmt: str = DATA_TAG_FMT, event_source=None, managed_official: bool = False):
        super().__init__(root, refresh_hours, managed=managed_official)
        self.bundled = Path(bundled or BUNDLED_DIR)
        self.downloaded = self.root / "public"
        self.event_dir = self.root / "public-event"  # 活动规则的数据（首次必棱彩等）
        self.event: dict | None = None               # 正在进行的活动 {mode, label}（云控）
        self.event_fallback = False                  # 有活动但还没有活动数据：先用常规
        if event_source is None:
            from .. import cloud
            event_source = cloud.event if base_url is None else (lambda: None)
        self._event_source = event_source
        self.check_updates = check_updates
        if base_url is None:
            self._dynamic_urls = True
            self._init_base_urls = self._default_base_urls()
            self.base_urls = list(self._init_base_urls)
        else:
            self._dynamic_urls = False
            urls = [base_url] if isinstance(base_url, str) else base_url
            self.base_urls = [u.rstrip("/") for u in urls]
            self._init_base_urls = list(self.base_urls)
        # 默认地址时才按 tag 试探（测试里给了地址就不去连真的 jsDelivr）
        self.tag_hosts = tuple(DATA_TAG_HOSTS if tag_hosts is None and base_url is None else (tag_hosts or ()))
        self.tag_fmt = tag_fmt
        self.data_source: str | None = None  # 上次成功取到清单的地址
        self.band: str | None = None
        self.dataset: Dataset | None = None
        self.data_updated_at: float | None = None
        self.sync_error: str | None = None
        self.sync_deferred_reason: str | None = None
        self.sync_progress: dict | None = None  # 下载统计数据时 {done, total}（字节）
        self.sync_every_s = SYNC_EVERY_S  # 多久查一次数据仓库；引擎按云控 update.data_minutes 改
        self.hold = lambda: False  # 返回 True 时（正在对局）不在后台换数据，打完再换，一局里推荐前后一致
        self.activation_guard = lambda: self._lock
        self.data_note: dict | None = None   # 后台换了新数据：{id, text}，界面在游戏外提示一次
        self.data_offer: dict | None = None  # 关了自动更新、发现有新数据：{id, text}，界面在游戏外问一次
        self._last_sync = 0.0
        self._failed_at = 0.0
        self._sync_lock = threading.Lock()
        self._views: dict = {}
        self.reload_dataset()

    @staticmethod
    def _default_base_urls() -> list[str]:
        urls = list(dict.fromkeys([u.rstrip("/") for u in cloud.mirrors("data")] + official.sources("data") + DATA_SOURCES))
        return [u.rstrip("/") for u in urls]

    def _active_base_urls(self) -> list[str]:
        """未显式指定 base_url 且外部未改写 self.base_urls 时，动态读取最新云控镜像与内置线路。"""
        if self._dynamic_urls and self.base_urls == self._init_base_urls:
            urls = self._default_base_urls()
            self._init_base_urls = list(urls)
            self.base_urls = list(urls)
            return urls
        return list(self.base_urls)

    # ---------- 数据集 ----------

    def reload_dataset(self, event=_UNSET) -> bool:
        """重新挑选数据；换了一份返回 True。有活动且有活动数据时用活动的，否则用常规的。"""
        if self.hold():
            return False
        target_event = self.event if event is _UNSET else event
        ds = load_best(_cached_folders(self.downloaded) + [(self.bundled, "bundled")])
        event_fallback = False
        if target_event:
            ev = load_best(_cached_folders(self.event_dir))
            if ev is not None and ev.mode == target_event["mode"]:
                ds = ev
            else:
                event_fallback = True
        if ds is not None and self.band and ds.bands_available():
            ds.table(self.band)  # 锁外预热当前分段表，缩短持锁时间
        with self.activation_guard():
            if self.hold():
                return False
            if event is not _UNSET:
                self.event = target_event
            self.event_fallback = event_fallback
            changed = ds is not None and (self.dataset is None or ds.revision != self.dataset.revision)
            # 内容不变但 seq 增加时，也更新已知序号，避免每次检查都重复下载。
            self.dataset = ds
            if changed or ds is None:
                self._views.clear()
            self._apply_ranks()
        return changed

    def seconds_until_data_check(self) -> float | None:
        """距下次检查统计数据的秒数；失败后按 min(sync_every_s, 600) 退避，时钟回拨立即重查。"""
        every = self.sync_every_s
        if not every or every <= 0:
            return None
        now = time.time()
        if self._failed_at:
            if now < self._failed_at:
                return 0.0
            return max(0.0, self._failed_at + min(every, 600) - now)
        if self._last_sync:
            if now < self._last_sync:
                return 0.0
            return max(0.0, self._last_sync + every - now)
        return 0.0

    def _activate_pending_data(self) -> bool:
        """下载目录不覆盖当前资料；锁外预校验，持锁仅复检 hold()+rename+指针挂载，锁外删旧备份。"""
        if self.hold():
            for dest in (self.downloaded, self.event_dir):
                pending = dest.with_name(dest.name + "-pending")
                if not pending.exists():
                    pending = pending.with_name(pending.name + ".old")
                if (pending / "latest.json").is_file():
                    self.sync_deferred_reason = "ingame"
                    break
            return False
        ready: list[tuple[Path, Path, Dataset, list[Path]]] = []
        for dest in (self.downloaded, self.event_dir):
            pending = dest.with_name(dest.name + "-pending")
            if not pending.exists():
                pending = pending.with_name(pending.name + ".old")
            if not (pending / "latest.json").is_file():
                continue
            try:
                candidate = _take_verified(pending)
                if candidate is None:
                    candidate = Dataset(pending, "downloaded")  # 锁外预校验，不完整暂存不能激活
            except (OSError, ValueError, KeyError, TypeError) as e:
                # 坏的暂存目录删掉，下次重新下载；留着的话每次都卡在这里，再也换不了数据
                log.warning("下载的统计数据不完整，删掉重下：%s", e)
                shutil.rmtree(pending, ignore_errors=True)
                continue
            folders = _cached_folders(dest)
            old_folders = _previous_folders(dest)
            if dest == self.downloaded:
                folders.append((self.bundled, "bundled"))
            current = load_best(folders)
            if current is not None and candidate.mode == current.mode and not newer_manifest(candidate.manifest, current):
                shutil.rmtree(pending, ignore_errors=True)
                continue
            if self.band and candidate.bands_available():
                candidate.table(self.band)
            ready.append((dest, pending, candidate, old_folders))
        if not ready:
            return False

        existing_event: Dataset | None = None
        if self.event and not any(dest == self.event_dir for dest, _, _, _ in ready):
            existing_event = load_best(_cached_folders(self.event_dir))
            if existing_event is not None and self.band and existing_event.bands_available():
                existing_event.table(self.band)
        existing_normal: Dataset | None = None
        if not any(dest == self.downloaded for dest, _, _, _ in ready):
            existing_normal = load_best(_cached_folders(self.downloaded) + [(self.bundled, "bundled")])
            if existing_normal is not None and self.band and existing_normal.bands_available():
                existing_normal.table(self.band)

        to_remove: list[Path] = []
        changed = False
        try:
            with self.activation_guard():
                if self.hold():
                    self.sync_deferred_reason = "ingame"
                    return False
                promoted_map: dict[Path, Dataset] = {}
                swapped: list[tuple[Path, Path, Path | None]] = []
                staged_remove: list[Path] = []
                try:
                    for dest, pending, candidate, old_folders in ready:
                        if not (pending / "latest.json").is_file():
                            continue
                        backup = dest.with_name(dest.name + f".previous-{time.time_ns()}") if dest.exists() else None
                        if backup is not None:
                            _rename_with_retry(dest, backup)
                        try:
                            _rename_with_retry(pending, dest)
                        except OSError:
                            if backup is not None:
                                _rename_with_retry(backup, dest)
                            raise
                        swapped.append((dest, pending, backup))
                        staged_remove.extend(old_folders)
                        if backup is not None:
                            staged_remove.append(backup)
                        candidate.folder = dest
                        promoted_map[dest] = candidate
                    if not promoted_map:
                        return False
                    ds = promoted_map.get(self.downloaded, existing_normal)
                    event_fallback = False
                    if self.event:
                        ev = promoted_map.get(self.event_dir, existing_event)
                        if ev is not None and ev.mode == self.event["mode"]:
                            ds = ev
                        else:
                            event_fallback = True
                    changed = ds is not None and (self.dataset is None or ds.revision != self.dataset.revision)
                    self.event_fallback = event_fallback
                    self.dataset = ds
                    if changed or ds is None:
                        self._views.clear()
                    self._apply_ranks()
                    if changed:
                        self.data_updated_at = time.time()
                        self.data_offer = None
                        self.data_note = {"id": self.dataset.revision,
                                          "text": "数据已更新：" + self._describe(self.dataset.manifest)}
                    # 仅在全部目录交换并挂载 self.dataset 成功后才安排清理旧目录
                    to_remove.extend(staged_remove)
                except BaseException:
                    for dest, pending, backup in reversed(swapped):
                        try:
                            if dest.exists() and not pending.exists():
                                _rename_with_retry(dest, pending)
                            if backup is not None and backup.exists() and not dest.exists():
                                _rename_with_retry(backup, dest)
                        except OSError:
                            pass
                    raise
        finally:
            for folder in to_remove:
                shutil.rmtree(folder, ignore_errors=True)  # 换成功了，锁外删掉旧的一份（每次更新约 3 MB）
        return changed

    def sync_data(self, force: bool = False, manual: bool = False) -> bool:
        """查数据仓库有没有更新的统计数据，有就下载并换上。下载了新数据返回 True。
        manual=True：用户点了「检查更新」或同意了更新提示，绕过自动更新开关；选人/对局中仍推迟。
        后台查时：正在对局就先不查（打完再查）；关了自动更新只看有没有新的，有就记到 data_offer 等用户点头。"""
        if self.hold():
            self.sync_deferred_reason = "ingame"
            log.debug("对局中，统计数据更新推迟到打完")
            return False
        if not self._sync_lock.acquire(blocking=False):
            self.sync_deferred_reason = "busy"
            return False
        self.sync_deferred_reason = None
        try:
            changed_pending = self._activate_pending_data()
            now = time.time()
            if not force:
                if self._failed_at:
                    if 0 <= now - self._failed_at < min(self.sync_every_s, 600):
                        return changed_pending
                elif self._last_sync and 0 <= now - self._last_sync < self.sync_every_s:
                    return changed_pending
            if not self.check_updates and not manual:
                if self._look_for_offer():
                    self._last_sync = time.time()
                    self._failed_at = 0.0
                else:
                    self._failed_at = time.time()
                return changed_pending
            event = self._event_source()
            if event != self.event:
                self.reload_dataset(event=event)
            urls = self._active_base_urls()
            errors, tried_tags = [], False
            for base in urls:  # 一个地址连不上、或下载的文件校验不过，就换下一个
                if not tried_tags and self.tag_hosts and base != urls[0]:
                    tried_tags = True  # GitHub 连不上了：先按 tag 试探 jsDelivr 上更新的数据
                    tag_base = self._probe_tag()
                    if tag_base:
                        try:
                            with requests.Session() as sess:
                                changed = self._sync_from(tag_base, session=sess)
                            self.data_source, self.sync_error = tag_base, None
                            self._last_sync = time.time()
                            self._failed_at = 0.0
                            return changed or changed_pending
                        except Exception as e:
                            errors.append(f"{tag_base.split('/')[2]}（tag）：{e}")
                sess_ctx = nullcontext(None) if official.is_resource(base) else requests.Session()
                with sess_ctx as sess:
                    try:
                        changed = self._sync_from(base, session=sess)
                    except Exception as e:
                        errors.append(f"{_line_name(base)}：{e}")
                        log.info("从 %s 检查统计数据更新失败：%s", base, e)
                        continue
                    self.data_source = base
                    event_error = None
                    if self.event:
                        try:
                            changed = self._sync_event(base, session=sess) or changed
                        except Exception as e:
                            event_error = str(e)
                            log.info("活动数据下载失败：%s", e)
                    if event_error is not None:
                        # 活动数据拉取失败时走短退避，不让常规成功写入 _last_sync 掩盖重试。
                        self._failed_at = time.time()
                        self.sync_error = f"{_line_name(base)}（活动数据）：{event_error}"[:300]
                    else:
                        self.sync_error = None
                        self._last_sync = time.time()
                        self._failed_at = 0.0
                    # 开头已经换上了暂存的新数据、远端又没有更新的：也算换了（手动检查不能说「已是最新」）
                    return changed or changed_pending
            # 都连不上很常见：用手头的数据，按退避间隔重试，不锁死 6 小时
            self._failed_at = time.time()
            self.sync_error = "；".join(errors)[:300]
            return changed_pending
        finally:
            self._sync_lock.release()

    def _probe_tag(self, steps: int = 30) -> str | None:
        """从当前数据的序号往后试 data-v<序号+1>、+2……，返回最新一份的地址；没有更新的返回 None。"""
        seq = self.dataset.seq if self.dataset else 0
        for host in self.tag_hosts:
            best, k, answered = None, seq + 1, False
            skipped_missing = False
            for _ in range(steps):
                base = self.tag_fmt.format(host=host, seq=k)
                try:
                    r = requests.get(f"{base}/latest.json", headers=cloud.headers(), timeout=15)
                except requests.RequestException:
                    break
                answered = True
                # A side dataset may consume a sequence without a normal data tag.
                # Allow one explicit missing tag, never a bad/mismatched manifest.
                if r.status_code in (404, 410) and not skipped_missing:
                    skipped_missing = True
                    k += 1
                    continue
                try:
                    ok = r.status_code == 200 and int(r.json().get("seq") or 0) == k
                except ValueError:
                    ok = False
                if not ok:
                    break
                best, k = base, k + 1
            if answered:
                return best  # 这个节点答复了（有或没有更新），不用再问别的节点
        return None

    def _newer(self, remote: dict) -> bool:
        # 活动包和常规包的 seq 各自比较，不能拿活动序号判断常规包的新旧。
        current = self.dataset
        if current is not None and current.mode != "normal":
            current = load_best(_cached_folders(self.downloaded) + [(self.bundled, "bundled")])
        return newer_manifest(remote, current)

    @staticmethod
    def _describe(remote: dict) -> str:
        """「16.20 版本，截至 10-17，3699 万局」"""
        parts = [f"{remote['patch']} 版本"] if remote.get("patch") else []
        if remote.get("snapshot_at"):
            parts.append("截至 " + str(remote["snapshot_at"])[5:10])
        m = remote.get("matches")
        m = m.get("valid") if isinstance(m, dict) else m
        if isinstance(m, int) and m > 0:
            parts.append(f"{m / 1e4:.0f} 万局" if m >= 1e4 else f"{m} 局")
        return "，".join(parts)

    def _look_for_offer(self) -> bool:
        """关了自动更新时：只读清单，看看有没有更新的数据（不下载）。至少成功检查一个源返回 True。"""
        with requests.Session() as sess:
            for base in self._active_base_urls():
                try:
                    remote = check_manifest(_fetch_json(f"{base}/latest.json", session=sess))
                except Exception as e:
                    log.info("从 %s 查看统计数据失败：%s", base, e)
                    continue
                if self._newer(remote):
                    log.info("发现新统计数据（%s），自动更新关着，等用户确认", self._describe(remote))
                    revision = hashlib.sha256(json.dumps(remote, sort_keys=True).encode("utf-8")).hexdigest()[:12]
                    self.data_offer = {"id": revision,
                                       "text": self._describe(remote)}
                return True
        return False

    def _sync_from(self, base: str, *, session: requests.Session | None = None) -> bool:
        remote = check_manifest(_fetch_json(f"{base}/latest.json", session=session))
        if not self._newer(remote):
            return False
        log.info("统计数据有更新：%s（样本截至 %s），从 %s 下载", remote.get("patch"), remote.get("snapshot_at"), base)
        self.sync_progress = {"done": 0, "total": 0}  # 界面据此显示"统计数据更新中 x / y MB"
        try:
            download(base, remote, self.downloaded.with_name(self.downloaded.name + "-pending"),
                     progress=lambda d, t: setattr(self, "sync_progress", {"done": d, "total": t}),
                     session=session, reuse_from=self.downloaded)
        finally:
            self.sync_progress = None
        return self._activate_pending_data()

    def _sync_event(self, base: str, *, session: requests.Session | None = None) -> bool:
        """活动期间：从数据仓库的 index.json 找同一规则最新的一份，下载到 public-event/。"""
        idx = _fetch_json(f"{base}/index.json", session=session)
        if not isinstance(idx, dict):
            raise DatasetError("活动索引格式无效")
        cands = [dict(d, schema_version=d.get("schema_version", idx.get("schema_version")))
                 for d in idx.get("datasets") or [] if isinstance(d, dict) and d.get("mode") == self.event["mode"]]
        if not cands:
            return False
        remote = max(cands, key=lambda d: (str(d.get("snapshot_at") or ""), str(d.get("patch") or ""),
                                          int(d.get("seq") or 0)))
        cur = load_best(_cached_folders(self.event_dir))
        if cur and cur.mode == self.event["mode"] and not newer_manifest(remote, cur):
            return False
        log.info("下载活动数据：%s %s", self.event["label"], remote.get("patch"))
        download(base, remote, self.event_dir.with_name(self.event_dir.name + "-pending"),
                 session=session, reuse_from=self.event_dir)
        return self._activate_pending_data()

    def refresh(self, force: bool = False) -> None:
        super().refresh(force)
        self.sync_data(force)

    # ---------- 分段 ----------

    def set_band(self, band: str | None) -> None:
        with self._lock:
            band = norm_band(band)
            self.band = band if band in BANDS else None
            self._apply_ranks()

    def bands_available(self) -> bool:
        return bool(self.dataset and self.dataset.bands_available())

    def effective_band(self) -> str | None:
        """实际使用的分数段：数据里没有分段时退回全体。"""
        return self.band if self.band and self.bands_available() else None

    def _apply_ranks(self) -> None:
        """英雄排名、胜率和全英雄海克斯胜率（未识别英雄时的兜底）换成当前分段的。调用方持锁。"""
        if not self.dataset:
            self.ranks = {}
            return
        heroes, hero_augs = self.dataset.table(self.effective_band())
        total = sum(h["games"] for h in heroes.values()) or 1
        order = sorted(heroes, key=lambda h: (-heroes[h]["win_rate"], int(h)))
        agg: dict[str, list[int]] = {}
        for augs in hero_augs.values():
            for aid, a in augs.items():
                s = agg.setdefault(aid, [0, 0])
                s[0] += a["games"]
                s[1] += a["wins"]
        self.ranks = {"source": "public", "patch": self.dataset.patch, "band": self.effective_band(),
                      "heroes": {hid: {"win": heroes[hid]["win_rate"], "games": heroes[hid]["games"],
                                       "pick": heroes[hid]["games"] / total, "rank": i + 1}
                                 for i, hid in enumerate(order)},
                      "augments": {aid: {"win": w / n, "games": n} for aid, (n, w) in agg.items() if n}}

    def excluded_augments(self) -> dict[str, str]:
        """数据集 meta.json 的 excluded_augments：{"1337": {"name": ..., "reason": ...}}。"""
        ex = (self.dataset.meta if self.dataset else {}).get("excluded_augments") or {}
        return {str(aid): str((v or {}).get("reason") or "") if isinstance(v, dict) else str(v or "")
                for aid, v in ex.items()} if isinstance(ex, dict) else {}

    def provisional_augments(self) -> dict[str, dict]:
        """meta.json 的 provisional_augments（scripts/pbe_overlay.py 生成的过渡数据才有）。"""
        pv = (self.dataset.meta if self.dataset else {}).get("provisional_augments") or {}
        return {str(aid): v for aid, v in pv.items() if isinstance(v, dict) and v.get("games")} if isinstance(pv, dict) else {}

    def label(self) -> str:
        if not self.dataset:
            return "暂无统计数据"
        band = self.effective_band()
        return f"统计数据·{self.dataset.patch}版本" + (f"·{BANDS[band]}" if band else "")

    # ---------- 查询（panel / recommend 用） ----------

    def band_shrink(self) -> int | None:
        """当前分段和全体综合用的 K（见 _band_shrink）；没选分段为 None。"""
        band = self.effective_band()
        return self.dataset.band_shrink(band) if band and self.dataset else None

    def win_data_all(self, hero_id: str) -> dict | None:
        """单英雄 × 海克斯胜率（全体，不管选了哪个分段）。"""
        return self.win_data(hero_id, band=None)

    def win_data(self, hero_id: str, allow_network: bool = True, band: str | None = "") -> dict | None:
        """单英雄 × 海克斯胜率（当前分段；band=None 为全体）。"""
        if not self.dataset:
            return None
        band = self.effective_band() if band == "" else band
        heroes, hero_augs = self.dataset.table(band)
        h = heroes.get(str(hero_id))
        if not h:
            return None
        return {"source": "public", "label": self.label(), "patch": self.dataset.patch,
                "sample_games": h["games"], "wins": h["wins"], "sample_win": h["win_rate"],
                "augments": {aid: {"games": a["games"], "wins": a["wins"], "win": a["win_rate"],
                                   "low_sample": a.get("low_sample", False)}
                             for aid, a in (hero_augs.get(str(hero_id)) or {}).items()},
                "band": band, "band_label": BANDS.get(band)}

    def _hero_rows(self, name: str, hero_id: str) -> tuple[list[dict], str]:
        """hero_spells / hero_items 里这个英雄的各行：[{key, games, wins, win}]，按局数从多到少。"""
        if not self.dataset:
            return [], ""
        band = self.effective_band()
        table = self.dataset.optional_table(name, band)
        rows = []
        for key, x in (table.get(str(hero_id)) or {}).items():
            if not isinstance(x, dict):
                continue
            g, w = x.get("games"), x.get("wins")
            if isinstance(g, int) and g > 0 and isinstance(w, int) and 0 <= w <= g:
                rows.append({"key": str(key), "games": g, "wins": w, "win": w / g})
        rows.sort(key=lambda r: -r["games"])
        return rows, self.label()

    def hero_spells(self, hero_id: str) -> tuple[list[dict], str]:
        """统计数据里的召唤师技能组合（hero_spells.json：英雄 → "4+32" → 局数/胜场）。没有这个文件返回 []。
        返回 ([{spells: [ID, ID], games, win, pick}], 来源说明)。"""
        rows, label = self._hero_rows("hero_spells.json", hero_id)
        total = sum(r["games"] for r in rows) or 1
        out = [{"spells": [x for x in r["key"].split("+") if x], "games": r["games"], "win": r["win"],
                "pick": r["games"] / total} for r in rows]
        return [r for r in out if len(r["spells"]) == 2], label

    def hero_items(self, hero_id: str) -> tuple[list[dict], str]:
        """统计数据里的装备（hero_items.json：英雄 → 装备 ID → 局数/胜场）。没有这个文件返回 []。"""
        rows, label = self._hero_rows("hero_items.json", hero_id)
        return [{"item": r["key"], "games": r["games"], "win": r["win"]} for r in rows], label

    def equipment_band(self) -> str | None:
        """装备推荐实际可用的分段：选了前 5% 且数据有分段时为 "high"，其余（没选、中分、娱乐）为 None。"""
        band = self.effective_band()
        return band if band in EQUIPMENT_BANDS else None

    def equipment_label(self, band_rows: bool) -> str | None:
        """装备推荐标签：没选分段不标；选了分段时，用上前 5% 的写「前 5%」，其余写「全体」。"""
        if not self.effective_band():
            return None
        return BANDS["high"] if band_rows else ALL_LABEL

    def core_builds(self, hero_id: str) -> list[dict] | None:
        """选了前 5% 时这个英雄前 5% 的核心三件（bands/high/core_builds.json）；
        没选前 5%、数据里没有分段三件套、或这个英雄前 5% 没有够格路线时返回 None，界面用官方资料包里的全体。
        门槛、排序、最多 3 条都在数据里定好，这里只校验格式、保持顺序。"""
        band = self.equipment_band()
        table = self.dataset.band_table("core_builds.json", band) if band and self.dataset else None
        raw = table.get(str(hero_id)) if table else None
        if not isinstance(raw, list):
            return None
        rows = []
        for x in raw:
            if not isinstance(x, dict) or x.get("ordered") is not True:
                continue
            items = x.get("items")
            # 先看每个 ID 是不是数字串再去重：混进 {} 之类时 set() 会抛错，整个面板出不来
            if (not isinstance(items, list) or len(items) != 3
                    or not all(isinstance(i, str) and i.isascii() and i.isdigit() and len(i) <= 6 for i in items)
                    or len(set(items)) != 3):
                continue
            g, w, pick = x.get("games"), x.get("wins"), x.get("pick")
            if not (type(g) is int and g > 0 and type(w) is int and 0 <= w <= g):
                continue
            row = {"items": list(items), "ordered": True, "games": g, "wins": w, "win": w / g}
            if type(pick) in (int, float) and 0 <= pick <= 1:
                row["pick"] = pick
            rows.append(row)
            if len(rows) == 3:
                break
        return rows or None

    def augment_items(self, hero_id: str, augment_id: str) -> dict | None:
        """按英雄、海克斯配置的装备建议；独立于普通出装统计，保持数据提供的顺序。
        选了前 5% 时先用前 5% 的；前 5% 没有够格装备就用全体。选了分段时结果带 band_label（「前 5%」或「全体」）。"""
        if not self.dataset:
            return None
        band = self.equipment_band()
        if band:
            table = self.dataset.band_table("hero_augment_items.json", band)
            hint = self._augment_items_from(table, hero_id, augment_id) if table else None
            if hint and hint["items"]:
                return {**hint, "band_label": self.equipment_label(True)}
        hint = self._augment_items_from(self.dataset.optional_table("hero_augment_items.json"), hero_id, augment_id)
        label = self.equipment_label(False)
        return {**hint, "band_label": label} if hint and label else hint

    def _augment_items_from(self, table: dict, hero_id: str, augment_id: str) -> dict | None:
        hero = table.get(str(hero_id))
        cfg = hero.get(str(augment_id)) if isinstance(hero, dict) else None
        if not isinstance(cfg, dict) or cfg.get("source") not in ("stats", "community", "manual"):
            return None
        raw = cfg.get("items")
        if not isinstance(raw, list):
            return None
        total = cfg.get("total") if type(cfg.get("total")) is int and cfg.get("total") > 0 else None
        # 基准由数据源提供（目前是该英雄基础统计），客户端不猜基准，也不做样本平滑。
        baseline = cfg.get("baseline")
        bg, bw = (baseline.get("games"), baseline.get("wins")) if isinstance(baseline, dict) else (None, None)
        baseline_valid = type(bg) is int and bg > 0 and type(bw) is int and 0 <= bw <= bg
        by_style = str(augment_id) == "3081" and cfg.get("recommendation_style") == "destiny_style_v1"
        rows, seen = [], set()
        for x in raw:
            if not isinstance(x, dict):
                continue
            iid = str(x.get("item") or "")
            if not iid.isascii() or not iid.isdigit() or len(iid) > 6:
                continue
            style = x.get("style") if by_style else None
            if by_style and style not in ("AD", "AP", "坦克", "辅助", "不拆"):
                continue
            identity = style if by_style else iid
            if identity in seen:
                continue
            meta = self.items.get(iid) or {}
            name = meta.get("name") or x.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            g, w = x.get("games"), x.get("wins")
            if (g is not None or w is not None) and not (type(g) is int and g > 0 and type(w) is int and 0 <= w <= g):
                continue
            show = cfg.get("show_winrate", True) is True and x.get("show_winrate", True) is True
            delta = None
            if (not by_style and show and g and baseline_valid and cfg.get("show_delta", True) is True
                    and g <= bg and w <= bw and g - w <= bg - bw):
                delta = (w / g - bw / bg) * 100
            denominator = x.get("style_holders") if by_style else total
            if type(denominator) is not int or denominator <= 0 or (g and g > denominator):
                denominator = None if by_style else total
            rows.append({"item": iid, "name": name[:24], "icon": meta.get("icon"),
                         "games": g, "win": w / g if show and g else None,
                         "delta": delta,
                         "pick": min(g / denominator, 1.0) if denominator and g else None,
                         "low_sample": x.get("low_sample") is True})
            if by_style:
                rows[-1]["style"] = style
            seen.add(identity)
            if len(rows) == 3:  # 发布前校验每英雄最多三行；保留数据提供的顺序
                break
        if rows:
            return {"source": cfg["source"], "items": rows,
                    "show_rate": cfg.get("show_rate", True) is True,
                    "show_sample_size": cfg.get("show_sample_size") is True,
                    "show_pick_rate": cfg.get("show_pick_rate") is True}
        note = cfg.get("note")  # 都不够格：门槛在数据里定，这里只显示写好的一句话
        return {"source": cfg["source"], "items": [], "note": note[:30]} if isinstance(note, str) and note.strip() else None

    def hero(self, hero_id: str, allow_network: bool = True) -> dict | None:
        """官方出装、加点 + 海克斯列表（有统计的在前，带出场占比；官方层级一并保留）。"""
        data = self.official_hero(hero_id, allow_network) or {}
        stats = self.win_data(hero_id)
        all_stats = self.win_data_all(hero_id) if self.effective_band() else None
        if not stats and not all_stats:
            return data or None
        official = {a["id"]: a for a in data.get("augments") or []}
        aug_meta = None

        def rarity_of(aid: str, official_row: dict):
            nonlocal aug_meta
            r = official_row.get("rarity")
            if r:
                return r
            if aug_meta is None:
                aug_meta = self.augments
            return (aug_meta.get(aid) or {}).get("rarity")

        augments = []
        seen: set[str] = set()
        if stats:
            sample_games = stats.get("sample_games") or 0
            for aid, a in stats["augments"].items():
                t = official.pop(aid, {})
                seen.add(aid)
                augments.append({**t, "id": aid, "rarity": rarity_of(aid, t),
                                 "pick": a["games"] / sample_games if sample_games else t.get("pick")})
        if all_stats:
            all_games = all_stats.get("sample_games") or 0
            for aid, a in all_stats["augments"].items():
                if aid in seen:
                    continue
                t = official.pop(aid, {})
                seen.add(aid)
                augments.append({**t, "id": aid, "rarity": rarity_of(aid, t),
                                 "pick": t.get("pick") if t.get("pick") is not None else (
                                     a["games"] / all_games if all_games else None)})
        augments += list(official.values())  # 统计里还没有的（新海克斯）：只有官方层级
        return {**data, "augments": augments}

    def status(self) -> dict:
        s = super().status()
        ds = self.dataset
        meta = ds.meta if ds else {}
        s.update(dataset=bool(ds), dataset_patch=ds.patch if ds else None,
                 dataset_snapshot=ds.snapshot_at if ds else None, dataset_origin=ds.origin if ds else None,
                 dataset_revision=ds.revision if ds else None, dataset_window=meta.get("window"),
                 dataset_matches=(meta.get("matches") or {}).get("valid") if isinstance(meta.get("matches"), dict) else meta.get("matches"),
                 dataset_collected=(meta.get("matches") or {}).get("collected") if isinstance(meta.get("matches"), dict) else None,
                 dataset_regions=meta.get("regions"),
                 dataset_label=self.label(), bands_available=self.bands_available(),
                 band=self.band, band_effective=self.effective_band(),
                 dataset_mode=ds.mode if ds else None,
                 dataset_mode_label=(ds.mode_label or ds.mode) if ds and ds.mode != "normal" else None,
                 event_label=(self.event or {}).get("label"), event_fallback=self.event_fallback,
                 data_updated_at=self.data_updated_at, sync_error=self.sync_error,
                 data_progress=self.sync_progress, data_note=self.data_note, data_offer=self.data_offer)
        return s
