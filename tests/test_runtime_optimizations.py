"""验证实战日志驱动的四项优化：细长条防放大检测、0框耗时记录、非海克斯UI防误触发、别名与装备提示。"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import numpy as np
import pytest

from lolhex import cloud
from lolhex.engine import augment_aliases
from lolhex.ui import buildview
from lolhex.vision.detector import AugmentDetector, Calibration, _looks_like_non_augment_ui
from lolhex.vision.matcher import NameMatcher
from lolhex.vision.ocr import OCR
from lolhex.vision.window import Rect


def _fake_ocr(return_value=None):
    ocr = object.__new__(OCR)
    ocr._lock = __import__("threading").Lock()
    seen_limits = []

    class FakeDet:
        limit_type = "min"
        limit_side_len = 736

    class FakeEngine:
        text_det = FakeDet()

        def __call__(self, img, **kwargs):
            seen_limits.append(self.text_det.limit_type)
            return return_value

    ocr._engine = FakeEngine()
    return ocr, seen_limits


@pytest.mark.parametrize("shape,expected", [
    ((59, 707, 3), "max"),      # 选英雄开局卡片条带（1280x720客户端）
    ((90, 1060, 3), "max"),     # 选英雄开局卡片条带（1920x1080客户端）
    ((64, 256, 3), "max"),      # 启动预热样本
    ((96, 480, 3), "max"),      # 自检样本
    ((540, 972, 3), "min"),     # 720p 游戏整块扫描：保持原分辨率检测
    ((810, 1459, 3), "min"),    # 1080p 游戏整块扫描：保持原分辨率检测
])
def test_narrow_det_guard_only_switches_extreme_strips_and_restores(shape, expected):
    ocr, seen = _fake_ocr(SimpleNamespace(boxes=None, txts=None, scores=None, elapse_list=None))
    ocr.detect(np.zeros(shape, np.uint8))
    assert seen == [expected]
    assert ocr._engine.text_det.limit_type == "min"


def test_narrow_det_guard_restores_on_error_and_respects_cloud_flag(monkeypatch):
    ocr, _ = _fake_ocr()

    class BoomEngine:
        text_det = ocr._engine.text_det

        def __call__(self, img, **kwargs):
            assert self.text_det.limit_type == "max"
            raise RuntimeError("boom")

    ocr._engine = BoomEngine()
    with pytest.raises(RuntimeError):
        ocr.detect(np.zeros((59, 707, 3), np.uint8))
    assert ocr._engine.text_det.limit_type == "min"

    ocr2, seen2 = _fake_ocr(SimpleNamespace(boxes=None, txts=None, scores=None, elapse_list=None))
    monkeypatch.setattr(cloud, "feature", lambda name, default=True: False if name == "narrow_det_guard" else default)
    ocr2.detect(np.zeros((59, 707, 3), np.uint8))
    assert seen2 == ["min"]


def test_empty_detect_profile_logs_measured_det_ms_instead_of_unknown(monkeypatch, caplog):
    ocr, _ = _fake_ocr(SimpleNamespace(boxes=None, txts=None, scores=None, elapse_list=None))
    times = iter([10.0, 10.0, 11.45])
    monkeypatch.setattr("lolhex.vision.ocr.time.perf_counter", lambda: next(times))
    with caplog.at_level(logging.INFO, logger="lolhex.vision.ocr"):
        assert ocr.detect(np.zeros((59, 707, 3), np.uint8)) == []
    assert "检测=1450毫秒 认字=0毫秒" in caplog.text
    assert "检测=unknown毫秒" not in caplog.text


@pytest.mark.parametrize("text,ignored", [
    ("500 — 700 775 800 800", True),
    ("00 850 900 900 1050", True),
    ("875600", True),
    ("暴击碎片", True),
    ("法术强度碎片", True),
    ("坚不可摧碎片", True),
    ("倒倒黄", False),
    ("鼓声暴", False),
    ("回归基本", False),
])
def test_non_augment_ui_filter_distinguishes_shop_shards_from_garbled_titles(text, ignored):
    assert _looks_like_non_augment_ui(text) is ignored


def test_shop_and_stat_shards_do_not_trigger_layout_suspect():
    class SeqOCR:
        def __init__(self, batches):
            self._batches = list(batches)
            self._cur = []

        def recognize(self, _):
            if not self._cur:
                self._cur = list(self._batches.pop(0))
            return self._cur.pop(0), 0.99

    det = AugmentDetector(NameMatcher({"1": "回归基本功", "2": "大地苏醒", "3": "物法皆修"}),
                          ocr=SeqOCR([
                              ["500 — 700 775 800 800", "00 850 900 900 1050", "暴风之剑"],
                              ["50000", "900 110 11 1201300", "875600"],
                              ["暴击碎片", "坚不可摧碎片", "迅捷碎片"],
                              ["法术强度碎片", "技能急速碎片", "魔法抗性碎片"],
                          ]))
    det.calibration = Calibration.default(1920, 1080)
    det.calibration.guess = False
    rect = Rect(0, 0, 1920, 1080)
    region = det.strip_rect(rect)
    for k in range(4):
        strip = np.full((region.height, region.width, 3), 20 + k * 40, np.uint8)
        assert det.check_strip(strip, rect) is None
    assert not det.layout_suspect and det._garbled_reads == 0


def test_shanbazhang_alias_matches_misread():
    aliases = augment_aliases()
    assert "扇巴学" in aliases.get("1136", [])
    matcher = NameMatcher({"1136": ["扇巴掌", *aliases["1136"]]}, threshold=72.0)
    aid, score = matcher.match("扇巴学")
    assert aid == "1136" and score == 100.0


def test_buildview_icon_tooltip_roundtrip_and_fallback():
    class Icons:
        def local(self, kind, oid, icon=None):
            return f"C:/cache/{kind}_{oid}.png"

    html = buildview.item(Icons(), {"id": "3115", "name": "纳什之牙"}, 28)
    assert 'href="tip:' in html and '<img src="C:/cache/item_3115.png"' in html
    href = html.split('href="', 1)[1].split('"', 1)[0]
    assert buildview.tooltip_from_href(href) == "纳什之牙"
    assert buildview.item(None, {"id": "3115", "name": "纳什之牙"}, 28) == "纳什之牙"
    assert buildview.tooltip_from_href("rescan") == ""
