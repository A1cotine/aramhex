from types import SimpleNamespace

import numpy as np
import pytest

from lolhex import cloud
from lolhex.config import Settings
from lolhex.vision.detector import Offer
from scripts.profile_recognition import summarize
from test_four_choice_engine import _loop


def simulate(monkeypatch, enabled=True, confirmed=True, no_text=True, hint_after=None, offer_after=None):
    det = SimpleNamespace(ensure_calibration=lambda *args: None, confirmed_for=lambda *args: confirmed,
                          calibrated_for=lambda *args: True, fallback_hint=False)
    full, strip, shown = [], [], []
    feature = cloud.feature
    monkeypatch.setattr(cloud, 'feature', lambda name, default=True: enabled if name == 'empty_fallback_backoff' else feature(name, default))
    def scan(now, wide, reason):
        if wide:
            full.append(now)
            det.last_full_no_text = no_text
        else:
            strip.append(now)
            det.fallback_hint = hint_after is not None and now >= hint_after
            if offer_after is not None and now >= offer_after:
                return Offer(['1','2','3'], [], [], [])
        return None
    _loop(monkeypatch, scan, 66, Settings(), det, shown)
    return full, strip, shown


def test_backoff_only_for_repeated_detector_empty_results(monkeypatch):
    baseline, ticks, _ = simulate(monkeypatch, enabled=False)
    optimized, other_ticks, _ = simulate(monkeypatch)
    assert optimized[:2] == baseline[:2] and len(optimized) < len(baseline)
    assert ticks == other_ticks
    assert all(6 <= end - start < 6.5 for start, end in zip(optimized[1:], optimized[2:]))
    assert simulate(monkeypatch, no_text=False)[0] == baseline
    assert simulate(monkeypatch, hint_after=12)[0] == baseline
    assert simulate(monkeypatch, confirmed=False)[0] == simulate(monkeypatch, confirmed=False, enabled=False)[0]


def test_reroll_during_backoff_is_published_on_original_strip_tick(monkeypatch):
    baseline = simulate(monkeypatch, enabled=False, offer_after=15.6)[2]
    changed = simulate(monkeypatch, offer_after=15.6)[2]
    assert baseline and changed[0][0] == baseline[0][0]


def test_summarize_distinguishes_fallback_outcomes_without_guessing_from_old_logs():
    assert '局末兜底结果' not in summarize(['这局整块扫描：fallback 9 次共 15.8 秒；半截名字没重扫：无'])
    counts = summarize(['这局兜底结果：matched 2 次，no_text 3 次，unmatched 1 次',
                        '这局兜底结果：no_text 4 次，stale 1 次，transition 1 次，error 1 次'])
    assert counts['局末兜底结果'] == {'matched':2, 'no_text':7, 'unmatched':1, 'stale':1, 'transition':1, 'error':1}


def test_scan_outcomes_come_from_actual_result_and_reset_at_match_end(store, tmp_path, monkeypatch, caplog):
    from lolhex.engine import Engine
    from lolhex.vision import capture
    from lolhex.vision.window import Rect

    engine = Engine(Settings(), home=tmp_path, store=store)
    rect = Rect(0, 0, 320, 240)
    monkeypatch.setattr(capture, 'grab', lambda *args: np.zeros((240,320,3), dtype=np.uint8))
    detector = SimpleNamespace(scan_full=lambda *args: None, last_full_no_text=True, confirmed_for=lambda *args: True)
    def scan():
        return engine._observed_scan(detector, rect, full=True, reason='fallback')
    scan()
    detector.last_full_no_text = False
    scan()
    offer = Offer(['1','2','3'], [], [], [])
    detector.scan_full = lambda *args: offer
    scan()
    offer.group_changed = True
    scan()
    def failed(*args):
        raise OSError('test')
    detector.scan_full = failed
    with pytest.raises(OSError):
        scan()
    assert engine._full_stats['fallback'][0] == 5
    with caplog.at_level('INFO'):
        engine._log_full_scans()
    assert summarize(caplog.text.splitlines())['局末兜底结果'] == dict.fromkeys(('matched','no_text','unmatched','transition','error'), 1)
    assert not engine._fallback_outcomes


def test_fallback_summary_tracks_no_row_seconds_confirmation_and_separates_warmup(store, tmp_path, monkeypatch, caplog):
    from lolhex.engine import Engine
    from lolhex.logupload import redact
    from lolhex.vision import capture
    from lolhex.vision.window import Rect
    import lolhex.engine as module

    engine = Engine(Settings(), home=tmp_path, store=store)
    rect = Rect(0, 0, 1920, 1080)
    monkeypatch.setattr(capture, 'grab', lambda *args: np.zeros((108, 192, 3), dtype=np.uint8))
    ticks = iter([100.0, 100.1, 101.2, 200.0, 200.1, 201.5, 300.0, 300.1, 302.0])
    monkeypatch.setattr(module.time, 'perf_counter', lambda: next(ticks))

    state = {'no_text': True, 'no_row': False, 'confirmed': False}
    detector = SimpleNamespace(
        scan_full=lambda *args: None,
        confirmed_for=lambda *args: state['confirmed'],
        last_full_no_text=True,
        last_full_no_row=False,
    )
    engine._observed_scan(detector, rect, full=True, reason='fallback')
    detector.last_full_no_text, detector.last_full_no_row = False, True
    engine._observed_scan(detector, rect, full=True, reason='fallback')
    state['confirmed'] = True
    detector.last_full_no_text, detector.last_full_no_row = False, False
    engine._observed_scan(detector, rect, full=True, reason='fallback')

    with caplog.at_level('INFO'):
        engine._log_full_scans()
    lines = caplog.text.splitlines() + [
        'OCR整块耗时：输入=256x64 总计=2422毫秒 等待锁=0毫秒 检测=2356毫秒 认字=61毫秒 文本行=2',
        'OCR整块耗时：输入=1459x810 总计=1836毫秒 等待锁=0毫秒 检测=1085毫秒 认字=744毫秒 文本行=16',
        '这局标题优先：检测框=34 实际认字=12 可成排框=12 提前完成=0 重复名字拒绝=0 同名多处=0 检测=3.4秒 认字=1.2秒',
    ]
    report = summarize(lines)
    assert report['局末兜底结果'] == {'no_text': 1, 'no_row': 1, 'unmatched': 1}
    assert report['局末兜底耗时'] == {
        'no_text': {'scans': 1, 'total_s': 1.2},
        'no_row': {'scans': 1, 'total_s': 1.5},
        'unmatched': {'scans': 1, 'total_s': 2.0},
    }
    assert report['局末兜底定位'] == {
        'unconfirmed': {'scans': 2, 'total_s': 2.7},
        'confirmed': {'scans': 1, 'total_s': 2.0},
    }
    assert report['OCR/整块预热']['总计'] == {'n': 1, 'median_ms': 2422.0, 'p95_ms': 2422.0}
    assert report['OCR/整块']['总计'] == {'n': 1, 'median_ms': 1836.0, 'p95_ms': 1836.0}
    assert report['局末整块阶段'] == {'检测框': 34, '实际认字': 12, '可成排框': 12, '提前完成': 0, '检测_s': 3.4, '认字_s': 1.2}
    assert not engine._fallback_seconds and not engine._fallback_confirmed

    # Short numeric username must not corrupt new diagnostic lines during upload redaction.
    monkeypatch.setenv('USERNAME', '34')
    raw_diag = '\n'.join([
        '这局兜底结果：no_row 34 次共 34.5 秒，unmatched 12 次共 34.0 秒；定位：unconfirmed 34 次共 34.5 秒',
        '这局标题优先：检测框=34 实际认字=12 可成排框=12 提前完成=0 重复名字拒绝=0 同名多处=0 检测=34.5秒 认字=34.0秒',
    ])
    assert redact(raw_diag) == raw_diag
