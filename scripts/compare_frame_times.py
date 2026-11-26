"""对比两次 PresentMon CSV；不启动游戏、不采集或上传桌面内容。"""

import argparse
import csv
import json
import math
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median


def summarize(path, application, chain=None):
    frames = defaultdict(list)
    modes = defaultdict(Counter)
    with path.open(encoding='utf-8-sig', newline='') as stream:
        reader = csv.DictReader(stream)
        headers = set(reader.fieldnames or [])
        metric = next((name for name in ('MsBetweenPresents', 'FrameTime') if name in headers), None)
        if not metric or not {'Application', 'ProcessID', 'SwapChainAddress'} <= headers:
            raise ValueError('需要 PresentMon 帧时间、Application、ProcessID 和 SwapChainAddress 列')
        for row in reader:
            if (row['Application'] or '').replace('\\', '/').rsplit('/', 1)[-1].casefold() != application.casefold():
                continue
            address = row['SwapChainAddress']
            if chain and address.casefold() != chain.casefold():
                continue
            try:
                value = float(row[metric])
            except (TypeError, ValueError):
                continue
            if math.isfinite(value) and value > 0:
                key = (row['ProcessID'], address)
                frames[key].append(value)
                modes[key][row.get('PresentMode') or 'unknown'] += 1
    if len(frames) != 1:
        raise ValueError(f'需要一个游戏进程和一条交换链，匹配到 {len(frames)} 组：{list(frames)}')
    key, values = next(iter(frames.items()))
    if len(values) < 100:
        raise ValueError('每段至少需要 100 个有效帧间隔')
    values.sort()
    return {'frames': len(values), 'metric': metric, 'pid': key[0], 'chain': key[1], 'present_modes': dict(modes[key]),
            'median_ms': median(values), 'p95_ms': values[math.ceil(.95 * len(values)) - 1],
            'p99_ms': values[math.ceil(.99 * len(values)) - 1], 'mean_fps': 1000 * len(values) / sum(values)}


def compare(before, after):
    if before['metric'] != after['metric']:
        raise ValueError('两段 CSV 的帧时间口径不同，请用同一版本和选项重新采样')
    return {'before': before, 'after': after,
            'delta_ms': {key: round(after[key] - before[key], 3) for key in ('median_ms', 'p95_ms', 'p99_ms')}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('before', type=Path)
    parser.add_argument('after', type=Path)
    parser.add_argument('--application', default='League of Legends.exe')
    parser.add_argument('--before-chain')
    parser.add_argument('--after-chain')
    args = parser.parse_args()
    try:
        result = compare(summarize(args.before, args.application, args.before_chain),
                         summarize(args.after, args.application, args.after_chain))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
