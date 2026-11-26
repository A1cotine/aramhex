import pytest

from scripts.compare_frame_times import compare, summarize


def write_csv(path, metric, rows):
    header = f'Application,ProcessID,SwapChainAddress,PresentMode,{metric}\n'
    path.write_text(header + '\n'.join(rows), encoding='utf-8-sig')


def test_reject_mixed_chains_and_filter_unrelated_processes(tmp_path):
    path = tmp_path / 'frames.csv'
    rows = ['game.exe,1,0x1,Flip,10'] * 99 + ['game.exe,1,0x1,Flip,30', 'game.exe,1,0x1,Flip,nan',
           'game.exe,1,0x2,Flip,200', 'other.exe,2,0x1,Flip,200']
    write_csv(path, 'MsBetweenPresents', rows)
    with pytest.raises(ValueError, match='交换链'):
        summarize(path, 'game.exe')
    sample = summarize(path, 'Game.exe', '0x1')
    assert (sample['frames'], sample['median_ms'], sample['p99_ms']) == (100, 10, 10)
    assert sample['mean_fps'] == pytest.approx(100000 / 1020)
    assert sample['present_modes'] == {'Flip': 100}
    assert compare(sample, sample)['delta_ms']['p95_ms'] == 0
    write_csv(path, 'FrameTime', rows)
    with pytest.raises(ValueError, match='口径不同'):
        compare(sample, summarize(path, 'game.exe', '0x1'))
    with pytest.raises(ValueError, match='100'):
        summarize(path, 'game.exe', '0x2')
