import json
from types import SimpleNamespace

import numpy as np
import pytest

from lolhex.config import Settings
from lolhex.engine import Engine
from lolhex.recommend import best_evidence
from lolhex.vision import capture
from lolhex.vision.detector import Offer
from lolhex.vision.window import Rect
from scripts.profile_recognition import summarize
from scripts.replay_recognition import replay, reroll_failures, transitions


def test_capture_preserves_bgr_and_masks_only_copy(monkeypatch):
    pixels = np.arange(48, dtype=np.uint8).reshape(3, 4, 4)
    pixels.setflags(write=False)
    monkeypatch.setattr(capture, "_mss", lambda: SimpleNamespace(grab=lambda bounds: pixels))
    monkeypatch.setattr(capture.window, "drawn_rects", lambda: [Rect(11, 20, 2, 1)])
    rect = Rect(10, 20, 4, 3)
    plain = capture.grab(rect, mask=False)
    assert plain.flags.c_contiguous and not np.shares_memory(plain, pixels)
    np.testing.assert_array_equal(plain, pixels[:, :, :3])
    plain[0, 1:3] = 0
    np.testing.assert_array_equal(capture.grab(rect), plain)


@pytest.mark.parametrize("basis,stats,expected", [
    ("hero_win", {"games": 3000}, "本英雄 3,000 局"),
    ("global_win", {"games": 3000}, "全英雄 3,000 局"),
    ("hero_win", {"games": 200, "games_all": 3000}, "分段 200 / 全体 3,000 局"),
    ("hero_win", {"games": None, "games_all": 3000}, "本英雄全体 3,000 局"),
    ("tier_only", {}, ""), ("pbe", {"games": 30}, ""),
])
def test_badge_sample_scope(basis, stats, expected):
    row = {"verdict": "best", "basis": basis, **stats}
    assert best_evidence(row, {"patch": "unknown"}) == expected
    assert best_evidence(row, {"data_patch": "16.23"}) == (expected + " · 16.23" if expected else "")
    assert best_evidence({**row, "verdict": "ok"}, {}) == ""


def test_perf_summary_separates_path_and_stage():
    result = summarize(["扫描诊断：scan=1 path=full capture=10ms work=90ms total=100ms",
                        "推荐状态发布：scan=1 path=full capture=10ms after=3ms",
                        "扫描诊断：scan=2 path=strip capture=2ms work=8ms total=10ms",
                        "扫描诊断：scan=3 path=full capture=30ms work=60ms", "忽略此行",
                        "OCR标题耗时：输入=96x32 总计=1200毫秒 等待锁=801毫秒 检测=unknown毫秒 认字=370毫秒 文本行=1"])
    assert result["扫描诊断/full"]["capture"] == {"n": 2, "median_ms": 20, "p95_ms": 30}
    assert result["扫描诊断/strip"]["work"]["n"] == 1
    assert result["推荐状态发布/full"]["after"]["median_ms"] == 3
    assert result["OCR/标题"]["等待锁"]["median_ms"] == 801
    assert "检测" not in result["OCR/标题"]
    assert not summarize(["玩家名和任意内容"])


def test_reappearing_stale_card_resets_clear_time():
    first, second = ["1", "2", "3"], ["1", "4", "3"]
    rows = [{"at_ms": index * 100, "expected": first if not index else second, "visible": visible}
            for index, visible in enumerate((first, first, second, first, second))]
    event = transitions(rows)[1]
    assert (event["old_clear_ms"], event["first_correct_ms"], event["stale_frames"]) == (300, 100, 2)
    assert transitions(rows[:-1])[1]["old_clear_ms"] is None
    assert not reroll_failures(transitions(rows), 100, 300)
    assert [failure["metric"] for failure in reroll_failures(transitions(rows), 99, 299)] == ["first_correct_ms", "old_clear_ms"]
    assert reroll_failures(transitions(rows[:-1]), None, 300)[0]["actual_ms"] is None


def test_settled_gate_rejects_flicker_even_when_no_old_card_returns():
    old, new = ["1", "2", "3"], ["1", "4", "3"]
    shown = [old, new, ["1", None, "3"], ["1", "5", "3"], new, new]
    rows = [{"at_ms": index * 250, "expected": new if index else old, "visible": visible}
            for index, visible in enumerate(shown)]
    events = transitions(rows)
    assert (events[1]["first_correct_ms"], events[1]["old_clear_ms"], events[1]["settled_correct_ms"]) == (0, 0, 750)
    assert not reroll_failures(events, 250, 0, 750)
    assert reroll_failures(events, 250, 0, 250) == [
        {"at_ms": 250, "metric": "settled_correct_ms", "actual_ms": 750, "limit_ms": 250}]
    assert transitions(rows[:4])[-1]["settled_correct_ms"] is None


def test_match_end_scan_totals_ignore_rate_limited_events_and_settings():
    rows = ["这局整块扫描：layout 1 次共 0.6 秒，fallback 2 次共 1.3 秒；半截名字没重扫：garbled 6 次共 2.0 秒",
            "扫描诊断：scan=1 path=full reason=fallback total=1300ms",
            "这局整块扫描：fallback 3 次共 1.4 秒；半截名字没重扫：无"]
    assert summarize(rows)["局末整块扫描"] == {"layout": {"scans": 1, "total_s": .6},
                                            "fallback": {"scans": 5, "total_s": 2.7}}


def test_replay_masks_pending_and_clears_after_three_misses(tmp_path, monkeypatch, store):
    old = ["2128", "1029", "1373"]
    new = ["2128", "2096", "1373"]
    events = [Offer(old, [], [], []), Offer(old, [], [], [], pending_columns=(False, True, False)),
              Offer(new, [], [], []), None, None, None]
    stream = iter(events)
    detector = SimpleNamespace(ensure_calibration=lambda *args: None, scan_full=lambda frame: next(stream),
                               pending_columns=(False,) * 3)
    engine = Engine(Settings(), home=tmp_path, store=store)
    manifest = tmp_path / "replay.json"
    rows = [{"image": "test", "slots": expected, "scan": "full", "at_ms": index * 250}
            for index, expected in enumerate((old, new, new, None, None, None))]
    manifest.write_text(json.dumps(rows))
    monkeypatch.setattr("scripts.replay_recognition.read_frame", lambda path: np.zeros((4, 4, 3), dtype=np.uint8))
    report = replay(manifest, engine, detector)
    assert report["frames"][1]["visible"] == [old[0], None, old[2]]
    assert report["transitions"][1]["old_clear_ms"] == 0
    assert report["transitions"][2]["old_clear_ms"] == 500
