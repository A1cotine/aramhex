import cv2
import pytest

from lolhex.config import Settings
from lolhex.data.store import DataStore
from lolhex.vision.window import Rect
from scripts.bench_recognition import offline_detectors
from synth import fonts_available, render_offer


@pytest.mark.skipif(not fonts_available(), reason='Chinese fonts unavailable')
@pytest.mark.parametrize('size,mode', [((1440,1080),'bright'), ((2560,1080),'effects'), ((2560,1440),'occluded')])
def test_complex_backgrounds_and_recovery(tmp_path, size, mode):
    width, height = size
    names = ['质变：棱彩阶', '炽燃利息', '虚幻武器', '泰坦的坚决']
    expected = ['1238','2128','1029','1001']
    detector = offline_detectors(DataStore(tmp_path), Settings())()
    frame = render_offer(names, size, seed=83)
    scene = frame.copy()
    if mode == 'bright':
        background = scene.max(axis=2) < 70
        scene[background] = 190 + scene[background] // 4
    elif mode == 'effects':
        for offset in range(0, width, 71):
            cv2.line(scene, (offset, height//2), (offset + 100, height//3), (112,164,194), 2)
    else:
        center = width // 2 - round(.5 * 369 * height / 1080)
        cv2.rectangle(scene, (center - 120, int(height * .38)), (center + 120, int(height * .44)), (55,55,55), -1)
    observed = detector.scan_full(scene)
    if mode == 'occluded':
        assert observed and observed.slots == [expected[0], None, *expected[2:]]
    else:
        assert observed and observed.slots == expected
    win = Rect(0, 0, width, height)
    found = detector.scan_full(frame)
    assert found is not None
    strip = detector.strip_rect(win)
    for _ in range(3):
        found = detector.check_strip(frame[strip.top:strip.bottom, strip.left:strip.right], win)
    assert found and found.slots == expected and not any(found.pending_columns)
