import json
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from lolhex.vision.matcher import NameMatcher
from scripts.bench_recognition import benchmark


def test_index_preserves_alias_and_collision_order():
    matcher = NameMatcher({"base": ["速度", "速度!"], "other": "速度！", "third": "速 度!", "one": "慎"})
    for text, expected in [("速 度", "base"), ("速度！", "other"), ("慎", "one"), ("甲", None), ("", None)]:
        assert matcher.exact(text) == expected
        assert matcher.match(text) == (expected, 100.0 if expected else 0.0)


def test_benchmark_records_all_outcomes(tmp_path):
    slots = ["1", None, "3"]
    other = ["1", "2", "3", "4"]
    cases = [{"image": "图.png", "slots": expected} for expected in [slots, other, None, other, None]]
    manifest = tmp_path / "cases.json"
    manifest.write_text(json.dumps(cases), encoding="utf-8")
    cv2.imencode(".png", np.zeros((32, 32, 3), dtype=np.uint8))[1].tofile(tmp_path / "图.png")
    outputs = iter([slots, None, other, slots, None])

    def scan(frame):
        actual = next(outputs)
        return SimpleNamespace(slots=actual) if actual is not None else None

    report = benchmark(manifest, lambda: SimpleNamespace(scan_full=scan))
    assert [row["status"] for row in report["results"]] == ["correct", "miss", "false_positive", "wrong_slots", "correct"]
    assert report["correct"] == 2 and report["frames"] == 5
    assert report["p95_ms"] >= report["median_ms"] >= 0


def test_benchmark_rejects_empty_manifest(tmp_path):
    manifest = tmp_path / "empty.json"
    manifest.write_text("[]")
    with pytest.raises(ValueError, match="非空"):
        benchmark(manifest, None)


def test_offline_detector_factory_matches_runtime_thread_and_rarity_setup(monkeypatch):
    from scripts import bench_recognition as bench
    from lolhex.config import Settings

    calls = []
    monkeypatch.setattr(bench.cv2, "setNumThreads", calls.append)
    monkeypatch.setattr(bench.OCR, "get", lambda: object())
    monkeypatch.setattr(bench, "augment_matcher", lambda store, settings: NameMatcher({"17": "示例"}))
    make_detector = bench.offline_detectors(SimpleNamespace(augments={"17": {"rarity": "gold"}}), Settings())
    first, second = make_detector(), make_detector()
    assert calls == [1]
    assert first is not second and first.ocr is second.ocr
    assert first.rarities == {"17": "gold"}


def test_benchmark_includes_detector_stage_diagnostics_when_present(tmp_path):
    cases = [{"image": "a.png", "slots": None}, {"image": "b.png", "slots": None}]
    manifest = tmp_path / "cases.json"
    manifest.write_text(json.dumps(cases), encoding="utf-8")
    for name in ("a.png", "b.png"):
        cv2.imencode(".png", np.zeros((16, 16, 3), dtype=np.uint8))[1].tofile(tmp_path / name)
    diags = iter([
        {"detected": 10, "recognized": 0, "eligible": 0, "early": False, "det_ms": 950.0, "rec_ms": 0.0},
        {"detected": 12, "recognized": 3, "eligible": 3, "early": False, "det_ms": 980.0, "rec_ms": 85.5},
    ])

    class Det:
        def __init__(self):
            self.last_full_diag = None

        def scan_full(self, frame):
            self.last_full_diag = next(diags)
            return None

    report = benchmark(manifest, Det)
    assert report["total_detected"] == 22 and report["total_recognized"] == 3 and report["total_eligible"] == 3
    assert report["total_det_ms"] == 1930.0 and report["total_rec_ms"] == 85.5
    assert report["results"][0]["recognized"] == 0 and report["results"][1]["rec_ms"] == 85.5
