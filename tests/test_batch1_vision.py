"""Batch 1 视觉与识别优化专项回归测试（覆盖全部 8 项修复与边界契约）。"""

from __future__ import annotations

import ctypes
import threading
from ctypes import wintypes
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from lolhex import cloud
from lolhex.engine import augment_aliases
from lolhex.vision import cardframe, champselect, detector as det_mod, portraits, window as win_mod
from lolhex.vision.detector import AugmentDetector, Calibration, Offer, _band
from lolhex.vision.matcher import NameMatcher
from lolhex.vision.ocr import TextLine
from lolhex.vision.window import Rect


# ---------- 1. matcher.py：感叹号同名海克斯修复 ----------


def test_matcher_bang_variant_not_rejected_by_min_margin():
    """同规范化键的标点变体（罪恶快感 vs 罪恶快感！）模糊匹配时不被 min_margin 误杀，交由 _pick 按感叹号裁决。"""
    m = NameMatcher(
        {
            "1322": "罪恶快感",
            "3004": "罪恶快感！",
            "1029": "虚幻武器",
            "1": "更万用的瞄准镜",
            "2": "最万用的瞄准镜",
        },
        threshold=72.0,
        min_margin=6.0,
    )
    # 精确匹配
    assert m.match("罪恶快感")[0] == "1322"
    assert m.match("罪恶快感！")[0] == "3004"
    assert m.match("罪恶快感!")[0] == "3004"
    # 模糊匹配（1 字误读）：此前会被另一个同规范化键在 min_margin 检查中打死返回 None
    aid_bang, sc_bang = m.match("罪恶快干！")
    aid_plain, sc_plain = m.match("罪恶快干")
    assert aid_bang == "3004" and sc_bang >= 72.0
    assert aid_plain == "1322" and sc_plain >= 72.0
    assert m.match("罪恶快干!")[0] == "3004"
    # partial_ratio 前后缀噪声同样交由 _pick 裁决
    assert m.match("棱彩阶罪恶快感！")[0] == "3004"
    assert m.match("棱彩阶罪恶快感")[0] == "1322"
    # 不放松 min_margin：不同规范化键的平局仍拒绝
    assert m.match("万用的瞄准镜")[0] is None


# ---------- 2. detector.py：跨线程锁完整性 ----------


def test_detector_ocr_runs_outside_track_lock_and_discards_stale_commit(monkeypatch):
    """OCR 推理在锁外执行；期间并发修改状态不崩溃，且 calibration 替换后提交会被丢弃。"""
    names = {"1": "炽燃利息", "2": "虚幻武器", "3": "泰坦的坚决"}
    lock_acquired_in_ocr = []

    class HookOCR:
        def __init__(self):
            self.calls = 0
            self.hook = None

        def recognize(self, image):
            self.calls += 1
            if self.hook:
                self.hook(self.calls)
            return ["炽燃利息", "虚幻武器", "泰坦的坚决"][(self.calls - 1) % 3], 1.0

    ocr = HookOCR()
    det = AugmentDetector(NameMatcher(names), ocr=ocr)
    rect = Rect(0, 0, 1920, 1080)
    det.ensure_calibration(1920, 1080)
    sr = det.strip_rect(rect)
    strip = np.zeros((sr.height, sr.width, 3), np.uint8)

    # 1) 验证 OCR 回调中另一线程可立即拿到 _track_lock（证明推理不在锁内），且修改 calibration 会使本轮结果作废
    def swap_calib_on_second_col(n):
        if n == 2:
            def worker():
                acquired = det._track_lock.acquire(timeout=0.5)
                lock_acquired_in_ocr.append(acquired)
                if acquired:
                    try:
                        # 仅替换 calibration 对象，保留 _cells 引用不变，验证 calibration 身份校验生效
                        det.calibration = Calibration(list(det.calibration.boxes), det.calibration.size, guess=False)
                        det.clear_layout_suspect()
                    finally:
                        det._track_lock.release()
            t = threading.Thread(target=worker)
            t.start()
            t.join(2.0)
            assert not t.is_alive()

    ocr.hook = swap_calib_on_second_col
    assert det.check_strip(strip, rect) is None
    assert lock_acquired_in_ocr == [True]

    # 2) 验证循环内只读快照：即使 OCR 期间另一线程把 _pending/_stable 改成 4 列，本轮也不抛 IndexError
    ocr.hook = None
    assert det.check_strip(strip, rect).slots == ["1", "2", "3"]
    strip_changed = np.full((sr.height, sr.width, 3), 180, np.uint8)
    start_calls = ocr.calls

    def mutate_pending_and_stable(n):
        if n == start_calls + 1:
            with det._track_lock:
                det._pending = [None] * 4
                det._stable = Offer(["1", "2", "3", "4"], [""] * 4, [100.0] * 4, [None] * 4)
                det._cells = [None] * 4

    ocr.hook = mutate_pending_and_stable
    assert det.check_strip(strip_changed, rect) is None


def test_detector_concurrent_operations_thread_safe():
    """多线程并发调用 check_strip / strip_rect / ensure_calibration / clear_layout_suspect / set_matcher / clear_tracking 无异常。"""
    names = {"1": "炽燃利息", "2": "虚幻武器", "3": "泰坦的坚决"}

    class FastOCR:
        def recognize(self, image):
            return "炽燃利息", 0.99

        def detect(self, image):
            return []

    det = AugmentDetector(NameMatcher(names), ocr=FastOCR(), rarities={"1": "gold"})
    rect = Rect(0, 0, 1920, 1080)
    det.ensure_calibration(1920, 1080)
    sr = det.strip_rect(rect)
    strip = np.zeros((sr.height, sr.width, 3), np.uint8)
    errors = []
    stop = threading.Event()

    def reader():
        try:
            for i in range(40):
                det.ensure_calibration(1920, 1080)
                r = det.strip_rect(rect)
                if r is not None:
                    s = np.full((r.height, r.width, 3), (i * 19) % 255, np.uint8)
                    det.check_strip(s, rect)
        except Exception as e:  # noqa: BLE001
            errors.append(e)
        finally:
            stop.set()

    def mutator():
        try:
            modes = ("log", "reject", "off")
            i = 0
            while not stop.is_set():
                det.clear_layout_suspect()
                det.color_check = modes[i % 3]
                det.set_matcher(NameMatcher(names))
                if i % 5 == 0:
                    det.clear_tracking()
                i += 1
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    t1 = threading.Thread(target=reader)
    t2 = threading.Thread(target=mutator)
    t1.start()
    t2.start()
    t1.join(10.0)
    t2.join(10.0)
    assert not errors, errors


# ---------- 3. detector.py：alternate_count 独立空闲状态槽 ----------


def _setup_alternating_detector(monkeypatch, tmp_path):
    clock = [100.0]
    monkeypatch.setattr(det_mod.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(cloud, "get", lambda: cloud._merge({}))

    class BlankOCR:
        def __init__(self):
            self.calls = 0
            self.reply = ""

        def recognize(self, image):
            self.calls += 1
            return self.reply, 0.99

    ocr = BlankOCR()
    names = {"1": "炽燃利息", "2": "虚幻武器", "3": "泰坦的坚决", "4": "质变：棱彩阶"}
    det = AugmentDetector(NameMatcher(names), calib_path=tmp_path / "calibration.json", ocr=ocr)
    size = (1920, 1080)
    three = Calibration(list(Calibration.default(*size, count=3).boxes), size, guess=False)
    four = Calibration(list(Calibration.default(*size, count=4).boxes), size, guess=False)
    det.calibration = three
    det._save_calibration()
    det.calibration = four
    det._save_calibration()
    det.calibration = three
    det._layout_changed()
    win = Rect(0, 0, *size)
    return det, ocr, clock, win, three, four


def test_alternate_count_preserves_idle_cache_per_card_count(monkeypatch, tmp_path):
    """纯空闲态 3/4 张轮流切布局时，各自独立复用 strip_cache，不再每 300ms 失效重读。"""
    det, ocr, clock, win, three, four = _setup_alternating_detector(monkeypatch, tmp_path)
    sr3 = det.strip_rect(win)
    strip3 = np.full((sr3.height, sr3.width, 3), 25, np.uint8)
    assert det.check_strip(strip3, win) is None
    assert ocr.calls == 3

    assert det.alternate_count(win.width, win.height) and det.calibration is four
    assert 3 in det._idle_slots
    sr4 = det.strip_rect(win)
    strip4 = np.full((sr4.height, sr4.width, 3), 25, np.uint8)
    assert det.check_strip(strip4, win) is None
    assert ocr.calls == 7  # 3 + 4

    # 轮流切回 3、4 张，静止画面全部命中 strip_cache，0 次额外 OCR
    for _ in range(3):
        clock[0] += 0.3
        assert det.alternate_count(win.width, win.height) and det.calibration is three
        assert det.check_strip(strip3, win) is None
        clock[0] += 0.3
        assert det.alternate_count(win.width, win.height) and det.calibration is four
        assert det.check_strip(strip4, win) is None
    assert ocr.calls == 7
    assert det.cost["strip_cache"] == 6


def test_alternate_count_preserves_idle_ocr_guard_per_card_count(monkeypatch, tmp_path):
    """开启 idle_ocr_guard 后，暗背景动态下 3/4 轮流切布局可各自命中 idle_skipped 并在 1 秒后独立复查。"""
    det, ocr, clock, win, three, four = _setup_alternating_detector(monkeypatch, tmp_path)
    det.idle_ocr_guard = True
    sr3 = det.strip_rect(win)
    strip3 = np.full((sr3.height, sr3.width, 3), 20, np.uint8)
    assert det.check_strip(strip3, win) is None and ocr.calls == 3

    clock[0] += 0.3
    assert det.alternate_count(win.width, win.height) and det.calibration is four
    sr4 = det.strip_rect(win)
    strip4 = np.full((sr4.height, sr4.width, 3), 20, np.uint8)
    assert det.check_strip(strip4, win) is None and ocr.calls == 7

    # 暗背景变化但都在各自 1 秒窗口内 -> 3 张和 4 张都命中 idle_skipped
    clock[0] += 0.3  # t=100.6 (距 3 张上次读 0.6s < 1.0s)
    assert det.alternate_count(win.width, win.height) and det.calibration is three
    strip3[:] = 45
    assert det.check_strip(strip3, win) is None and ocr.calls == 7

    clock[0] += 0.3  # t=100.9 (距 4 张上次读 0.6s < 1.0s)
    assert det.alternate_count(win.width, win.height) and det.calibration is four
    strip4[:] = 45
    assert det.check_strip(strip4, win) is None and ocr.calls == 7
    assert det.cost["idle_skipped"] == 2

    # 再推进 0.3s -> t=101.2，3 张超时复查；再推进 0.3s -> t=101.5，4 张超时复查
    clock[0] += 0.3
    assert det.alternate_count(win.width, win.height) and det.calibration is three
    strip3[:] = 60
    assert det.check_strip(strip3, win) is None and ocr.calls == 10

    clock[0] += 0.3
    assert det.alternate_count(win.width, win.height) and det.calibration is four
    strip4[:] = 60
    assert det.check_strip(strip4, win) is None and ocr.calls == 14


def test_idle_slots_cleared_on_all_invalidation_events(monkeypatch, tmp_path):
    """clear_tracking / reset_calibration / restore_calibration / set_matcher / color_check / 窗口改变 / _calibrate / 认出卡均清空 _idle_slots。"""
    det, ocr, clock, win, three, four = _setup_alternating_detector(monkeypatch, tmp_path)
    sr3 = det.strip_rect(win)
    strip3 = np.full((sr3.height, sr3.width, 3), 25, np.uint8)

    def populate():
        det.calibration = three
        det._layout_changed()
        det.check_strip(strip3, win)
        det.alternate_count(win.width, win.height)
        assert 3 in det._idle_slots

    populate()
    det.clear_tracking()
    assert not det._idle_slots

    populate()
    det.set_matcher(det.matcher)
    assert not det._idle_slots

    populate()
    det.color_check = "reject"
    assert not det._idle_slots
    det.color_check = "log"

    populate()
    det.restore_calibration()
    assert not det._idle_slots

    populate()
    moved = Rect(20, 0, win.width, win.height)
    sr4 = det.strip_rect(moved)
    det.check_strip(np.full((sr4.height, sr4.width, 3), 25, np.uint8), moved)
    assert not det._idle_slots

    populate()
    det.ensure_calibration(1280, 720)
    assert not det._idle_slots

    populate()
    group = [
        (TextLine(txt, 1.0, (cx - 40, 420, cx + 40, 460)), aid, 100.0)
        for cx, aid, txt in zip((590, 960, 1330), ("1", "2", "3"), ("炽燃利息", "虚幻武器", "泰坦的坚决"))
    ]
    assert det._calibrate(group, win.width, win.height)
    assert not det._idle_slots

    # 恢复确认校准后再验证成功认出卡时清空 _idle_slots
    det.calibration = three
    det._save_calibration()
    populate()
    orig_rec = ocr.recognize
    replies = iter(["炽燃利息", "虚幻武器", "泰坦的坚决", "质变：棱彩阶"])
    ocr.recognize = lambda image: (next(replies), 0.99)
    try:
        sr4 = det.strip_rect(win)
        assert det.check_strip(np.full((sr4.height, sr4.width, 3), 25, np.uint8), win).matched() == 4
        assert not det._idle_slots
    finally:
        ocr.recognize = orig_rec

    populate()
    det.reset_calibration()
    assert not det._idle_slots


# ---------- 4. detector.py：惰性 classify_card_frames、缝隙防空转、full_band_rect / scan_band ----------


def test_classify_card_frames_is_lazy_on_idle_and_cached_per_read(monkeypatch):
    """0 命中空闲帧不调用 classify_card_frames；多列命中帧一轮只调用一次。"""
    frame_calls = []
    monkeypatch.setattr(cardframe, "classify_card_frames", lambda *a, **k: frame_calls.append(1) or ["gold"] * 3)

    class SeqOCR:
        def __init__(self):
            self.values = ["", "", "", "炽燃利息", "虚幻武器", "泰坦的坚决"]

        def recognize(self, image):
            return self.values.pop(0), 0.99

    names = {"1": "炽燃利息", "2": "虚幻武器", "3": "泰坦的坚决"}
    det = AugmentDetector(NameMatcher(names), ocr=SeqOCR(), rarities={"1": "gold", "2": "gold", "3": "gold"})
    win = Rect(0, 0, 1920, 1080)
    det.ensure_calibration(1920, 1080)
    sr = det.strip_rect(win)

    # 空闲帧 0 命中：不调用 classify_card_frames
    assert det.check_strip(np.zeros((sr.height, sr.width, 3), np.uint8), win) is None
    assert len(frame_calls) == 0

    # 3 列全命中：classify_card_frames 惰性计算且仅调用 1 次
    assert det.check_strip(np.full((sr.height, sr.width, 3), 180, np.uint8), win).slots == ["1", "2", "3"]
    assert len(frame_calls) == 1


def test_gap_motion_between_cards_hits_strip_cache_without_polluting_strip_cost(monkeypatch):
    """卡间缝隙背景特效变化不击穿缓存、不跑 OCR、且不增加 cost['strip']。"""
    class SeqOCR:
        def __init__(self):
            self.calls = 0
            self.values = ["", "", "", "炽燃利息"]

        def recognize(self, image):
            self.calls += 1
            return self.values.pop(0) if self.values else "", 0.99

    ocr = SeqOCR()
    det = AugmentDetector(NameMatcher({"1": "炽燃利息", "2": "虚幻武器", "3": "泰坦的坚决"}), ocr=ocr)
    win = Rect(0, 0, 1920, 1080)
    det.ensure_calibration(1920, 1080)
    sr = det.strip_rect(win)
    pb = det.calibration.pixel_boxes(win.width, win.height)
    sx = sr.left - win.left

    strip = np.full((sr.height, sr.width, 3), 20, np.uint8)
    assert det.check_strip(strip, win) is None
    assert ocr.calls == 3 and det.cost["strip"] == 1 and det.cost["strip_cache"] == 0

    # 只改第 0 列与第 1 列之间的缝隙像素（整条 fingerprint 明显变化，但各列标题框内部完全不变）
    gap_x0, gap_x1 = pb[0][2] - sx, pb[1][0] - sx
    assert gap_x1 - gap_x0 > 10
    strip[:, gap_x0:gap_x1] = 240
    assert det_mod.fp_changed(det._last_fp, det_mod.fingerprint(strip))

    assert det.check_strip(strip, win) is None
    assert ocr.calls == 3
    assert det.cost["strip_cache"] == 1
    assert det.cost["strip"] == 1  # 未增加，不污染 auto_idle_ms()

    # 真正改动第 0 列标题内部 -> 立即穿透缓存并重读第 0 列
    strip[:, pb[0][0] - sx:pb[0][2] - sx] = 220
    det.check_strip(strip, win)
    assert ocr.calls == 4 and det.cost["strip"] == 2


def test_full_band_rect_and_scan_band_match_scan_full():
    """full_band_rect 节省约 43% 面积；scan_band 与 scan_full 输入 OCR 分辨率、识别结果与校准完全一致。"""
    W, H = 1920, 1080
    win = Rect(120, 80, W, H)
    names = {"1": "炽燃利息", "2": "虚幻武器", "3": "泰坦的坚决"}

    x0, y0, x1, y1 = _band(W, H)
    scale = min(1.0, det_mod.DETECT_MAX_W / max(1, x1 - x0))
    lines = [
        TextLine(txt, 0.99, tuple(int(v * scale) for v in (cx - 40 - x0, 430 - y0, cx + 40 - x0, 460 - y0)))
        for cx, txt in zip((590, 960, 1330), ("炽燃利息", "虚幻武器", "泰坦的坚决"))
    ]

    class CaptureOCR:
        def __init__(self):
            self.seen_imgs = []

        def detect(self, image):
            self.seen_imgs.append(image.copy())
            return list(lines)

    ocr_full, ocr_band = CaptureOCR(), CaptureOCR()
    det_full = AugmentDetector(NameMatcher(names), ocr=ocr_full)
    det_band = AugmentDetector(NameMatcher(names), ocr=ocr_band)

    br = det_band.full_band_rect(win)
    assert br == Rect(win.left + x0, win.top + y0, x1 - x0, y1 - y0)
    area_ratio = (br.width * br.height) / (W * H)
    assert 0.55 < area_ratio < 0.59  # 省约 43% 截屏面积

    # 窄屏 4:3 自动放宽覆盖四选一外侧卡
    narrow_br = det_band.full_band_rect(Rect(0, 0, 1440, 1080))
    assert narrow_br.left < int(0.12 * 1440) and narrow_br.right > int(0.88 * 1440)

    rng = np.random.default_rng(7)
    full_frame = rng.integers(0, 256, (H, W, 3), dtype=np.uint8)
    band_frame = full_frame[y0:y1, x0:x1].copy()

    offer_full = det_full.scan_full(full_frame, (win.left, win.top))
    offer_band = det_band.scan_band(band_frame, (W, H), (win.left, win.top))
    assert offer_full is not None and offer_band is not None
    assert offer_full.slots == offer_band.slots == ["1", "2", "3"]
    assert offer_full.boxes == offer_band.boxes
    assert det_full.calibration.boxes == det_band.calibration.boxes
    assert ocr_full.seen_imgs[0].shape == ocr_band.seen_imgs[0].shape
    assert np.array_equal(ocr_full.seen_imgs[0], ocr_band.seen_imgs[0])


# ---------- 5. detector.py：三处窄屏与宽框几何越界修复 ----------


def test_narrow_screen_default_calibration_and_ensure_calibration_guard():
    """窄屏默认四选一夹紧至 [0, 1] 合法；极窄屏无效时不赋给 self.calibration。"""
    for size in ((1280, 1024), (1440, 1080)):
        c4 = Calibration.default(*size, count=4)
        assert c4.valid()
        assert all(0 <= a < c <= 1 for a, _, c, _ in c4.boxes)

    # 极窄竖屏无法容纳 3 张卡 -> ensure_calibration 不污染 self.calibration
    assert not Calibration.default(300, 1080).valid()
    det = AugmentDetector(NameMatcher({"1": "炽燃利息"}))
    det.ensure_calibration(300, 1080)
    assert det.calibration is None


def test_calibration_candidate_clamps_lower_bound_to_screen_edge():
    """窄屏四张卡最外侧距边缘小于 0.25*spacing 但仍在画面内时，不被下限拉越界拒收。"""
    W, H = 1200, 1080
    # centers = [75, 425, 775, 1125] -> spacing = 350, 0.25*spacing = 87.5 > edge=75
    centers = [75, 425, 775, 1125]
    group = [
        (TextLine(f"卡{i}", 1.0, (cx - 30, 420, cx + 30, 450)), str(i), 100.0)
        for i, cx in enumerate(centers)
    ]
    cand = AugmentDetector._calibration_candidate(group, W, H)
    assert cand.valid()
    assert all(0.0 <= a < c <= 1.0 for a, _, c, _ in cand.boxes)

    # 卡心本身已经越出屏幕外（非法）：照常拒收
    bad_group = [
        (TextLine(f"卡{i}", 1.0, (cx - 30, 420, cx + 30, 450)), str(i), 100.0)
        for i, cx in enumerate([-10, 400, 810, 1220])
    ]
    assert not AugmentDetector._calibration_candidate(bad_group, W, H).valid()


def test_strip_rect_unions_frame_strip_bounds_for_wide_boxes():
    """标题框比 frame_strip_bounds 更宽时取并集，消除负索引空切片。"""
    W, H = 1920, 1080
    win = Rect(0, 0, W, H)
    # 间距 spacing=370px，0.42*spacing + radius ≈ 155 + 22 = 177px；令每列半宽=184px（合法不重叠但比 frame_strip_bounds 更宽）
    centers = [590, 960, 1330]
    half = 184
    boxes = [((c - half) / W, 0.39, (c + half) / W, 0.44) for c in centers]
    calib = Calibration(boxes, (W, H), guess=False)
    assert calib.valid()

    seen_shapes = []

    class ShapeOCR:
        def __init__(self):
            self.vals = ["炽燃利息", "虚幻武器", "泰坦的坚决"]

        def recognize(self, image):
            seen_shapes.append(image.shape)
            return self.vals.pop(0), 0.99

    names = {"1": "炽燃利息", "2": "虚幻武器", "3": "泰坦的坚决"}
    det = AugmentDetector(NameMatcher(names), ocr=ShapeOCR(), rarities={"1": "gold", "2": "gold", "3": "gold"})
    det.calibration = calib
    pb = calib.pixel_boxes(W, H)
    bounds = cardframe.frame_strip_bounds(pb, H)
    assert bounds is not None and bounds[0] > pb[0][0] and bounds[2] < pb[-1][2]

    sr = det.strip_rect(win)
    assert sr is not None
    assert sr.left <= pb[0][0] and sr.right >= pb[-1][2]
    strip = np.zeros((sr.height, sr.width, 3), np.uint8)
    offer = det.check_strip(strip, win)
    assert offer is not None and offer.slots == ["1", "2", "3"]
    assert all(h > 0 and w > 0 for h, w, *_ in seen_shapes)


# ---------- 6. champselect.py & portraits.py：有限退避与释放常驻 PNG ----------


def test_memo_idle_miss_backoff_and_reset_on_change(monkeypatch):
    """静止画面连续未命中 3 次后进入短暂冷却，冷却期满复查；画面变化立刻重置重试。"""
    clock = [50.0]
    monkeypatch.setattr(champselect.time, "monotonic", lambda: clock[0])
    memo = champselect.Memo(miss_retries=3, miss_cooldown=3.0)
    calls = []
    out = [None]

    def fn(crop):
        calls.append(clock[0])
        return out[0]

    a = np.full((40, 40, 3), 100, np.uint8)
    # 第 1、2、3 次均未命中
    assert memo("k", a, fn, bool) is None
    assert memo("k", a.copy(), fn, bool) is None
    assert memo("k", a.copy(), fn, bool) is None
    assert len(calls) == 3

    # 冷却期内（< 3.0s）：跳过 fn，直接返回缓存未命中
    clock[0] += 1.0
    assert memo("k", a.copy(), fn, bool) is None
    clock[0] += 1.5
    assert memo("k", a.copy(), fn, bool) is None
    assert len(calls) == 3

    # 冷却到期（>= 3.0s）：自动复查
    clock[0] += 0.6
    assert memo("k", a.copy(), fn, bool) is None
    assert len(calls) == 4

    # 再次处于冷却期内，但画面发生变化（not same）-> 立即重置计数并重试，命中后正常缓存
    clock[0] += 0.5
    b = np.full((40, 40, 3), 180, np.uint8)
    out[0] = "268"
    assert memo("k", b, fn, bool) == "268"
    assert len(calls) == 5
    assert memo("k", b.copy(), fn, bool) == "268"  # 第 2 次静止确认
    assert memo("k", b.copy(), fn, bool) == "268"  # 第 3 次复用缓存
    assert len(calls) == 6


def test_champselect_read_recovers_from_fade_or_hover_with_backoff(monkeypatch):
    """champselect.read() 使用 keep=lambda m: m.sure 配合有限冷却，头像淡入/悬停后不会永久锁死为 None。"""
    clock = [10.0]
    monkeypatch.setattr(champselect.time, "monotonic", lambda: clock[0])

    frame = np.full((900, 1600, 3), 25, np.uint8)
    monkeypatch.setattr(champselect, "LAYOUT", {"bench": [(500 / 1600, 20 / 900, 556 / 1600, 76 / 900)], "team": []})

    seq = iter([
        portraits.Match(None, 0.2, 0.1),
        portraits.Match(None, 0.3, 0.1),
        portraits.Match(None, 0.4, 0.1),
        portraits.Match("157", 0.92, 0.4),
    ])
    calls = []

    class FakeBank:
        def classify(self, crop):
            calls.append(1)
            return next(seq)

    memo = champselect.Memo(miss_retries=3, miss_cooldown=3.0)
    # 连续 3 次未命中进入冷却
    for _ in range(3):
        assert champselect.read(frame, FakeBank(), memo=memo)["bench"] == []
    assert len(calls) == 3

    # 冷却期内不重复调用 bank.classify
    clock[0] += 1.0
    assert champselect.read(frame, FakeBank(), memo=memo)["bench"] == []
    assert len(calls) == 3

    # 冷却到期后复查并成功认出（未被永久锁死为 None）
    clock[0] += 2.5
    got = champselect.read(frame, FakeBank(), memo=memo)
    assert [s["hero_id"] for s in got["bench"]] == ["157"]
    assert len(calls) == 4


def test_portraits_from_dir_releases_bundled_png_cache_and_keeps_keys(tmp_path, monkeypatch):
    """IconBank.from_dir 建库后释放全局 _hero_icons 大字节字典，ensure_icons 靠轻键集合继续工作，hero_icons() 可按需重载。"""
    from lolhex.data import http

    monkeypatch.setattr(http, "get", lambda *a, **k: pytest.fail("内置里有的头像不应下载"))
    aliases = sorted(portraits.hero_icons())
    assert portraits._hero_icons is not None
    heroes = {str(i): {"alias": a, "icon": f"https://example.invalid/{a}.png"} for i, a in enumerate(aliases[:5])}

    bank = portraits.IconBank.from_dir(tmp_path, heroes)
    assert len(bank) == 5
    # 建库后已释放常驻 PNG 原始字节字典，但保留键集合
    assert portraits._hero_icons is None
    assert portraits._hero_icon_keys is not None and aliases[0] in portraits._hero_icon_keys

    # ensure_icons 利用 _hero_icon_keys 跳过下载，且不会把大字节字典重新读回内存
    assert portraits.ensure_icons(tmp_path, heroes) == 0
    assert portraits._hero_icons is None

    # 显式调用 hero_icons() 可正常按需重载
    reloaded = portraits.hero_icons()
    assert len(reloaded) == len(aliases)


# ---------- 7. window.py：64 位 HWND 签名与 ClientToScreen 校验 ----------


def test_client_rect_checks_client_to_screen_return_value(monkeypatch):
    """ClientToScreen 返回 0 时 client_rect 返回 None；成功时返回对应物理矩形。"""
    state = {"ok": 0}

    def get_client_rect(_hwnd, rect_ref):
        r = rect_ref._obj
        r.left, r.top, r.right, r.bottom = 0, 0, 1920, 1080
        return 1

    def client_to_screen(_hwnd, pt_ref):
        if not state["ok"]:
            return 0
        p = pt_ref._obj
        p.x, p.y = 100, 50
        return 1

    user32 = SimpleNamespace(
        IsIconic=lambda h: 0,
        IsWindowVisible=lambda h: 1,
        GetClientRect=get_client_rect,
        ClientToScreen=client_to_screen,
    )
    monkeypatch.setattr(win_mod, "IS_WINDOWS", True)
    monkeypatch.setattr(win_mod, "ctypes", SimpleNamespace(windll=SimpleNamespace(user32=user32), byref=ctypes.byref))

    assert win_mod.client_rect(12345) is None
    state["ok"] = 1
    assert win_mod.client_rect(12345) == Rect(100, 50, 1920, 1080)


def test_window_64bit_hwnd_signatures_and_mock_compatibility(monkeypatch):
    """兼容 SimpleNamespace mock 且支持 64 位大 HWND；Windows 真实 WinDLL 正确配置 64 位签名。"""
    big_hwnd = 0x00000001_80001234
    user32_mock = SimpleNamespace(
        FindWindowW=lambda cls, title: big_hwnd,
        GetForegroundWindow=lambda: big_hwnd,
        IsIconic=lambda h: 0,
    )
    monkeypatch.setattr(win_mod, "IS_WINDOWS", True)
    monkeypatch.setattr(win_mod, "ctypes", SimpleNamespace(windll=SimpleNamespace(user32=user32_mock)))
    monkeypatch.setattr(win_mod, "_companions", set())
    monkeypatch.setattr(win_mod, "_last_other", 0)

    assert win_mod.find_game_window() == big_hwnd
    assert win_mod.foreground_window() == big_hwnd
    assert win_mod.is_foreground(big_hwnd)
    # 确认没有给 SimpleNamespace 的 mock 函数篡改属性
    assert not hasattr(user32_mock.FindWindowW, "restype")
    assert not hasattr(user32_mock.GetForegroundWindow, "restype")

    # 恢复真实 ctypes 后，在 Windows 上验证真实 WinDLL 的 64 位签名配置
    monkeypatch.undo()
    if win_mod.IS_WINDOWS:
        u = ctypes.windll.user32
        assert u.FindWindowW.restype is wintypes.HWND
        assert u.GetForegroundWindow.restype is wintypes.HWND
        assert u.ClientToScreen.restype is wintypes.BOOL
        assert u.IsIconic.argtypes == (wintypes.HWND,)


# ---------- 8. augment_aliases.json：实战错字补强 ----------


def test_wengweng_monster_alias_matches_3058():
    """3058 嗡嗡怪兽的实战错字「喻喻怪兽」已收入别名并精确命中。"""
    aliases = augment_aliases()
    assert "喻喻怪兽" in aliases.get("3058", [])
    matcher = NameMatcher({"3058": ["嗡嗡怪兽", *aliases["3058"]]}, threshold=72.0, min_margin=6.0)
    assert matcher.match("喻喻怪兽") == ("3058", 100.0)
    assert matcher.match("嗡嗡怪兽") == ("3058", 100.0)


# ---------- 9. 视觉全量审计 P0 / P1 / P2 回归测试 ----------


def test_read_strip_size_mismatch_does_not_crash_with_cv2_error():
    """3→4 布局并发切换导致窄 strip 落入 4 张区域时，安全返回 None，绝不抛 cv2.error 或污染指纹。"""
    names = {"1": "炽燃利息", "2": "虚幻武器", "3": "泰坦的坚决", "4": "质变：棱彩阶"}

    class CountingOCR:
        calls = 0

        def recognize(self, image):
            self.calls += 1
            return "炽燃利息", 0.99

    win = Rect(0, 0, 1920, 1080)
    for rarities in (None, {"1": "gold", "2": "gold", "3": "gold", "4": "prismatic"}):
        ocr = CountingOCR()
        det = AugmentDetector(NameMatcher(names), ocr=ocr, rarities=rarities)
        det.calibration = Calibration.default(1920, 1080, count=3)
        det._layout_changed()
        sr3 = det.strip_rect(win)
        strip3 = np.full((sr3.height, sr3.width, 3), 40, np.uint8)

        # 截完 3 张 strip 后并发切到 4 张布局：第 4 列越界不能触发 cv2.error: !_src.empty()
        det.calibration = Calibration.default(1920, 1080, count=4)
        det._layout_changed()
        assert det.check_strip(strip3, win) is None
        assert ocr.calls == 0
        assert det._last_fp is None
        assert det._last_window is None
        assert det._idle_read_at == float("-inf")

        # 严重截断短图（某列宽/高不足目标框一半）与空图防御：均安全返回 None，不触发 OCR 或污染状态
        sr4 = det.strip_rect(win)
        short_h = np.full((max(1, sr4.height // 3), sr4.width, 3), 40, np.uint8)
        short_w = np.full((sr4.height, max(1, sr4.width - 260), 3), 40, np.uint8)
        assert det.check_strip(short_h, win) is None
        assert det.check_strip(short_w, win) is None
        assert det.check_strip(np.zeros((0, 0, 3), np.uint8), win) is None
        assert ocr.calls == 0
        assert det._last_fp is None
        assert det._last_window is None
        assert det._idle_read_at == float("-inf")


def test_stale_strip_commit_does_not_pollute_fingerprint_or_idle_read_at(monkeypatch):
    """_read_strip 因并发替换 calibration 或 set_matcher 作废时，不写脏 _last_fp / _last_window / _idle_read_at。"""
    clock = [100.0]
    monkeypatch.setattr(det_mod.time, "monotonic", lambda: clock[0])
    names = {"1": "炽燃利息", "2": "虚幻武器", "3": "泰坦的坚决"}

    class HookOCR:
        def __init__(self):
            self.calls = 0
            self.reply = ["炽燃利息", "虚幻武器", "泰坦的坚决"]
            self.hook = None

        def recognize(self, image):
            self.calls += 1
            if self.hook:
                self.hook(self.calls)
            return self.reply[(self.calls - 1) % len(self.reply)], 0.99

    ocr = HookOCR()
    det = AugmentDetector(NameMatcher(names), ocr=ocr)
    win = Rect(0, 0, 1920, 1080)
    det.calibration = Calibration.default(1920, 1080, count=3)
    det.calibration.guess = False
    det._layout_changed()
    sr = det.strip_rect(win)

    # 1) 先正常读一帧，建立合法 _last_fp 与 _idle_read_at=100.0
    strip1 = np.full((sr.height, sr.width, 3), 20, np.uint8)
    assert det.check_strip(strip1, win).slots == ["1", "2", "3"]
    fp1 = det._last_fp.copy()
    assert det._idle_read_at == 100.0

    # 2) 帧变化为 strip2，但 OCR 期间并发替换 calibration（保留 _cells 引用）：
    #    本轮提交作废，绝不能把 _last_fp 污染为 fp2 或推进 _idle_read_at
    clock[0] = 105.0
    strip2 = np.full((sr.height, sr.width, 3), 200, np.uint8)
    assert det_mod.fp_changed(fp1, det_mod.fingerprint(strip2))
    start = ocr.calls

    def swap_calib(n):
        if n == start + 1:
            with det._track_lock:
                det.calibration = Calibration(list(det.calibration.boxes), det.calibration.size, guess=False)

    ocr.hook = swap_calib
    assert det.check_strip(strip2, win) is None
    assert np.array_equal(det._last_fp, fp1)
    assert det._idle_read_at == 100.0

    # 去掉 hook 后再读同一帧 strip2：未写脏指纹，不会误走缓存
    ocr.hook = None
    calls_before = ocr.calls
    assert det.check_strip(strip2, win).slots == ["1", "2", "3"]
    assert ocr.calls > calls_before
    assert det._idle_read_at == 105.0

    # 3) 空闲态开启 idle_ocr_guard：0 命中正常推进 _idle_read_at；但 set_matcher 并发作废时不推进 _idle_read_at
    det.clear_tracking()
    det.idle_ocr_guard = True
    ocr.reply = ["", "", ""]
    clock[0] = 200.0
    idle1 = np.full((sr.height, sr.width, 3), 15, np.uint8)
    assert det.check_strip(idle1, win) is None
    assert det._idle_read_at == 200.0 and det._last_fp is not None

    clock[0] = 202.0
    idle2 = np.full((sr.height, sr.width, 3), 45, np.uint8)
    start2 = ocr.calls
    ocr.hook = lambda n: det.set_matcher(NameMatcher(names)) if n == start2 + 1 else None
    assert det.check_strip(idle2, win) is None
    assert det._idle_read_at == 200.0
    assert det._last_fp is None

    # 下一轮暗背景不会误走 idle_skipped（因为 _idle_read_at 未被推进到 202.0），正常重读并更新时间戳
    ocr.hook = None
    clock[0] = 202.3
    calls_before = ocr.calls
    assert det.check_strip(idle2, win) is None
    assert ocr.calls == calls_before + 3
    assert det.cost.get("idle_skipped", 0) == 0
    assert det._idle_read_at == 202.3


def test_garbled_reads_reset_on_layout_and_calibration_changes():
    """_layout_changed / ensure_calibration / reset_calibration / _calibrate / restore_calibration 统一清零 _garbled_reads。"""
    names = {"1": "炽燃利息", "2": "虚幻武器", "3": "泰坦的坚决"}
    det = AugmentDetector(NameMatcher(names))
    det.ensure_calibration(1920, 1080)

    def dirty():
        det._garbled_reads = 2
        det._garbled_since = 10.0
        assert det.layout_suspect

    dirty()
    det._layout_changed()
    assert det._garbled_reads == 0 and not det.layout_suspect

    dirty()
    det.ensure_calibration(1280, 720)
    assert det._garbled_reads == 0 and not det.layout_suspect

    dirty()
    group = [
        (TextLine(txt, 1.0, (cx - 40, 420, cx + 40, 460)), aid, 100.0)
        for cx, aid, txt in zip((590, 960, 1330), ("1", "2", "3"), ("炽燃利息", "虚幻武器", "泰坦的坚决"))
    ]
    assert det._calibrate(group, 1920, 1080)
    assert det._garbled_reads == 0 and not det.layout_suspect

    dirty()
    det.restore_calibration()
    assert det._garbled_reads == 0 and not det.layout_suspect

    dirty()
    det.reset_calibration()
    assert det._garbled_reads == 0 and not det.layout_suspect


def test_alternate_count_isolates_garbled_reads_between_three_and_four(monkeypatch, tmp_path):
    """alternate_count 纯空闲切换时按张数独立保存/恢复 _garbled_reads 与 _garbled_since，不跨布局误触发 layout_suspect。"""
    det, ocr, clock, win, three, four = _setup_alternating_detector(monkeypatch, tmp_path)
    sr3 = det.strip_rect(win)
    strip3 = np.full((sr3.height, sr3.width, 3), 30, np.uint8)

    # 3 张读到 1 次清晰半截字：仅记在 3 张槽，不触发 layout_suspect
    ocr.reply = "倒倒黄"
    assert det.check_strip(strip3, win) is None
    assert det._garbled_reads == 1 and not det.layout_suspect

    # 切到 4 张：4 张槽从 0 开始，不受 3 张残留影响
    clock[0] += 0.3
    assert det.alternate_count(win.width, win.height) and det.calibration is four
    assert det._garbled_reads == 0 and not det.layout_suspect

    sr4 = det.strip_rect(win)
    strip4 = np.full((sr4.height, sr4.width, 3), 35, np.uint8)
    assert det.check_strip(strip4, win) is None
    # 4 张独立计数为 1（绝不是 3 张的 1 + 4 张的 1 = 2），未误触发 layout_suspect，且 _idle_slots 完好保留
    assert det._garbled_reads == 1 and not det.layout_suspect
    assert 3 in det._idle_slots

    # 推进时间：距 3 张首次杂字已 1.1s >= GARBLED_HOLD_S，但当前在 4 张且 4 张自身仅过 0.8s < 1.0s
    clock[0] += 0.8
    assert not det.layout_suspect

    # 切回 3 张并给正常空白变化帧：3 张恢复并立刻被 fresh 空读清零，不破坏 4 张槽
    assert det.alternate_count(win.width, win.height) and det.calibration is three
    assert 4 in det._idle_slots
    ocr.reply = ""
    strip3[:] = 70
    assert det.check_strip(strip3, win) is None
    assert det._garbled_reads == 0 and not det.layout_suspect
    assert 4 in det._idle_slots


def test_band_ultrawide_narrows_and_preserves_16_9_and_4_3():
    """_band：16:9 保持原 BAND，4:3 自动放宽，21:9/32:9 按高度比例对称收窄且完整覆盖三/四选一卡片。"""
    # 16:9 像素级与原 BAND 完全一致
    for W, H in ((1280, 720), (1920, 1080), (2560, 1440), (3840, 2160)):
        assert _band(W, H) == (int(det_mod.BAND[0] * W), int(det_mod.BAND[1] * H),
                               int(det_mod.BAND[2] * W), int(det_mod.BAND[3] * H))

    # 4:3 / 5:4 向外放宽并覆盖四选一全部默认框
    for W, H in ((1440, 1080), (1280, 1024)):
        x0, y0, x1, y1 = _band(W, H)
        assert x0 < int(det_mod.BAND[0] * W) and x1 > int(det_mod.BAND[2] * W)
        c4 = Calibration.default(W, H, count=4).pixel_boxes(W, H)
        assert x0 <= c4[0][0] and c4[-1][2] <= x1

    # 21:9 / 32:9 对称收窄至同高度 16:9 的内容区宽度，且同时覆盖三选一与四选一
    for W, H, ref_w in ((2560, 1080, 1920), (3840, 1080, 1920), (3440, 1440, 2560), (5120, 1440, 2560)):
        x0, y0, x1, y1 = _band(W, H)
        rx0, _, rx1, _ = _band(ref_w, H)
        assert x0 > int(det_mod.BAND[0] * W) and x1 < int(det_mod.BAND[2] * W)
        assert abs((x1 - x0) - (rx1 - rx0)) <= 1
        assert abs((x0 + x1) - W) <= 1
        for count in (3, 4):
            boxes = Calibration.default(W, H, count=count).pixel_boxes(W, H)
            assert x0 <= boxes[0][0] and boxes[-1][2] <= x1


def test_ocr_narrow_det_guard_aspect_ratio_lock_and_pkg_version(monkeypatch):
    """narrow_det_guard 须满足宽高比 >= 3.0；last_full_timing 在锁内清空；_pkg_version 无 dist-info 时回退模块属性。"""
    import lolhex.vision.ocr as ocr_mod
    from importlib.metadata import PackageNotFoundError

    # 1) 宽高比守卫边界验证
    ocr = object.__new__(ocr_mod.OCR)
    ocr._lock = threading.Lock()
    seen_limits = []

    class FakeDet:
        limit_type = "min"
        limit_side_len = 736

    class FakeEngine:
        text_det = FakeDet()

        def __call__(self, img, **kwargs):
            seen_limits.append(self.text_det.limit_type)
            return SimpleNamespace(boxes=None, txts=None, scores=None, elapse_list=None)

    ocr._engine = FakeEngine()
    # (500, 1200)：放大后 1200*(736/500)=1766 > 1600，但宽高比 2.4 < 3.0 -> 不触发
    ocr.detect(np.zeros((500, 1200, 3), np.uint8))
    # (100, 299)：宽高比 2.99 < 3.0 -> 不触发
    ocr.detect(np.zeros((100, 299, 3), np.uint8))
    # (100, 300)：宽高比 3.0 >= 3.0 且 300*7.36=2208 > 1600 -> 触发 max 并恢复 min
    ocr.detect(np.zeros((100, 300, 3), np.uint8))
    assert seen_limits == ["min", "min", "max"]
    assert ocr._engine.text_det.limit_type == "min"

    # 2) detect_prioritized 须在拿到 _lock 后才清空 last_full_timing
    ocr2 = object.__new__(ocr_mod.OCR)
    ocr2._lock = threading.Lock()
    ocr2._engine = SimpleNamespace(
        load_img=lambda x: x, preprocess_img=lambda x: x,
        detect_and_crop=lambda *a: None, recognize_txt=lambda x: x, text_score=0.5,
    )
    ocr2._regions = lambda img: ([], [], 0.02)
    ocr2.last_full_timing = {"det_s": 0.9, "rec_s": 0.1}
    entered = threading.Event()
    done = threading.Event()

    def run_priority():
        entered.set()
        ocr2.detect_prioritized(np.zeros((100, 200, 3), np.uint8), lambda b: [], lambda l, p: False)
        done.set()

    with ocr2._lock:
        t = threading.Thread(target=run_priority)
        t.start()
        assert entered.wait(2.0)
        # 给子线程一点时间到达 with self._lock 处，确认未在锁外清空 last_full_timing
        done.wait(0.05)
        assert ocr2.last_full_timing == {"det_s": 0.9, "rec_s": 0.1}
    t.join(2.0)
    assert done.is_set() and ocr2.last_full_timing == {"det_s": 0.02, "rec_s": 0.0}

    # 3) _pkg_version 在无 dist-info（PackageNotFoundError）时回退读取模块 / _version
    monkeypatch.setattr(ocr_mod, "version", lambda pkg: (_ for _ in ()).throw(PackageNotFoundError(pkg)))
    assert ocr_mod._pkg_version("onnxruntime") != "unknown"
    try:
        import rapidocr  # noqa: F401
    except ImportError:
        pass
    else:
        assert ocr_mod._pkg_version("rapidocr") != "unknown"
    assert ocr_mod._pkg_version("nonexistent_package_for_test_xyz") == "unknown"


def test_monitor_scale_hwnd_rect_clamp_and_mock_compat(monkeypatch):
    """monitor_scale 优先按 hwnd 取 DPI、其次按 rect 取显示器 DPI、夹紧至 [0.5, 4.0]、兼容 SimpleNamespace mock。"""
    big_hwnd = 0x00000001_00004321
    calls = []

    def get_dpi_for_window(h):
        calls.append(("hwnd", h))
        return 144

    def monitor_from_point(pt, flags):
        calls.append(("mfp", pt.x, pt.y, flags))
        return 0x10001

    def get_dpi_for_monitor(hmon, dpi_type, dx_ref, dy_ref):
        calls.append(("gdm", hmon, dpi_type))
        dx_ref._obj.value = 120
        dy_ref._obj.value = 120
        return 0

    user32_mock = SimpleNamespace(GetDpiForWindow=get_dpi_for_window, MonitorFromPoint=monitor_from_point)
    shcore_mock = SimpleNamespace(GetDpiForMonitor=get_dpi_for_monitor)
    monkeypatch.setattr(win_mod, "IS_WINDOWS", True)
    monkeypatch.setattr(
        win_mod, "ctypes",
        SimpleNamespace(windll=SimpleNamespace(user32=user32_mock, shcore=shcore_mock)),
    )

    # 1) hwnd 非 0：优先 GetDpiForWindow，且不污染 mock 函数属性
    assert win_mod.monitor_scale(Rect(0, 0, 1920, 1080), hwnd=big_hwnd) == pytest.approx(1.5)
    assert calls == [("hwnd", big_hwnd)]
    assert not hasattr(user32_mock.GetDpiForWindow, "argtypes")
    assert not hasattr(shcore_mock.GetDpiForMonitor, "argtypes")

    # 2) hwnd=0 + rect 非空：走 MonitorFromPoint(中心点, MONITOR_DEFAULTTONEAREST=2) + GetDpiForMonitor
    calls.clear()
    assert win_mod.monitor_scale(Rect(1920, 0, 1920, 1080)) == pytest.approx(1.25)
    assert calls == [("mfp", 2880, 540, 2), ("gdm", 0x10001, 0)]

    # 3) hwnd 路径失败/返回 0 时平滑降级至 rect 路径
    user32_mock.GetDpiForWindow = lambda h: 0
    assert win_mod.monitor_scale(Rect(1920, 0, 1920, 1080), hwnd=big_hwnd) == pytest.approx(1.25)

    # 4) 夹紧边界 [0.5, 4.0] 与异常兜底 1.0
    user32_mock.GetDpiForWindow = lambda h: 24
    assert win_mod.monitor_scale(hwnd=big_hwnd) == 0.5
    user32_mock.GetDpiForWindow = lambda h: 600
    assert win_mod.monitor_scale(hwnd=big_hwnd) == 4.0
    user32_mock.GetDpiForWindow = lambda h: (_ for _ in ()).throw(OSError("boom"))
    assert win_mod.monitor_scale(hwnd=big_hwnd) == 1.0
    assert win_mod.monitor_scale() == 1.0

    # 5) 非 Windows 返回 1.0
    monkeypatch.setattr(win_mod, "IS_WINDOWS", False)
    assert win_mod.monitor_scale(Rect(0, 0, 1920, 1080), hwnd=big_hwnd) == 1.0

    # 6) 真实 Windows 环境下返回合法倍数且真实 WinDLL 具备指针宽度签名
    monkeypatch.undo()
    if win_mod.IS_WINDOWS:
        scale = win_mod.monitor_scale(Rect(0, 0, 1920, 1080))
        assert 0.5 <= scale <= 4.0
        assert ctypes.windll.user32.MonitorFromPoint.restype is wintypes.HMONITOR
