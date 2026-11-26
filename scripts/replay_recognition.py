"""按标注时钟重放一段对局画面，测量卡片推荐切换，不截屏、不启动游戏。"""

import argparse
import json
import os
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from lolhex.config import Settings
from lolhex.engine import Engine, OFFER_CLEAR_MISSES
from lolhex.vision import detector as detector_module
from lolhex.vision.window import Rect
from scripts.bench_recognition import load_cases, offline_detectors, read_frame


def transitions(rows):
    reports = []
    start = 0
    while start < len(rows):
        end = start + 1
        expected = rows[start]["expected"]
        while end < len(rows) and rows[end]["expected"] == expected:
            end += 1
        segment = rows[start:end]
        previous = (rows[start - 1]["expected"] or []) if start else []
        changed = {index: old for index, old in enumerate(previous) if old is not None and
                   (not expected or index >= len(expected) or expected[index] != old)}
        stale = [index for index, row in enumerate(segment) if any(changed.get(column) == value
                 for column, value in enumerate(row["visible"] or []) if value is not None)]
        first = next((row for row in segment if row["visible"] == expected), None)
        settled = next((index + 1 for index in reversed(range(len(segment)))
                        if segment[index]["visible"] != expected), 0)
        cleared = stale[-1] + 1 if stale else 0
        origin = segment[0]["at_ms"]
        reports.append({"at_ms": origin, "expected": expected,
                        "first_correct_ms": first["at_ms"] - origin if first is not None else None,
                        "settled_correct_ms": segment[settled]["at_ms"] - origin if settled < len(segment) else None,
                        "old_clear_ms": segment[cleared]["at_ms"] - origin if changed and cleared < len(segment) else None,
                        "stale_frames": len(stale), "end_correct": segment[-1]["visible"] == expected})
        start = end
    return reports


def replay(manifest, engine, detector):
    engine._set(phase="ingame")
    rows = []
    misses = 0
    for case in load_cases(manifest):
        at = case.get("at_ms")
        if type(at) is not int or at < 0 or (rows and at <= rows[-1]["at_ms"]):
            raise ValueError("at_ms 必须为严格递增的非负整数")
        mode = case.get("scan", "strip")
        if mode not in ("full", "strip"):
            raise ValueError("scan 必须为 full 或 strip")
        frame = read_frame(manifest.parent / case["image"])
        height, width = frame.shape[:2]
        rect = Rect(0, 0, width, height)
        clock = SimpleNamespace(monotonic=lambda: 1000 + at / 1000, perf_counter=time.perf_counter,
                                thread_time=time.thread_time)
        with patch.object(detector_module, "time", clock):
            detector.ensure_calibration(width, height)
            started = time.perf_counter()
            if mode == "full":
                offer = detector.scan_full(frame)
            else:
                strip = detector.strip_rect(rect)
                offer = detector.check_strip(frame[strip.top:strip.bottom, strip.left:strip.right], rect)
            work_ms = (time.perf_counter() - started) * 1000
        if offer is None:
            engine._mask_offer_columns(detector.pending_columns)
            misses += 1
            if misses == OFFER_CLEAR_MISSES:
                engine._on_offer(None)
        else:
            engine._on_offer(offer)
            misses = 0
        current = engine.snapshot().get("offer")
        visible = ([None if pending else slot for slot, pending in zip(current["slots"], current["pending_columns"])]
                   if current else None)
        rows.append({"at_ms": at, "image": case["image"], "scan": mode, "expected": case["slots"],
                     "visible": visible, "work_ms": round(work_ms, 3)})
    return {"transitions": transitions(rows), "frames": rows}


def reroll_failures(events, max_confirm_ms, max_stale_ms, max_settled_ms=None):
    failures = []
    for previous, event in zip(events, events[1:]):
        old, new = previous["expected"], event["expected"]
        if not old or not new:
            continue
        disappearing = any(value is not None and (index >= len(new) or new[index] != value)
                           for index, value in enumerate(old))
        for key, limit in (("first_correct_ms", max_confirm_ms), ("settled_correct_ms", max_settled_ms),
                           ("old_clear_ms", max_stale_ms if disappearing else None)):
            if limit is not None and (event[key] is None or event[key] > limit):
                failures.append({"at_ms": event["at_ms"], "metric": key, "actual_ms": event[key], "limit_ms": limit})
    return failures


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--max-reroll-ms", type=int, help="有卡到有卡切换：允许首次正确的最大标注时间差")
    parser.add_argument("--max-stale-ms", type=int, help="有卡到有卡切换：允许旧卡可见的最大标注时间差")
    parser.add_argument("--max-settled-ms", type=int, help="有卡到有卡切换：达到并保持正确直至该标注阶段结束的时限")
    args = parser.parse_args()
    if any(limit is not None and limit < 0 for limit in (args.max_reroll_ms, args.max_stale_ms, args.max_settled_ms)):
        parser.error("延迟门槛不能为负数")
    with TemporaryDirectory() as home, patch.dict(os.environ, {"ARAMHEX_HOME": home}):
        engine = Engine(Settings(), home=Path(home))
        detector = offline_detectors(engine.store, engine.settings)()
        report = replay(args.manifest, engine, detector)
    report["limit_failures"] = reroll_failures(report["transitions"], args.max_reroll_ms, args.max_stale_ms, args.max_settled_ms)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return int(bool(report["limit_failures"]) or not all(row["end_correct"] for row in report["transitions"]))


if __name__ == "__main__":
    raise SystemExit(main())
