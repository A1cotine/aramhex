"""离线整帧识别基准：python -m scripts.bench_recognition manifest.json。"""

import argparse
import json
import math
import os
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

import cv2
import numpy as np

from lolhex.config import Settings
from lolhex.data.store import DataStore
from lolhex.engine import augment_matcher
from lolhex.vision.detector import AugmentDetector
from lolhex.vision.ocr import OCR


def load_cases(manifest):
    cases = json.loads(manifest.read_text(encoding="utf-8-sig"))
    if not isinstance(cases, list) or not cases:
        raise ValueError("清单必须是非空数组")
    for case in cases:
        expected = case["slots"]
        if expected is not None and not (isinstance(expected, list) and len(expected) in (3, 4)
                and all(slot is None or isinstance(slot, str) and slot for slot in expected)):
            raise ValueError(f"slots 应为 null 或三/四个海克斯 ID（可含 null）：{case['image']}")
    return cases


def read_frame(path):
    raw = np.fromfile(path, dtype=np.uint8)
    frame = cv2.imdecode(raw, cv2.IMREAD_COLOR) if raw.size else None
    if frame is None:
        raise ValueError(f"无法解码：{path}")
    return frame


def offline_detectors(store, settings):
    cv2.setNumThreads(1)
    matcher = augment_matcher(store, settings)
    rarities = {key: row.get("rarity") for key, row in store.augments.items()}
    ocr = OCR.get()
    return lambda: AugmentDetector(matcher, ocr=ocr, rarities=rarities)


def benchmark(manifest, make_detector):
    results = []
    for case in load_cases(manifest):
        expected = case["slots"]
        frame = read_frame(manifest.parent / case["image"])
        detector = make_detector()
        started = perf_counter()
        offer = detector.scan_full(frame)
        elapsed = (perf_counter() - started) * 1000
        actual = list(offer.slots) if offer is not None else None
        status = ("correct" if actual == expected else "miss" if actual is None else
                  "false_positive" if expected is None else "wrong_slots")
        row = {"image": case["image"], "expected": expected, "actual": actual,
               "status": status, "scan_ms": round(elapsed, 3)}
        diag = getattr(detector, "last_full_diag", None)
        if isinstance(diag, dict):
            row.update(diag)
        results.append(row)
    times = sorted(row["scan_ms"] for row in results)
    report = {"frames": len(results), "correct": sum(row["status"] == "correct" for row in results),
              "median_ms": median(times), "p95_ms": times[math.ceil(len(times) * 0.95) - 1], "results": results}
    if any("detected" in row for row in results):
        report["total_detected"] = sum(row.get("detected", 0) for row in results)
        report["total_recognized"] = sum(row.get("recognized", 0) for row in results)
        report["total_eligible"] = sum(row.get("eligible", 0) for row in results)
        det_vals = [row["det_ms"] for row in results if isinstance(row.get("det_ms"), (int, float))]
        rec_vals = [row["rec_ms"] for row in results if isinstance(row.get("rec_ms"), (int, float))]
        if det_vals:
            report["total_det_ms"] = round(sum(det_vals), 1)
        if rec_vals:
            report["total_rec_ms"] = round(sum(rec_vals), 1)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory() as home, patch.dict(os.environ, {"ARAMHEX_HOME": home}):
        report = benchmark(args.manifest, offline_detectors(DataStore(Path(home)), Settings()))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return int(report["correct"] != report["frames"])


if __name__ == "__main__":
    raise SystemExit(main())
