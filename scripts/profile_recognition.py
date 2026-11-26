"""本地汇总已有扫描日志；不读取截图，不输出原始日志。"""

import argparse
import json
import math
import re
from collections import defaultdict
from pathlib import Path
from statistics import median


def summarize(lines):
    samples = defaultdict(lambda: defaultdict(list))
    scans = defaultdict(int)
    seconds = defaultdict(float)
    outcomes = defaultdict(int)
    outcome_scans = defaultdict(int)
    outcome_seconds = defaultdict(float)
    confirmed_scans = defaultdict(int)
    confirmed_seconds = defaultdict(float)
    priority_counts = defaultdict(int)
    priority_seconds = defaultdict(float)
    for line in lines:
        if "这局兜底结果：" in line:
            body, _, tail = line.partition("这局兜底结果：")[2].partition("；定位：")
            for key, value, sec in re.findall(
                    r"\b(matched|no_text|no_row|unmatched|transition|stale|error|blank) (\d+) 次(?:共 (\d+(?:\.\d+)?) 秒)?",
                    body):
                count = int(value)
                outcomes[key] += count
                if sec:
                    outcome_scans[key] += count
                    outcome_seconds[key] += float(sec)
            if tail:
                for key, value, sec in re.findall(r"\b(confirmed|unconfirmed) (\d+) 次共 (\d+(?:\.\d+)?) 秒", tail):
                    confirmed_scans[key] += int(value)
                    confirmed_seconds[key] += float(sec)
            continue
        if "这局标题优先：" in line:
            body = line.partition("这局标题优先：")[2]
            for key, value in re.findall(r"(检测框|实际认字|可成排框|提前完成)=(\d+)", body):
                priority_counts[key] += int(value)
            for key, value in re.findall(r"(检测|认字)=(\d+(?:\.\d+)?)秒", body):
                priority_seconds[key] += float(value)
            continue
        if "这局整块扫描：" in line:
            counts = line.partition("这局整块扫描：")[2].partition("；")[0]
            for reason, count, elapsed in re.findall(r"\b(layout|manual|fallback|bootstrap|garbled) (\d+) 次共 (\d+(?:\.\d+)?) 秒", counts):
                scans[reason] += int(count)
                seconds[reason] += float(elapsed)
            continue
        ocr = re.search(r"OCR(标题|整块)耗时：", line)
        if ocr:
            rest = line[ocr.end():]
            group = "OCR/整块预热" if ocr[1] == "整块" and re.search(r"输入=256x64\b", rest) else f"OCR/{ocr[1]}"
            for stage, value in re.findall(r"(总计|等待锁|检测|认字)=(\d+(?:\.\d+)?)毫秒", rest):
                samples[group][stage].append(float(value))
            continue
        kind = next((name for name in ("扫描诊断", "推荐状态发布") if name + "：scan=" in line), None)
        if not kind:
            continue
        path = re.search(r"\bpath=(strip|full)\b", line)
        if not path:
            continue
        for stage, value in re.findall(r"\b(capture|work|after|total|frame_age)=(\d+(?:\.\d+)?)ms\b", line):
            samples[f"{kind}/{path[1]}"][stage].append(float(value))
    summary = {group: {stage: {"n": len(values), "median_ms": median(values),
                            "p95_ms": sorted(values)[math.ceil(.95 * len(values)) - 1]}
                    for stage, values in stages.items()} for group, stages in samples.items()}
    if scans:
        summary["局末整块扫描"] = {reason: {"scans": count, "total_s": round(seconds[reason], 1)}
                                 for reason, count in scans.items()}
    if outcomes:
        summary["局末兜底结果"] = dict(outcomes)
    if outcome_scans:
        summary["局末兜底耗时"] = {key: {"scans": count, "total_s": round(outcome_seconds[key], 1)}
                               for key, count in outcome_scans.items()}
    if confirmed_scans:
        summary["局末兜底定位"] = {key: {"scans": count, "total_s": round(confirmed_seconds[key], 1)}
                               for key, count in confirmed_scans.items()}
    if priority_counts or priority_seconds:
        stage = dict(priority_counts)
        for key, sec in priority_seconds.items():
            stage[f"{key}_s"] = round(sec, 1)
        summary["局末整块阶段"] = stage
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    args = parser.parse_args()
    with args.log.open(encoding="utf-8-sig", errors="replace") as stream:
        print(json.dumps(summarize(stream), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
