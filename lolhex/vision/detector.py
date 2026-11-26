"""海克斯三选一画面的识别与低负载跟踪。

怎么判定"现在要选海克斯"：不依赖固定坐标，而是看画面里是否同时出现
≥2 个能匹配到海克斯字典的文字，且它们在同一水平线上、左右排开。

负载控制分三级：
1. 未校准：每 bootstrap_interval 秒截取画面中部，缩小后做一次"检测+识别"（单线程约 1 秒）。
   一旦完整识别到三张，就记住三个标题的位置（按窗口比例保存，换分辨率自动失效）。
2. 已校准：每 scan_interval 只截三个标题所在的一条窄带；先算缩略图指纹，
   和上次一样就直接复用结果（几乎零开销）；变了才对三个小块做"仅识别"（每块约 20ms）。
3. 已校准但识别不到：说明没在选海克斯，保持第 2 级的轻量检查。
"""

from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
from dataclasses import dataclass, field, replace
from contextlib import contextmanager
from pathlib import Path

import numpy as np

from .. import cloud
from ..config import Settings
from .matcher import NameMatcher
from .ocr import OCR, TextLine
from .window import Rect

log = logging.getLogger(__name__)

# 未校准时扫描的区域（相对窗口）：三张卡片都在屏幕中部。
BAND = (0.12, 0.10, 0.88, 0.85)  # x0, y0, x1, y1
DETECT_MAX_W = 1600               # 检测前把区域缩到这个宽度以内（4K 下约缩一半）
REC_HEIGHT = 48                   # 识别前把标题块缩放到这个高度
# 没有本机校准时先用的默认标题位置：国服 4K（16:9）实机多次校准的结果，按窗口比例。
# 游戏界面按高度缩放、水平居中，其他宽高比按这个规律换算。猜错了也没关系：
# 识别不到就照常整块扫描，扫到三张后换成本机的校准结果。
DEFAULT_BOXES = [(0.2309, 0.3869, 0.3923, 0.4335), (0.4231, 0.3869, 0.5845, 0.4335),
                 (0.6152, 0.3869, 0.7767, 0.4335)]
# 卡距约为窗口高度的 0.342（由 DEFAULT_BOXES 在 16:9 下换算，四选一实机截图同为约 0.34）
CARD_SPACING_H = (DEFAULT_BOXES[2][0] - DEFAULT_BOXES[0][0]) / 2 * 16 / 9
# 标题条连续这么多次在至少两列读到清楚、却对不上任何名字的字：多半是卡片数（三张 / 四张）和定位不符，
# 定位框正好卡在两张卡之间，只读到半截名字（1.1.7-test.1 实录：「倒倒黄」「鼓声暴」）
# 画面不动时标题条直接用缓存、不会再读：第一次读到后持续 GARBLED_HOLD_S 秒也算
GARBLED_READS = 2
GARBLED_HOLD_S = 1.0
GARBLED_CONF = 0.8
_PRICE_PUNCT = re.compile(r"[\s\-—_·•・:：,，.。|/\\]+")


def _looks_like_non_augment_ui(text: str) -> bool:
    """商店价格数字串、属性碎片选卡等明显不是海克斯半截标题的画面文字，不计入布局错位怀疑。"""
    stripped = (text or "").strip()
    if not stripped:
        return True
    compact = _PRICE_PUNCT.sub("", stripped)
    if not compact or (compact.isascii() and compact.isdigit()):
        return True
    if len(compact) >= 3 and compact.endswith("碎片"):
        return True
    return False
CARD_COUNTS = (3, 4)  # 四选一（测试服地图）：卡距、卡宽和标题高度与三选一相同，整组仍以屏幕中心对称
# 读到半截名字时先换成另一种张数的位置试读（1.2.0）；这么多秒内没认出卡就换回原来的位置
TRIAL_S = 3.0


def _band(W: int, H: int) -> tuple[int, int, int, int]:
    """整块扫描的区域（像素）。游戏界面按高度缩放并水平居中：
    16:9 保持原 BAND（0.12..0.88）；4:3 等窄屏自动向外放宽盖住四选一外侧卡；
    21:9 / 32:9 等超宽屏按高度比例对称收窄至中间卡片区，不再截取大量两侧背景并保持标题字高。"""
    half = min(0.5, max(0.38 * 16 / 9, 1.5 * CARD_SPACING_H + 0.11) * H / max(1, W))
    bx0, bx1 = 0.5 - half, 0.5 + half
    return int(bx0 * W), int(BAND[1] * H), int(bx1 * W), int(BAND[3] * H)


def _shifted_boxes(boxes, count: int) -> list[tuple[float, float, float, float]]:
    """按三选一的卡距和框宽，排出 count 张以中心对称的标题框（比例坐标）。"""
    centers = [(b[0] + b[2]) / 2 for b in boxes]
    spacing = (centers[-1] - centers[0]) / (len(boxes) - 1)
    mid = sum(centers) / len(centers)
    half = (boxes[0][2] - boxes[0][0]) / 2
    y0, y1 = boxes[0][1], boxes[0][3]
    return [(c - half, y0, c + half, y1) for c in (mid + (i - (count - 1) / 2) * spacing for i in range(count))]


def _layout_boxes(boxes, count: int) -> list[tuple[float, float, float, float]]:
    """把本机现有的标题框换成 count 张的排法：卡距、框高照旧，整组以原来的中心对称。
    窄屏四选一最外侧的卡贴着画面边缘，框宽收窄到放得下（卡心不动，和 _calibration_candidate 一样）。"""
    shifted = _shifted_boxes(boxes, count)
    centers = [(b[0] + b[2]) / 2 for b in shifted]
    spacing = (centers[-1] - centers[0]) / (count - 1)
    half = min((shifted[0][2] - shifted[0][0]) / 2, centers[0], 1 - centers[-1], spacing / 2)
    y0, y1 = shifted[0][1], shifted[0][3]
    return [(c - half, y0, c + half, y1) for c in centers]


@dataclass
class Calibration:
    """三个标题框，存为相对窗口的比例坐标 (x0, y0, x1, y1)。guess：默认位置，还没在本机确认过。"""
    boxes: list[tuple[float, float, float, float]]
    size: tuple[int, int]
    guess: bool = False

    @classmethod
    def default(cls, w: int, h: int, count: int = 3) -> "Calibration":
        k = (16 / 9) * h / max(1, w)  # 16:9 → 1；更宽的屏幕卡片往中间收
        boxes = DEFAULT_BOXES if count == 3 else _shifted_boxes(DEFAULT_BOXES, count)
        boxes = [(0.5 + (x0 - 0.5) * k, y0, 0.5 + (x1 - 0.5) * k, y1) for x0, y0, x1, y1 in boxes]
        centers = [(b[0] + b[2]) / 2 for b in boxes]
        spacing = (centers[-1] - centers[0]) / max(1, len(boxes) - 1)
        half = (boxes[0][2] - boxes[0][0]) / 2
        clamped = min(half, centers[0], 1 - centers[-1], spacing / 2)
        if clamped < half:
            y0, y1 = boxes[0][1], boxes[0][3]
            boxes = [(c - clamped, y0, c + clamped, y1) for c in centers]
        return cls(boxes, (w, h), guess=True)

    @property
    def count(self) -> int:
        return len(self.boxes)

    def pixel_boxes(self, w: int, h: int) -> list[tuple[int, int, int, int]]:
        return [(int(a * w), int(b * h), int(c * w), int(d * h)) for a, b, c, d in self.boxes]

    def valid(self) -> bool:
        """标题区域须在客户区内、从左到右且互不重叠；不要求固定间距。"""
        try:
            if (not isinstance(self.boxes, (list, tuple)) or len(self.boxes) not in CARD_COUNTS
                    or not isinstance(self.size, (list, tuple)) or len(self.size) != 2
                    or any(type(v) not in (int, float) or not math.isfinite(v) or v <= 0 for v in self.size)):
                return False
            for box in self.boxes:
                if (not isinstance(box, (list, tuple)) or len(box) != 4
                        or any(type(v) not in (int, float) or not math.isfinite(v) for v in box)):
                    return False
                a,b,c,d = box
                if not (0 <= a < c <= 1 and 0 <= b < d <= 1):
                    return False
                if int(c*self.size[0]) <= int(a*self.size[0]) or int(d*self.size[1]) <= int(b*self.size[1]):
                    return False
            return all(left[2] <= right[0] for left,right in zip(self.boxes,self.boxes[1:]))
        except (TypeError, ValueError, OverflowError):
            return False


@dataclass
class Offer:
    slots: list[str | None]
    texts: list[str]
    scores: list[float]
    boxes: list[tuple[int, int, int, int] | None]  # 屏幕坐标下的标题框
    at: float = field(default_factory=time.time)
    padded: bool = False  # boxes 是否为带上下留白的校准框；原始 OCR 字框不含留白
    source: str = "full"
    observation: int = 0  # 真实 OCR 批次；指纹缓存返回不增加。
    trace: dict | None = None  # 单调时钟诊断；不是卡片真实出现时刻，不进入 UI 状态。
    group_changed: bool = False  # 整组三选一正在换牌，暂不发布旧卡混合组
    pending_columns: tuple[bool, ...] = ()  # 旧身份留作确认基准，界面不再画该列旧分数；长度同 slots

    def __post_init__(self) -> None:
        n = len(self.slots)
        if len(self.pending_columns) != n:
            self.pending_columns = (tuple(self.pending_columns) + (False,) * n)[:n]

    def key(self) -> tuple:
        return tuple(self.slots)

    def matched(self) -> int:
        return sum(1 for s in self.slots if s)


def _resize(img: np.ndarray, scale: float) -> np.ndarray:
    if abs(scale - 1.0) < 1e-3:
        return img
    import cv2
    h, w = img.shape[:2]
    interp = cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC
    return cv2.resize(img, (max(1, int(w * scale)), max(1, int(h * scale))), interpolation=interp)


def fingerprint(img: np.ndarray) -> np.ndarray:
    import cv2
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
    return cv2.resize(g, (96, 12), interpolation=cv2.INTER_AREA).astype(np.int16)


def fp_changed(a: np.ndarray | None, b: np.ndarray) -> bool:
    """只换了一张卡时整体均值变化很小，所以看局部：任一格子明显变化就算变了。"""
    if a is None or a.shape != b.shape:
        return True
    d = np.abs(a - b)
    return float(d.max()) > 24 or float(d.mean()) > 3


class AugmentDetector:
    def __init__(self, matcher: NameMatcher, calib_path: Path | None = None, ocr: OCR | None = None,
                 rarities: dict[str, str] | None = None):
        # 识别线程写回读卡结果，和别的线程清空跟踪状态互斥；OCR 本身不在锁里
        self._track_lock = threading.RLock()
        self.matcher = matcher
        self.calib_path = calib_path
        self._ocr = ocr
        defaults = Settings()
        self.recheck_seconds = defaults.recheck_seconds
        self.pending_seconds = defaults.pending_seconds
        self.low_match_reads = defaults.low_match_reads
        self.group_confirm = defaults.group_confirm
        self.idle_ocr_guard = defaults.idle_ocr_guard
        self._idle_read_at = float("-inf")
        self.calibration: Calibration | None = None
        self._last_fp: np.ndarray | None = None
        self._last_result: Offer | None = None
        self._last_window: Rect | None = None
        self._cells: list[dict | None] = [None] * 3
        self._idle_slots: dict[int, tuple] = {}  # 按卡片张数（3 / 4）独立保存空闲条带状态槽
        self._stable: Offer | None = None
        self._pending: list[dict | None] = [None] * 3
        self._low_match_reads = 0  # 已稳定后，有限次数的新 OCR 确认；缓存空值不作新证据。
        self._garbled_reads = 0    # 连续几次标题条只读到半截名字（见 GARBLED_READS）
        self._garbled_since = 0.0  # 第一次读到半截名字的时刻
        self._group_target: list[str | None] | None = None
        self._group_counts: list[int] = [0] * 3
        self._group_since = 0.0
        self._observation = 0
        self._color_logged: set[tuple] = set()  # 记过日志的颜色冲突 (aid, 看到的颜色, 处置方式)，每种只记一次
        self._trial_from: Calibration | None = None  # 正在按另一种张数试读：试读前的定位，没认出卡时换回
        self._trial_at = 0.0
        # 卡框颜色和资料稀有度对不上时怎么办（引擎按云控 color_check 每轮设）：
        # log 只记日志、照样按名字认（1.1.3 默认）；reject 名字不是一字不差就拒绝（1.1.2 做法加 #36）；off 不看颜色
        self._color_check = "log"
        self._rarities: dict[str, str] = rarities or {}
        self.last_full_no_text = False
        self.last_full_no_row = False
        self.last_full_diag: dict | None = None
        # 这局花在认字上的次数和时间（秒），对局结束写进日志，玩家说卡的时候看
        # *_cpu 是本线程实际算了多久（单线程推理在调用线程上跑）；比 *_s（墙钟）小很多说明线程在排队等 CPU
        self.cost = {"strip": 0, "strip_s": 0.0, "strip_cpu": 0.0, "strip_ocr": 0,
                     "full": 0, "full_s": 0.0, "full_cpu": 0.0,
                     "full_lines": 0, "full_matches": 0, "strip_cache": 0,
                     "name_reject": 0, "color_reject": 0, "color_trust": 0, "pending": 0}
        # 本机确认过的三张、四张标题位置（1.2.0，存在 calibration.json 的 layouts）：张数 → 位置
        self._layouts: dict[int, Calibration] = {}
        self._alternating = False  # 这局已在三张、四张的位置之间轮流读（日志只记一次）
        self._derived: Calibration | None = None  # 轮流读时按确认过的位置推算出的那份（见 confirmed_for）
        self.calibration = self._load_calibration()
        self._cells, self._pending = [None] * self._n(), [None] * self._n()
        self._group_counts = [0] * self._n()

    def _n(self) -> int:
        """当前定位的卡片数（三选一或四选一）；各列跟踪状态都按它的长度。"""
        return self.calibration.count if self.calibration is not None else 3

    def _layout_changed(self, *, clear_idle: bool = True) -> None:
        """换成另一种卡片数：上一组卡的跟踪状态不能按列对到新布局上。"""
        n = self._n()
        self._last_fp = self._last_result = self._last_window = None
        self._cells, self._pending = [None] * n, [None] * n
        self._stable = None
        self._low_match_reads = 0
        self._garbled_reads = 0
        self._garbled_since = 0.0
        self._group_target = None
        self._group_counts = [0] * n
        if clear_idle:
            self._idle_slots.clear()

    def _fit_tracking(self) -> None:
        """各列跟踪状态的长度必须和定位的张数一样。对不上（张数刚换过）就按现在的定位从头跟踪，
        不能按列硬套（1.1.9：定位四张、待确认状态只有三列，标题条每读一次报一次错，十几秒才恢复）。"""
        n = self._n()
        if (len(self._cells) != n or len(self._pending) != n or len(self._group_counts) != n
                or (self._group_target is not None and len(self._group_target) != n)
                or (self._stable is not None and len(self._stable.slots) != n)):
            self._layout_changed()

    def _follow_count(self, count: int, W: int, H: int) -> bool:
        """整块扫描数出的张数和定位不一样，但没认全、不能校准：标题位置马上按新张数排（卡距、框大小沿用
        现有定位），标题条认全后再存。张数和位置一起换，不会出现只改了一样的状态。"""
        base = self.calibration if self.calibrated_for(W, H) else Calibration.default(W, H)
        candidate = self._layout_for(count, W, H, base)
        if candidate is None:
            return False
        self._trial_from = None
        self.calibration = candidate
        self._layout_changed()
        log.info("海克斯卡片数改为 %d 张（整块扫描没认全：位置按现有卡距排，标题条认全后再存）", count)
        return True

    def try_other_count(self, w: int, h: int) -> bool:
        """标题条读到半截名字：先按另一种张数的位置读（只多读一条窄带），不等整块扫描（慢的电脑要三四秒）。
        已经在试读、又读到半截名字时换回原来的位置，返回 False，交给整块扫描。
        云控 features.count_switch=false 退回 1.1.9：直接整块扫描。"""
        with self._track_lock:
            if self._trial_from is not None:
                self._end_trial(revert=True, why="又读到半截名字")
                return False
            if not (cloud.feature("count_switch") and cloud.feature("four_choice") and self.calibrated_for(w, h)):
                return False
            other = 4 if self._n() == 3 else 3
            candidate = self._layout_for(other, w, h, self.calibration)
            if candidate is None:
                return False
            self._trial_from, self._trial_at = self.calibration, time.monotonic()
            self.calibration = candidate
            self._layout_changed()
            self._garbled_reads = 0
            log.info("标题条读到半截名字：先按 %d 张的位置读（现为 %d 张）", other, self._trial_from.count)
            return True

    def _layout_for(self, count: int, w: int, h: int, base: Calibration) -> Calibration | None:
        """count 张的标题位置：本机这个窗口大小上认出过的那份（1.2.0），没有就按 base 的卡距排（先不存）。"""
        saved = self._layouts.get(count)
        if saved is not None and tuple(saved.size) == (w, h) and cloud.feature("layout_memory"):
            return saved
        candidate = Calibration(_layout_boxes(base.boxes, count), (w, h), guess=True)
        return candidate if candidate.valid() else None

    def alternate_count(self, w: int, h: int) -> bool:
        """这局还没认出海克斯、标题条这次没读到卡：下次按另一种张数的位置读（1.2.0）。
        四选一地图开局不用再等整块扫描（慢的电脑要好几秒），上一局四选一、这局三选一也一样。
        另一种张数本机认出过就用存的那份；没认出过（没见过四选一）按现在的卡距推算，认全后存下。
        云控 features.layout_memory=false（或 count_switch、four_choice 关了）不轮流。"""
        with self._track_lock:
            if not (cloud.feature("layout_memory") and cloud.feature("count_switch") and cloud.feature("four_choice")
                    and self._trial_from is None and self.calibrated_for(w, h)):
                return False
            cur = self.calibration
            home = self._layouts.get(cur.count)
            base = home if home is not None and tuple(home.size) == (w, h) else cur
            other = self._layout_for(4 if cur.count == 3 else 3, w, h, base)
            if other is None:
                return False
            pure_idle = (self._stable is None and not any(self._pending)
                         and self._group_target is None and self._last_result is None)
            if pure_idle:
                if (self._last_window is not None
                        and (self._last_window.width, self._last_window.height) == (w, h)
                        and len(self._cells) == cur.count):
                    self._idle_slots[cur.count] = (
                        self._last_fp, self._last_window, self._cells, self._idle_read_at,
                        self._garbled_reads, self._garbled_since,
                    )
                self.calibration = other
                slot = self._idle_slots.get(other.count)
                restored = False
                if slot is not None:
                    s_fp, s_win, s_cells, s_at, s_garbled, s_garbled_since = slot
                    if (s_win is not None and (s_win.width, s_win.height) == (w, h)
                            and isinstance(s_cells, list) and len(s_cells) == other.count):
                        self._last_fp = s_fp
                        self._last_window = s_win
                        self._cells = s_cells
                        self._idle_read_at = s_at
                        self._garbled_reads = s_garbled
                        self._garbled_since = s_garbled_since
                        self._last_result = None
                        self._stable = None
                        self._pending = [None] * other.count
                        self._low_match_reads = 0
                        self._group_target = None
                        self._group_counts = [0] * other.count
                        restored = True
                if not restored:
                    self._layout_changed(clear_idle=False)
                    self._idle_read_at = float("-inf")
            else:
                self._idle_slots.clear()
                self.calibration = other
                self._layout_changed()
                self._idle_read_at = float("-inf")
            # 按确认过的位置推算的，兜底整块扫描照确认过的间隔（不然轮流读时一半时间按默认位置的 3 秒扫）
            self._derived = other if other.guess and not base.guess else None
            if not self._alternating:
                self._alternating = True
                log.info("这局还没认出海克斯：标题条在三张、四张的位置之间轮流读%s",
                         "（四张的位置按三张的卡距推算）" if other.guess or cur.guess else "")
            return True

    def _end_trial(self, revert: bool, why: str = "") -> None:
        prior, self._trial_from = self._trial_from, None
        if not revert or prior is None:
            return
        if self.calibration is not None and tuple(prior.size) == tuple(self.calibration.size):
            tried = self._n()
            self.calibration = prior
            self._layout_changed()
            log.info("按 %d 张的位置也没认出卡（%s），换回 %d 张", tried, why, prior.count)

    def _load_calibration(self) -> Calibration | None:
        """本机存的三选一位置（calibration.json）。只有当前画面上真认出三张卡才会写这个文件，
        所以它总是本机确认过的位置；没有或坏了返回 None。"""
        if not (self.calib_path and self.calib_path.exists()):
            return None
        try:
            d = json.loads(self.calib_path.read_text(encoding="utf-8"))
            calibration = Calibration([tuple(b) for b in d["boxes"]], tuple(d["size"]))
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            log.warning("忽略损坏三选一校准：文件无法解析或尺寸、坐标类型错误")
            return None
        self._layouts = self._saved_layouts(d)
        if not calibration.valid():
            log.warning("忽略无效三选一校准：尺寸、坐标类型错误，或标题区域越界、重叠、顺序错误")
            return None
        self._layouts[calibration.count] = calibration  # boxes 是最近认出的那份
        if calibration.count == 4 and not cloud.feature("four_choice"):
            log.info("云控关了四选一：不用本机存的四选一位置，按三选一重新定位")
            return None  # 文件留着，按三选一认出后会被覆盖
        return calibration

    @staticmethod
    def _saved_layouts(d) -> dict[int, Calibration]:
        """calibration.json 的 layouts：本机认出过的各种张数的位置（1.2.0 起写；坏的那份不用）。"""
        raw = d.get("layouts") if isinstance(d, dict) else None
        out = {}
        for v in raw.values() if isinstance(raw, dict) else ():
            try:
                c = Calibration([tuple(b) for b in v["boxes"]], tuple(v["size"]))
            except (ValueError, KeyError, TypeError, OverflowError):
                continue
            if c.valid():
                out[c.count] = c
        return out

    def restore_calibration(self) -> bool:
        """丢掉内存里的位置后，换回本机存的那份（和刚启动时一样）。分辨率不同的那份不会被用上：
        calibrated_for 按尺寸比，对不上照旧先用默认位置再重新定位。"""
        with self._track_lock:
            before = self._n()
            self._trial_from = None
            self._idle_slots.clear()
            self._garbled_reads = 0
            self._garbled_since = 0.0
            self.calibration = self._load_calibration()
            if self._n() != before:
                self._layout_changed()
            return self.calibration is not None

    @property
    def ocr(self) -> OCR:
        if self._ocr is None:
            self._ocr = OCR.get()
        return self._ocr

    def clear_tracking(self) -> None:
        """离开对局时保留定位校准，丢弃上一局标题与待确认读数。还在按另一种张数试读的换回原来的位置。"""
        with self._track_lock:
            self._end_trial(revert=True, why="这局结束了")
            self._last_fp = self._last_result = self._last_window = None
            self._idle_read_at = float("-inf")
            self._idle_slots.clear()
            self._cells = [None] * self._n()
            self._stable = None
            self._pending = [None] * self._n()
            self._low_match_reads = 0
            self._garbled_reads = 0
            self._garbled_since = 0.0
            self._group_target = None
            self._group_counts = [0] * self._n()
            self._alternating = False

    @property
    def fallback_hint(self) -> bool:
        with self._track_lock:
            return bool(self._garbled_reads or any(self._pending) or self._group_target is not None
                        or any(cell and cell.get("aid") for cell in self._cells))

    @property
    def layout_suspect(self) -> bool:
        """标题条连续读到半截名字：卡片数多半和定位不符，该整块扫描重新定位了。"""
        with self._track_lock:
            return self._garbled_reads >= GARBLED_READS or (
                self._garbled_reads > 0 and time.monotonic() - self._garbled_since >= GARBLED_HOLD_S)

    def clear_layout_suspect(self) -> None:
        with self._track_lock:
            self._garbled_reads = 0
            self._garbled_since = 0.0

    def set_matcher(self, matcher: NameMatcher) -> None:
        with self._track_lock:
            self.matcher = matcher
            self._last_fp = None
            self._idle_slots.clear()
            self._cells = [None] * self._n()
            self._low_match_reads = 0
            self._group_target = None
            self._group_counts = [0] * self._n()

    @property
    def rarities(self) -> dict[str, str]:
        with self._track_lock:
            return self._rarities

    @rarities.setter
    def rarities(self, value: dict[str, str] | None) -> None:
        new_val = value or {}
        with self._track_lock:
            old_val = getattr(self, "_rarities", None)
            if old_val is not None and bool(old_val) != bool(new_val):
                self._last_fp = None
                self._cells = [None] * self._n()
                self._idle_slots.clear()
            elif old_val is not None and old_val != new_val:
                self._idle_slots.clear()
            self._rarities = new_val

    @property
    def color_check(self) -> str:
        with self._track_lock:
            return self._color_check

    @color_check.setter
    def color_check(self, value: str) -> None:
        """换了处置方式：各列缓存的结果是按旧方式判的，下一轮全部重读（和 set_matcher 一样，
        不清 _stable / _last_result，选卡中标签不闪）。"""
        with self._track_lock:
            if getattr(self, "_color_check", value) != value:
                self._last_fp = None
                self._idle_slots.clear()
                self._cells = [None] * self._n()
                self._low_match_reads = 0
            self._color_check = value

    def calibrated_for(self, w: int, h: int) -> bool:
        # 云控 features.four_choice=false（1.1.9）：手上的四选一位置也不算数，ensure_calibration 换回三选一默认位置
        with self._track_lock:
            return (self.calibration is not None and tuple(self.calibration.size) == (w, h)
                    and (self.calibration.count == 3 or cloud.feature("four_choice")))

    def confirmed_for(self, w: int, h: int) -> bool:
        with self._track_lock:
            return self.calibrated_for(w, h) and (not self.calibration.guess or self.calibration is self._derived)

    def ensure_calibration(self, w: int, h: int) -> None:
        """这个窗口大小还没校准过：先用默认位置，第一次选海克斯就能走轻量检查。"""
        with self._track_lock:
            if not self.calibrated_for(w, h):
                candidate = Calibration.default(w, h)
                if not candidate.valid():
                    return
                self._idle_read_at = float("-inf")
                self._trial_from = None
                self.calibration = candidate
                self._last_fp = None
                self._last_result = None
                self._last_window = None
                self._idle_slots.clear()
                self._cells = [None] * self._n()
                self._stable = None
                self._pending = [None] * self._n()
                self._low_match_reads = 0
                self._garbled_reads = 0
                self._garbled_since = 0.0
                self._group_target = None
                self._group_counts = [0] * self._n()

    def reset_calibration(self) -> None:
        with self._track_lock:
            self._idle_read_at = float("-inf")
            self._trial_from = None
            self.calibration = None
            self._layouts = {}
            self._last_fp = None
            self._last_result = None
            self._last_window = None
            self._idle_slots.clear()
            self._cells = [None] * self._n()
            self._stable = None
            self._pending = [None] * self._n()
            self._low_match_reads = 0
            self._garbled_reads = 0
            self._garbled_since = 0.0
            self._group_target = None
            self._group_counts = [0] * self._n()
        if self.calib_path and self.calib_path.exists():
            self.calib_path.unlink()

    def _save_calibration(self) -> None:
        if getattr(self, "_defer_calibration", False):
            self._calibration_dirty = True
            return
        self._write_calibration()

    def _write_calibration(self) -> None:
        with self._track_lock:
            if not (self.calib_path and self.calibration):
                return
            # boxes / size 是最近认出的那份（1.1.9 及以前只读这两项）；layouts 三张、四张各留一份（1.2.0）
            if not self.calibration.guess:
                self._layouts[self.calibration.count] = self.calibration
            layouts = {str(n): {"boxes": c.boxes, "size": c.size} for n, c in sorted(self._layouts.items())}
            payload = json.dumps({"boxes": self.calibration.boxes, "size": self.calibration.size, "layouts": layouts})
            calib_path = self.calib_path
        calib_path.write_text(payload, encoding="utf-8")

    @contextmanager
    def defer_calibration_writes(self):
        """扫描结果仍属当前窗口才提交定位；过时帧不能先污染磁盘。"""
        self._defer_calibration, self._calibration_dirty = True, False
        try:
            yield lambda: self._write_calibration() if self._calibration_dirty else None
        finally:
            self._defer_calibration, self._calibration_dirty = False, False

    # ---------- 1. 全区域扫描 ----------

    def full_band_rect(self, win: Rect) -> Rect:
        """整块扫描实际读取的屏幕物理矩形（BAND 区域），免去截取整屏再裁切。"""
        x0, y0, x1, y1 = _band(win.width, win.height)
        return Rect(win.left + x0, win.top + y0, max(1, x1 - x0), max(1, y1 - y0))

    def scan_full(self, frame: np.ndarray, origin: tuple[int, int] = (0, 0)) -> Offer | None:
        """frame 为整个游戏客户区。找到 ≥2 张卡返回 Offer；3 张齐全时顺便校准。"""
        self.last_full_no_text = False
        self.last_full_no_row = False
        self.last_full_diag = None
        t0, c0 = time.perf_counter(), time.thread_time()
        try:
            return self._scan_full(frame, origin)
        finally:
            self.cost["full"] += 1
            self.cost["full_s"] += time.perf_counter() - t0
            self.cost["full_cpu"] += time.thread_time() - c0

    def scan_band(self, band_frame: np.ndarray, window_size: tuple[int, int],
                  origin: tuple[int, int] = (0, 0)) -> Offer | None:
        """band_frame 为 full_band_rect(win) 截取的区域，window_size 为游戏客户区 (W, H)，
        origin 为游戏客户区左上角屏幕坐标。与 scan_full 共用核心识别与校准逻辑，不降低分辨率。"""
        # 兼容在实例上仅覆写了 scan_full 的既有测试桩
        if "scan_full" in self.__dict__:
            return self.scan_full(band_frame, origin)
        self.last_full_no_text = False
        self.last_full_no_row = False
        self.last_full_diag = None
        t0, c0 = time.perf_counter(), time.thread_time()
        try:
            W, H = int(window_size[0]), int(window_size[1])
            if W <= 0 or H <= 0 or band_frame is None or band_frame.size == 0:
                return None
            x0, y0, x1, y1 = _band(W, H)
            bh, bw = band_frame.shape[:2]
            if bh == H and bw == W and (bh != y1 - y0 or bw != x1 - x0):
                band_frame = band_frame[y0:y1, x0:x1]
            return self._scan_band(band_frame, W, H, (x0, y0), origin)
        finally:
            self.cost["full"] += 1
            self.cost["full_s"] += time.perf_counter() - t0
            self.cost["full_cpu"] += time.thread_time() - c0

    def _scan_full(self, frame: np.ndarray, origin: tuple[int, int]) -> Offer | None:
        H, W = frame.shape[:2]
        x0, y0, x1, y1 = _band(W, H)
        band = frame[y0:y1, x0:x1]
        return self._scan_band(band, W, H, (x0, y0), origin)

    def _scan_band(self, band: np.ndarray, W: int, H: int,
                   band_offset: tuple[int, int], origin: tuple[int, int]) -> Offer | None:
        x0, y0 = band_offset
        with self._track_lock:
            if not self.calibrated_for(W, H):
                self._stable = None
                self._pending = [None] * self._n()
            matcher = self.matcher
            reference = (self.calibration if self.calibrated_for(W, H) and self._n() == 3
                         else Calibration.default(W, H))
        scale = min(1.0, DETECT_MAX_W / max(1, band.shape[1]))
        image = _resize(band, scale)
        priority = getattr(self.ocr, "detect_prioritized", None)
        if not cloud.feature("title_priority"):
            priority = None  # 云控 features.title_priority=false：退回 1.1.1 的整块全部认字
        if callable(priority):
            from .title_rows import row_candidates, title_groups, title_plan
            # 提前收工只按三选一判断；四选一定位时先用默认三列，四张卡走完整认字。
            regions = [tuple((v - (x0 if j % 2 == 0 else y0)) * scale for j, v in enumerate(box))
                       for box in reference.pixel_boxes(W, H)]
            full_eligible: list[tuple[int, ...] | None] = [None]
            def accept_titles(candidates, prefix):
                mapped, anchors = [], []
                prefix_ids = {id(ln) for ln in prefix}
                for ln in candidates:
                    aid, sc = matcher.match(ln.text)
                    if aid:
                        hit = (TextLine(ln.text, ln.score, tuple(int(v/scale) + (x0 if j % 2 == 0 else y0)
                               for j, v in enumerate(ln.box))), aid, sc)
                        mapped.append(hit)
                        if id(ln) in prefix_ids:
                            anchors.append(hit)
                def strong(group):
                    return (len(group) == 3 and len({aid for _, aid, _ in group}) == 3
                            and all(ln.score >= .85 and sc >= 90 for ln, _, sc in group))
                # A complete early anchor must already win three matches. Later
                # partial rows cannot establish detector-order precedence.
                if not strong(self._pick_row(mapped, H, anchors=anchors)):
                    return False
                chosen = self._pick_row(mapped, H)
                if not strong(chosen):
                    return False
                chosen.sort(key=lambda t: t[0].cx)
                return self._calibration_candidate(chosen, W, H).valid()
            def plans(boxes):
                full_eligible[0] = row_candidates(boxes, H, scale, (x0, y0))
                return [plan for group in title_groups(boxes, regions)
                        if (plan := title_plan(boxes, group, H, scale, (x0, y0))) is not None]
            def select_rows(boxes):
                if full_eligible[0] is None:
                    full_eligible[0] = row_candidates(boxes, H, scale, (x0, y0))
                return full_eligible[0]
            if getattr(self.ocr, "supports_select", False) and cloud.feature("full_row_filter"):
                lines, stats = priority(image, plans, accept_titles, select=select_rows)
            else:
                lines, stats = priority(image, plans, accept_titles)
            self.last_full_no_text = stats["detected"] == 0
            eligible_n = len(full_eligible[0]) if full_eligible[0] is not None else stats["detected"]
            self.last_full_no_row = stats["detected"] > 0 and eligible_n == 0
            timing = getattr(self.ocr, "last_full_timing", None) or {}
            det_s = timing.get("det_s")
            rec_s = timing.get("rec_s")
            if isinstance(det_s, (int, float)) and math.isfinite(det_s):
                self.cost["full_det_s"] = self.cost.get("full_det_s", 0.0) + det_s
            if isinstance(rec_s, (int, float)) and math.isfinite(rec_s):
                self.cost["full_rec_s"] = self.cost.get("full_rec_s", 0.0) + rec_s
            self.last_full_diag = {
                "detected": stats["detected"],
                "recognized": stats["recognized"],
                "eligible": eligible_n,
                "early": bool(stats["early"]),
                "det_ms": round(det_s * 1000, 1) if isinstance(det_s, (int, float)) and math.isfinite(det_s) else None,
                "rec_ms": round(rec_s * 1000, 1) if isinstance(rec_s, (int, float)) and math.isfinite(rec_s) else None,
            }
            for key, value in (("full_detected", stats["detected"]), ("full_recognized", stats["recognized"]),
                               ("full_eligible", eligible_n), ("full_early", int(stats["early"]))):
                self.cost[key] = self.cost.get(key, 0) + value
        else:
            lines = self.ocr.detect(image)
        self.cost["full_lines"] += len(lines)
        hits: list[tuple[TextLine, str, float]] = []
        for ln in lines:
            aid, sc = matcher.match(ln.text)
            if aid:
                bx = tuple(int(v / scale) for v in ln.box)
                hits.append((TextLine(ln.text, ln.score, (bx[0] + x0, bx[1] + y0, bx[2] + x0, bx[3] + y0)), aid, sc))
        self.cost["full_matches"] += len(hits)
        group = self._pick_row(hits, H)
        self._log_repeated_names(hits, group, W, H)
        if len(group) < 2:
            return None
        if len({aid for _, aid, _ in group if aid}) < 2:
            self.cost["full_duplicate_reject"] = self.cost.get("full_duplicate_reject", 0) + 1
            now = time.monotonic()
            if now-getattr(self, "_duplicate_rejected_at", float("-inf")) >= 60:
                self._duplicate_rejected_at = now
                log.info("拒绝整块识别：匹配列=%d，但不足两个不同海克斯名", len(group))
            return None
        group.sort(key=lambda t: t[0].cx)
        count, idx = self._layout_columns(group, W, H)
        slots, texts, scores, boxes = self._assign_columns(group, W, count=count, idx=idx)
        complete = len(group) == count
        with self._track_lock:
            if complete:
                if not self._calibrate(group, W, H):
                    return None  # 不发布错误位置，也不污染已确认的校准。
                boxes = self.calibration.pixel_boxes(W, H)
            else:
                if count != self._n() and cloud.feature("count_switch"):
                    self._follow_count(count, W, H)
                # 整块扫描已找到卡片，旧条带的空缓存不能遮掉这次恢复。
                self._last_fp = self._last_result = self._last_window = None
                self._idle_slots.clear()
                self._cells = [None] * self._n()
            self._idle_slots.clear()
            self._low_match_reads = 0
            ox, oy = origin
            sboxes = [None if b is None else (b[0] + ox, b[1] + oy, b[2] + ox, b[3] + oy) for b in boxes]
            self._observation += 1
            offer = Offer(slots, texts, scores, sboxes, padded=complete,
                          source="full", observation=self._observation)
            offer = self._stabilize(offer, [True] * count)
        log.debug("海克斯OCR source=full observation=%d raw=%r matches=%r scores=%r",
                  offer.observation, texts, slots, scores)
        return offer

    def _log_repeated_names(self, hits, group, W, H) -> None:
        """诊断：选中那一行里同一个海克斯在别的横向位置也匹配到了。只记海克斯名和相对位置，限频 60 秒。"""
        if not group:
            return
        cy = group[0][0].cy
        chosen = {aid: ln.cx for ln, aid, _ in group}
        extra = [(aid, ln.cx, sc) for ln, aid, sc in hits
                 if aid in chosen and abs(ln.cy - cy) < 0.03 * H and abs(ln.cx - chosen[aid]) > 0.08 * H]
        if not extra:
            return
        self.cost["full_repeat_name"] = self.cost.get("full_repeat_name", 0) + 1
        now = time.monotonic()
        if now - getattr(self, "_repeat_logged_at", float("-inf")) >= 60:
            self._repeat_logged_at = now
            log.info("整块识别同名多处：选用=%s 另有=%s @ %dx%d",
                     " ".join(f"{aid}@{ln.cx / W:.3f}" for ln, aid, _ in sorted(group, key=lambda t: t[0].cx)),
                     " ".join(f"{aid}@{cx / W:.3f}/{sc:.0f}" for aid, cx, sc in extra), W, H)

    @staticmethod
    def _pick_row(hits, H, anchors=None):
        """同一水平线上、横向分开的匹配项；一张卡只取分数最高的一条。"""
        best: list = []
        once = cloud.feature("same_name_once")
        for ln, _, _ in (hits if anchors is None else anchors):
            row = [t for t in hits if abs(t[0].cy - ln.cy) < 0.03 * H]
            # 同一张卡上可能匹配到多行（标题 + 描述里提到别的海克斯名），按横向距离去重。
            row.sort(key=lambda t: -t[2])
            uniq: list = []
            # 三选一不会出现两张同名卡：同一个海克斯在别处又匹配到（1.1.1 日志里中框常被定在宽 0.38 处，
            # 读成左卡的名字），只留分数最高的那条，别让它挤掉真正的中卡。
            for t in row:
                if all(abs(t[0].cx - u[0].cx) > 0.08 * H and (not once or t[1] != u[1]) for u in uniq):
                    uniq.append(t)
            if len(uniq) > len(best):
                best = uniq
        if len(best) >= 4 and cloud.feature("four_choice"):
            four = sorted(best[:4], key=lambda t: t[0].cx)
            if AugmentDetector._even([t[0].cx for t in four], H):
                return four  # 四选一：四张等距排开
        return best[:3]

    @staticmethod
    def _even(centers, H) -> bool:
        """卡片等距、间距像海克斯卡（约 0.34 个窗口高度）。"""
        gaps = np.diff(sorted(centers))
        if not len(gaps):
            return False
        spacing = float(np.mean(gaps))
        return 0.2 * H <= spacing <= 0.5 * H and float(np.max(np.abs(gaps - spacing))) <= 0.15 * spacing

    @staticmethod
    def _layout_columns(group, W, H) -> tuple[int, list[int] | None]:
        """这一排是三选一还是四选一，每张在第几列。idx 为 None 表示按三选一的老办法推断。

        四选一的卡距和三选一一样，只是整组错开半张：三选一的卡心在中线和中线±1 个卡距，
        四选一在中线±0.5、±1.5 个卡距。拿不准时一律按三选一，保持原来的行为。
        云控 features.four_choice=false（1.1.8）：一律按三选一，退回 1.1.5 的认法。"""
        if not cloud.feature("four_choice"):
            return 3, None
        centers = [t[0].cx for t in group]
        if len(group) == 4:
            return 4, [0, 1, 2, 3]
        spacing = None
        if len(group) == 3 and AugmentDetector._even(centers, H):
            spacing = (centers[2] - centers[0]) / 2
        elif len(group) == 3:
            gaps = np.diff(centers)
            spacing = float(min(gaps))
            if not (0.2 * H <= spacing <= 0.5 * H) or abs(max(gaps) / spacing - 2) > 0.3:
                return 3, None
        elif len(group) == 2:
            spacing = CARD_SPACING_H * H  # 两张时卡距无法自证，用实机卡距
            k = (centers[1] - centers[0]) / spacing
            if round(k) not in (1, 2, 3) or abs(k - round(k)) > 0.2:
                return 3, None
        if not spacing:
            return 3, None
        offsets = [(c - W / 2) / spacing for c in centers]

        def fit(slots):
            cols = [min(range(len(slots)), key=lambda j: abs(u - slots[j])) for u in offsets]
            worst = max(abs(u - slots[c]) for u, c in zip(offsets, cols))
            return (cols, worst) if len(set(cols)) == len(cols) else (None, math.inf)

        three, err3 = fit([-1.0, 0.0, 1.0])
        four, err4 = fit([-1.5, -0.5, 0.5, 1.5])
        if four is not None and err4 < 0.25 and err4 < err3:
            return 4, four
        return 3, None

    @staticmethod
    def _assign_columns(group, W, count: int = 3, idx: list[int] | None = None):
        """把识别到的卡片放进各列。三选一只有两张时按左右对称推断缺的是哪张；
        四选一的列号由 _layout_columns 给出。"""
        slots: list[str | None] = [None] * count
        texts = [""] * count
        scores = [0.0] * count
        boxes: list = [None] * count
        if idx is not None:
            pass
        elif len(group) == 3:
            idx = [0, 1, 2]
        else:
            a, b = group[0][0].cx, group[1][0].cx
            mid = W / 2
            gap = b - a
            if abs((a + b) / 2 - mid) < 0.25 * gap:
                idx = [0, 2]          # 左右两张，中间缺
            elif abs(a - mid) < 0.25 * gap:
                idx = [1, 2]          # 中、右
            else:
                idx = [0, 1]          # 左、中
        for i, (ln, aid, sc) in zip(idx, group):
            slots[i], texts[i], scores[i], boxes[i] = aid, ln.text, sc, ln.box
        return slots, texts, scores, boxes

    @staticmethod
    def _calibration_candidate(group, W, H):
        centers = [t[0].cx for t in group]
        spacing = (centers[-1] - centers[0]) / (len(centers) - 1)
        th = int(np.median([t[0].h for t in group]))
        cy = float(np.median([t[0].cy for t in group]))
        # 窄屏四选一最外侧的卡贴着画面边缘：框宽一起收窄到放得下，卡心不动（标题字比框窄得多）
        edge = min(centers[0], W - centers[-1])
        half_w = min(0.42 * spacing, edge)
        half_w = max(half_w, min(0.25 * spacing, edge)) if half_w > 0 else 0.42 * spacing
        half_h = 0.9 * th
        boxes = [((c - half_w) / W, (cy - half_h) / H, (c + half_w) / W, (cy + half_h) / H) for c in centers]
        return Calibration(boxes, (W, H))

    def _calibrate(self, group, W, H) -> bool:
        candidate = self._calibration_candidate(group, W, H)
        boxes = candidate.boxes
        if not candidate.valid():
            now = time.monotonic()
            if now-getattr(self, "_geometry_rejected_at", float("-inf")) >= 60:
                self._geometry_rejected_at = now
                log.warning("拒绝三选一校准：标题区域越界、重叠或顺序错误 boxes=%s @ %dx%d", boxes, W, H)
            return False
        before = self._n()
        self._trial_from = None  # 整块扫描认全了，定位以它为准
        self.calibration = candidate
        if candidate.count != before:
            self._layout_changed()
            log.info("海克斯卡片数改为 %d 张", candidate.count)
        # 定位框变更后不能用旧条带的近似指纹命中旧坐标。
        self._last_fp = self._last_result = self._last_window = None
        self._idle_slots.clear()
        self._cells = [None] * self._n()
        self._low_match_reads = 0
        self._garbled_reads = 0
        self._garbled_since = 0.0
        self._save_calibration()
        log.info("已校准%s标题位置：%s @ %dx%d", "四选一" if candidate.count == 4 else "三选一", boxes, W, H)
        return True

    # ---------- 2. 已校准的轻量检查 ----------

    @staticmethod
    def _strip_geometry(calibration: Calibration, win: Rect, use_frame_bounds: bool):
        pb = calibration.pixel_boxes(win.width, win.height)
        x0, y0 = min(b[0] for b in pb), min(b[1] for b in pb)
        x1, y1 = max(b[2] for b in pb), max(b[3] for b in pb)
        if use_frame_bounds:
            from .cardframe import frame_strip_bounds
            bounds = frame_strip_bounds(pb, win.height)
            if bounds:
                x0 = max(0, min(x0, bounds[0]))
                y0 = max(0, min(y0, bounds[1]))
                x1 = min(win.width, max(x1, bounds[2]))
                y1 = min(win.height, max(y1, bounds[3]))
        return pb, Rect(win.left + x0, win.top + y0, x1 - x0, y1 - y0)

    def strip_rect(self, win: Rect) -> Rect | None:
        """三个标题框的外接矩形（屏幕坐标），只截这一条。"""
        with self._track_lock:
            if not self.calibrated_for(win.width, win.height):
                return None
            calibration = self.calibration
            use_frame_bounds = bool(self._rarities)
        _, region = self._strip_geometry(calibration, win, use_frame_bounds)
        return region

    IDLE_RECHECK_S = 1.0

    def _skip_idle_ocr(self, strip: np.ndarray, win: Rect, now: float) -> bool:
        """只在空闲且没有待确认卡组时省略读字；首次、超时及未知均放行。"""
        with self._track_lock:
            if (not self.idle_ocr_guard or self._last_result is not None or self._stable is not None
                    or any(self._pending) or self._group_target is not None
                    or self._last_window != win
                    or not self.confirmed_for(win.width, win.height)
                    or not self.calibration.valid()
                    or not 0 <= now - self._idle_read_at < self.IDLE_RECHECK_S):
                return False
            from .title_probe import TitleSignal, probe_titles
            pb, region = self._strip_geometry(self.calibration, win, bool(self._rarities))
            signal = probe_titles(strip, pb, (region.left - win.left, region.top - win.top))
            self.cost["idle_probe"] = self.cost.get("idle_probe", 0) + 1
            if signal is not TitleSignal.EMPTY:
                return False
            self.cost["idle_skipped"] = self.cost.get("idle_skipped", 0) + 1
            return True

    def check_strip(self, strip: np.ndarray, win: Rect) -> Offer | None:
        """strip 为 strip_rect 截图。画面没变化时直接复用上次结果。"""
        if strip is None or strip.size == 0:
            return None
        now = time.monotonic()
        with self._track_lock:
            if self._trial_from is not None and now - self._trial_at >= TRIAL_S:
                # 这条窄带是按试读的位置截的，换回后对不上，这一轮不读
                self._end_trial(revert=True, why=f"{TRIAL_S:.0f} 秒内没认出")
                return None
            self._fit_tracking()
        try:
            if self._skip_idle_ocr(strip, win, now):
                return None
        except Exception:
            # 省电路径故障不能阻断原识别；不记录图像或识别文字。
            self.cost["idle_probe_errors"] = self.cost.get("idle_probe_errors", 0) + 1
        fp = fingerprint(strip)
        col_snap = None
        with self._track_lock:
            active = self._last_result is not None
            confirming = self._stable is not None and 0 < self._low_match_reads < self.low_match_reads
            due = any(c is None for c in self._cells) or (active and any(
                now - c["at"] >= self.recheck_seconds for c in self._cells))
            no_pending = not any(self._pending)
            no_group = self._group_target is None
            same_window = self._last_window == win
            if same_window and not fp_changed(self._last_fp, fp) and not due and no_pending and not confirming and no_group:
                self.cost["strip_cache"] += 1
                log.debug("海克斯OCR source=cache observation=%d", self._observation)
                return replace(self._last_result, source="cache") if self._last_result else None
            # 卡间缝隙或边距有背景特效变化、但各列标题本身都未变化时，直接按列指纹判定走缓存，
            # 避免进入 _read_strip 空转并污染 cost["strip"] / auto_idle_ms()。
            if (same_window and self._last_fp is not None
                    and not due and no_pending and not confirming and no_group
                    and self.calibration is not None and self.calibrated_for(win.width, win.height)
                    and len(self._cells) == self.calibration.count):
                pb, region = self._strip_geometry(self.calibration, win, bool(self._rarities))
                col_snap = (self.calibration, pb, region, self._cells, list(self._cells))
        if col_snap is not None:
            calib_snap, pb, region, cells_ref, cells_snap = col_snap
            sx, sy = region.left - win.left, region.top - win.top
            sh, sw = strip.shape[:2]
            col_changed = False
            for (x0, y0, x1, y1), old in zip(pb, cells_snap):
                cy0, cy1, cx0, cx1 = y0 - sy, y1 - sy, x0 - sx, x1 - sx
                if cy0 < 0 or cx0 < 0 or cy1 > sh or cx1 > sw:
                    col_changed = True
                    break
                crop = strip[cy0:cy1, cx0:cx1]
                if crop.size == 0 or fp_changed(old["fp"], fingerprint(crop)):
                    col_changed = True
                    break
            if not col_changed:
                with self._track_lock:
                    if (self._last_window == win and self._last_fp is not None
                            and self.calibration is calib_snap and self._cells is cells_ref
                            and not any(self._pending) and self._group_target is None
                            and not (self._stable is not None and 0 < self._low_match_reads < self.low_match_reads)):
                        self._last_fp = fp
                        self.cost["strip_cache"] += 1
                        log.debug("海克斯OCR source=cache observation=%d", self._observation)
                        return replace(self._last_result, source="cache") if self._last_result else None
        t0, c0 = time.perf_counter(), time.thread_time()
        try:
            return self._read_strip(strip, win, fp)
        finally:
            self.cost["strip"] += 1
            self.cost["strip_s"] += time.perf_counter() - t0
            self.cost["strip_cpu"] += time.thread_time() - c0

    def _read_strip(self, strip: np.ndarray, win: Rect, fp: np.ndarray | None = None) -> Offer | None:
        if strip is None or strip.size == 0:
            return None
        # 一次性锁内快照全部可变状态：OCR 推理在锁外执行，循环内只读快照，提交时再持锁校验。
        with self._track_lock:
            calibration = self.calibration
            if calibration is None or not self.calibrated_for(win.width, win.height):
                return None  # 截图之后定位被清掉或换了窗口大小：这条窄带对不上，这一轮不读
            matcher = self.matcher
            color_check = self._color_check
            rarities = dict(self._rarities) if self._rarities else {}
            pb, region = self._strip_geometry(calibration, win, bool(rarities))
            sx, sy = region.left - win.left, region.top - win.top
            crops = [strip[max(0, y0 - sy):max(0, y1 - sy), max(0, x0 - sx):max(0, x1 - sx)] for x0, y0, x1, y1 in pb]
            if any(c.size == 0 or c.shape[0] < max(1, (y1 - y0) // 2) or c.shape[1] < max(1, (x1 - x0) // 2)
                   for c, (x0, y0, x1, y1) in zip(crops, pb)):
                return None  # 3↔4 并发切换或严重截断短图：不进入 fingerprint/OCR，也不污染跟踪状态
            if self._last_window != win:
                if self._last_window is not None or any(slot[1] != win for slot in self._idle_slots.values()):
                    self._idle_slots.clear()
                self._cells = [None] * len(pb)
                self._low_match_reads = 0
            cells_ref = self._cells
            cells = list(cells_ref)
            if len(cells) != len(pb):
                return None
            pending_ref = self._pending
            pending = list(pending_ref)
            if len(pending) != len(pb):
                pending = [None] * len(pb)
            stable = self._stable
            if stable is not None and len(stable.slots) != len(pb):
                stable = None
            group_target = list(self._group_target) if self._group_target is not None else None
            low_match_reads = self._low_match_reads
            has_last_result = self._last_result is not None
        frame_rarities: list[str | None] | None = None
        slots: list[str | None] = []
        texts, scores, boxes, fresh = [], [], [], []
        now = time.monotonic()
        fingerprints = [fingerprint(crop) for crop in crops]
        changed = [old is None or fp_changed(old["fp"], fp)
                   for old, fp in zip(cells, fingerprints)]
        confirming = stable is not None and 0 < low_match_reads < self.low_match_reads
        urgent = any(changed) or any(pending) or confirming or group_target is not None
        expired = [i for i, old in enumerate(cells) if old is not None
                   and has_last_result and now - old["at"] >= self.recheck_seconds]
        # 定期检查一次只读一列；先响应变化，最迟两倍周期内仍安排复查，防动画饿死其他列。
        maintenance = min(expired, key=lambda i: cells[i]["at"]) if expired else None
        if maintenance is not None and urgent and now - cells[maintenance]["at"] < 2 * self.recheck_seconds:
            maintenance = None
        for i, (x0, y0, x1, y1) in enumerate(pb):
            crop, fp = crops[i], fingerprints[i]
            old = cells[i]
            read = (old is None or changed[i] or pending[i] is not None or group_target is not None or i == maintenance
                    # 低命中批次里读到的新名字还没走确认，恢复时必须重读；
                    # 只重读空列会把它留在原始缓存中，继续发布旧卡直到定期复查。
                    or (confirming and old is not None
                        and (old["aid"] is None or old["aid"] != stable.slots[i])))
            if read:
                scale = REC_HEIGHT / max(1, crop.shape[0])
                txt, conf = self.ocr.recognize(_resize(crop, scale))
                aid, sc = matcher.match(txt)
                if not aid:
                    self.cost["name_reject"] += 1
                if aid and rarities and color_check != "off":
                    if frame_rarities is None:
                        from .cardframe import classify_card_frames
                        frame_rarities = classify_card_frames(strip, pb, strip_origin=(sx, sy), window_height=win.height)
                    seen_rarity = frame_rarities[i] if i < len(frame_rarities) else None
                    if seen_rarity and rarities.get(aid) != seen_rarity:
                        # 海克斯名字各不相同，名字已经能确定是哪张；颜色只拿来发现资料标错的稀有度（如 2078 连锁反应），
                        # 和名字读错的情况。1.1.3 起默认只记日志，云控 color_check=reject 退回按颜色拒绝
                        exact = matcher.exact(txt) == aid
                        if exact or color_check != "reject":
                            self.cost["color_trust"] += 1
                            verdict = "按名字认"
                        else:
                            self.cost["color_reject"] += 1
                            verdict = "拒绝"
                        with self._track_lock:
                            log_conflict = (aid, seen_rarity, verdict) not in self._color_logged
                            if log_conflict:
                                self._color_logged.add((aid, seen_rarity, verdict))
                        if log_conflict:
                            log.info("海克斯颜色和资料不一致：aid=%s 读到=%r 分数=%.0f 名字一字不差=%s 资料=%s 看到=%s，%s",
                                     aid, txt, sc, exact, rarities.get(aid), seen_rarity, verdict)
                        if verdict == "拒绝":
                            aid = None
                cells[i] = {"fp": fp, "at": now, "text": txt, "conf": conf, "aid": aid, "score": sc}
                self.cost["strip_ocr"] += 1
                log.debug("海克斯OCR source=strip column=%d raw=%r confidence=%.3f match=%r score=%.1f",
                          i, txt, conf, aid, sc)
            else:
                txt, aid, sc = old["text"], old["aid"], old["score"]
            fresh.append(read)
            slots.append(aid)
            texts.append(txt)
            scores.append(sc)
            boxes.append((win.left + x0, win.top + y0, win.left + x1, win.top + y1))
        # 检查和写回放在同一把锁里：clear_tracking 也拿这把锁，检查通过后不会再被清空
        with self._track_lock:
            if (self._cells is not cells_ref or self._pending is not pending_ref
                    or self.calibration is not calibration or self.matcher is not matcher):
                return None  # 读的时候布局、匹配器或跟踪状态变了：这一轮的结果作废
            self._cells = cells
            self._pending = pending
            self._last_fp = fp if fp is not None else fingerprint(strip)
            self._last_window = win
            self._idle_read_at = time.monotonic()
            if any(fresh):
                self._observation += 1
            offer = Offer(slots, texts, scores, boxes, padded=True, source="strip", observation=self._observation)
            self._mark_display_pending(offer, fresh)
            garbled = sum(1 for i, read in enumerate(fresh) if read and not slots[i]
                          and len(texts[i].strip()) >= 2 and cells[i]["conf"] >= GARBLED_CONF
                          and not _looks_like_non_augment_ui(texts[i]))
            if offer.matched() < 2 and garbled >= 2:
                self._garbled_reads += 1
                if self._garbled_reads == 1:
                    self._garbled_since = now
                if self._garbled_reads == GARBLED_READS:
                    log.info("标题条连续 %d 次只读到对不上的字 %s：卡片数可能和定位不符（现为 %d 张）",
                             GARBLED_READS, texts, len(pb))
            elif any(fresh):
                self._garbled_reads = 0
                self._garbled_since = 0.0
            if self.calibration.guess and offer.matched() == len(pb):
                self.calibration.guess = False  # 默认位置在本机对上了，存下来
                self._save_calibration()
            if offer.matched() >= 2:
                self._idle_slots.clear()
                if self._trial_from is not None:
                    self._trial_from = None
                    log.info("海克斯卡片数改为 %d 张（按试读的位置认出了卡）", len(pb))
                if self._low_match_reads:
                    log.info("三选一跟踪恢复：低命中新观察=%d 本轮重读=%s", self._low_match_reads, fresh)
                self._low_match_reads = 0
                self._last_result = self._stabilize(offer, fresh)
            else:
                self._last_result = None
                for i, read in enumerate(fresh):
                    if read:
                        pending[i] = None  # 本轮不可靠读数中断此前的“连续新观察”。
                # 暂不发布旧卡，只保留内部连续状态供短暂失败恢复。引擎仍按3次None关闭。
                # 确认期间绕过空缓存，仅重读失败列，三次None因而来自三个真实OCR批次。
                if self._stable is not None and any(fresh):
                    self._low_match_reads += 1
                    log.info("三选一跟踪待确认：低命中新观察=%d/%d 本轮重读=%s 命中=%d",
                             self._low_match_reads, self.low_match_reads, fresh, offer.matched())
                if self._stable is None or self._low_match_reads >= self.low_match_reads:
                    self._stable = None
                    self._pending = [None] * self._n()
                    self._group_target = None  # 等确认时面板关了：不带到下一次三选一
                    self._group_counts = [0] * self._n()
            return self._last_result

    @property
    def pending_columns(self) -> tuple[bool, ...]:
        with self._track_lock:
            return self._stable.pending_columns if self._stable else (False,) * self._n()

    def _mark_display_pending(self, offer: Offer, fresh: list[bool]) -> None:
        if self._stable is None:
            return
        pending = tuple(was or bool(read and new and new != old)
                        for was, read, old, new in zip(self._stable.pending_columns, fresh,
                                                      self._stable.slots, offer.slots))
        if pending != self._stable.pending_columns:
            self._stable = replace(self._stable, pending_columns=pending)

    def _stabilize(self, offer: Offer, fresh: list[bool]) -> Offer:
        """单列只采纳连续的新 OCR 观察，短暂读空不重排整组；不无限保留旧卡。"""
        if self._stable is not None and len(self._stable.slots) != len(offer.slots):
            self._stable = None  # 三选一和四选一之间切换：旧卡组的列对不上
        if len(self._pending) != len(offer.slots):
            self._pending = [None] * len(offer.slots)
        if self._stable is None:
            self._group_target = None  # 从头开始的卡组不沿用上一组的整组确认状态
            self._group_counts = [0] * len(offer.slots)
            self._stable = replace(offer, pending_columns=(False,) * len(offer.slots))
            return self._stable
        self._mark_display_pending(offer, fresh)
        # 上一轮已进入单列待确认的同名读数，这轮是确认，不是又一次换牌。
        # 连续点不同列刷新时，不能把前一列的确认和后一列的新卡合算成整组变化。
        changed = [i for i, (old, new) in enumerate(zip(self._stable.slots, offer.slots))
                   if fresh[i] and new and old != new
                   and not (self._pending[i] and self._pending[i]["aid"] == new)]
        now = time.monotonic()
        if self.group_confirm and self._group_target is None and len(changed) >= 2:
            # 整组确认接管这批读数；上一组的单列候选不能跨组充当第二次确认。
            self._pending = [None] * len(offer.slots)
            self._group_target = [None] * len(offer.slots)
            self._group_counts = [0] * len(offer.slots)
            self._group_since = now
            log.info("三选一整组换牌待确认：变化列=%s", changed)
        if self._group_target is not None:
            for i, aid in enumerate(offer.slots):
                if not fresh[i] or not aid:
                    continue
                if self._group_target[i] == aid:
                    self._group_counts[i] += 1
                else:
                    self._group_target[i] = aid
                    self._group_counts[i] = 1
            done = [aid if count >= 2 else None for aid, count in zip(self._group_target, self._group_counts)]
            if all(done) or now - self._group_since >= 2 * self.pending_seconds:
                # 超时：已确认的列正常发布；只读到一次的名字必须来自本轮新观察。
                # 不能把动画中读到一次、后来一直读空的旧名字当作当前卡片。
                accepted = [aid if count >= 2 or (fresh[i] and offer.slots[i] == aid) else None
                            for i, (aid, count) in enumerate(zip(self._group_target, self._group_counts))]
                if not all(done):
                    log.info("三选一整组换牌超时：已确认=%s 采用=%s", done, accepted)
                self._group_target = None
                self._group_counts = [0] * len(offer.slots)
                self._stable = replace(offer, slots=accepted, pending_columns=(False,) * len(offer.slots))
                return self._stable
            self._stable = replace(offer, slots=[None] * len(offer.slots), group_changed=True,
                                   pending_columns=(False,) * len(offer.slots))
            return self._stable
        accepted = list(self._stable.slots)
        display_pending = list(self._stable.pending_columns)
        for i, aid in enumerate(offer.slots):
            if not fresh[i]:
                continue
            if aid == accepted[i]:
                self._pending[i] = None
                if aid is not None:
                    display_pending[i] = False
                continue
            prior = self._pending[i]
            first = prior["first"] if prior else now
            count = prior["count"]+1 if prior and prior["aid"] == aid else 1
            if count >= 2:
                accepted[i] = aid
                self._pending[i] = None
                display_pending[i] = False
            else:
                self.cost["pending"] += 1
                self._pending[i] = {"aid": aid, "count": count, "first": first}
                if now-first >= self.pending_seconds:
                    accepted[i] = None
        stable = replace(offer, slots=accepted, pending_columns=tuple(display_pending))
        log.debug("海克斯确认 observation=%d raw_matches=%r published=%r pending=%r",
                  offer.observation, offer.slots, accepted, [p is not None for p in self._pending])
        self._stable = stable
        return stable

    def column_of(self, x: int, y: int, win: Rect) -> int | None:
        """屏幕坐标 (x, y) 落在哪张卡的竖列上；用于记录玩家点了哪张。"""
        with self._track_lock:
            if not self.calibrated_for(win.width, win.height):
                return None
            pb = self.calibration.pixel_boxes(win.width, win.height)
        spacing = (pb[-1][0] - pb[0][0]) / (len(pb) - 1)
        title_y = (pb[0][1] + pb[0][3]) / 2 + win.top
        if abs(y - title_y) > 0.35 * win.height:
            return None
        for i, b in enumerate(pb):
            cx = (b[0] + b[2]) / 2 + win.left
            if abs(x - cx) < spacing / 2:
                return i
        return None
