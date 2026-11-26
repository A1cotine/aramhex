"""验证 Engine 层的隐私门控、锁安全、observer 句柄释放、面板缓存键与首轮部分识别状态机。"""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from lolhex.config import Settings
from lolhex.engine import Engine
from lolhex.vision.detector import Offer
from lolhex.vision.window import Rect


def _make_engine(tmp_path: Path):
    class FakeStore:
        _lock = threading.RLock()
        heroes = {"17": {"id": "17", "name": "提莫", "nick": "迅捷斥候"}}
        augments = {}
        items = {}
        spells = {}
        ranks = {"heroes": {}, "augments": {}}
        static = {"patch": "16.23"}
        band = None
        dataset = None
        official = None

        def resolve_hero(self, k):
            return "17" if str(k) in ("17", "提莫") else None

        def hero(self, hid, allow_network=True):
            return {"augments": [{"id": "1001"}], "builds": {}, "skills": [], "partners": []}

        def win_data(self, hid, allow_network=True):
            return {"sample_win": 0.50, "augments": {"1001": {"win": 0.60, "games": 300}}}

        def excluded_augments(self):
            return set()

        def mayhem_augments(self):
            return {}

        def status(self):
            return {"band": self.band, "band_effective": self.band}

        def effective_band(self):
            return self.band

    return Engine(Settings(), home=tmp_path, store=FakeStore())


def test_save_offer_shot_respects_debug_mode(tmp_path, monkeypatch):
    import lolhex.vision.capture as capture
    eng = _make_engine(tmp_path)
    grabbed = []
    monkeypatch.setattr(capture, "grab", lambda *a, **k: grabbed.append(a))
    eng._save_offer_shot(Rect(0, 0, 1920, 1080))
    assert grabbed == []
    assert not (tmp_path / "shots").exists()


def test_hero_panel_cache_respects_smoothing_games_and_band(tmp_path):
    eng = _make_engine(tmp_path)
    p1 = eng.hero_panel("17")
    assert p1["augments"][0]["delta"] == 5.0  # (0.6*300 + 0.5*300)/600 - 0.5 = +5.0
    eng.settings.smoothing_games = 900
    p2 = eng.hero_panel("17")
    assert p2 is not p1 and p2["augments"][0]["delta"] == 2.5
    eng.store.band = "high"
    p3 = eng.hero_panel("17")
    assert p3 is not p2


def test_observer_releases_capture_when_leaving_client(tmp_path, monkeypatch):
    import lolhex.vision.capture as capture
    import lolhex.vision.window as win
    eng = _make_engine(tmp_path)
    released = []
    monkeypatch.setattr(capture, "release", lambda: released.append(True))
    monkeypatch.setattr(capture, "grab", lambda r: np.zeros((20, 20, 3), np.uint8))
    monkeypatch.setattr(capture, "is_blank", lambda img: True)
    monkeypatch.setattr(win, "find_game_window", lambda: 0)
    monkeypatch.setattr(win, "find_client_window", lambda: 100)
    monkeypatch.setattr(win, "is_foreground", lambda h: True)
    monkeypatch.setattr(win, "client_rect", lambda h: Rect(0, 0, 1280, 720))

    eng._observe_once()
    assert eng._observer_grabbed is True and released == []

    # 客户端切后台 -> 立即释放 GDI/mss
    monkeypatch.setattr(win, "is_foreground", lambda h: False)
    eng._observe_once()
    assert released == [True] and eng._observer_grabbed is False


def test_observed_scan_handles_none_strip_rect_and_uses_scan_band(tmp_path, monkeypatch):
    import lolhex.vision.capture as capture
    eng = _make_engine(tmp_path)
    grabs = []
    monkeypatch.setattr(capture, "grab", lambda r: (grabs.append(r), np.zeros((20, 20, 3), np.uint8))[1])

    det_none = SimpleNamespace(strip_rect=lambda r: None, confirmed_for=lambda w, h: True)
    assert eng._observed_scan(det_none, Rect(0, 0, 1920, 1080), full=False, reason="titles") is None
    assert grabs == []

    band_calls = []
    band_rect = Rect(230, 108, 1459, 810)
    det_band = SimpleNamespace(
        full_band_rect=lambda r: band_rect,
        scan_band=lambda img, size, origin: (band_calls.append((size, origin)), None)[1],
        confirmed_for=lambda w, h: True,
    )
    eng._observed_scan(det_band, Rect(0, 0, 1920, 1080), full=True, reason="fallback")
    assert grabs == [band_rect]
    assert band_calls == [((1920, 1080), (0, 0))]


def test_partial_first_read_with_empty_layout_does_not_lock_proven(tmp_path, monkeypatch):
    import lolhex.engine as eng_mod
    import lolhex.vision.capture as capture
    import lolhex.vision.window as win

    eng = _make_engine(tmp_path)
    eng.state["phase"] = "ingame"
    clock = [0.0]

    def wait(dt):
        clock[0] += dt
        if clock[0] >= 12.0:
            eng._stop.set()

    monkeypatch.setattr(eng_mod.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(eng._stop, "wait", wait)
    monkeypatch.setattr(win, "find_game_window", lambda: 1)
    monkeypatch.setattr(win, "is_foreground", lambda h: True)
    monkeypatch.setattr(win, "client_rect", lambda h: Rect(0, 0, 1920, 1080))
    monkeypatch.setattr(capture, "grab", lambda r: np.zeros((10, 10, 3), np.uint8))
    monkeypatch.setattr(capture, "release", lambda: None)

    reasons = []
    strip_count = [0]

    class Det:
        cost = {"strip": 0, "strip_cpu": 0.0, "full": 0, "full_s": 0.0, "full_cpu": 0.0}
        pending_columns = (False, False, False)
        layout_suspect = False
        fallback_hint = False
        last_full_no_text = False
        last_full_no_row = False
        matcher = object()

        def set_matcher(self, m): pass
        def ensure_calibration(self, w, h): pass
        def calibrated_for(self, w, h): return True
        def confirmed_for(self, w, h): return True
        def strip_rect(self, r): return Rect(0, 0, 10, 10)
        def check_strip(self, img, r):
            strip_count[0] += 1
            if strip_count[0] == 1:
                # 首次部分命中（2/3）
                return Offer(["1001", "1002", None], ["a", "b", ""], [100.0, 100.0, 0.0],
                             [(0, 0, 1, 1), (2, 0, 3, 1), None], source="strip")
            return None

        def scan_full(self, img, origin):
            return None

    eng._detector = Det()
    orig_obs = eng._observed_scan

    def tracked(det, rect, *, full, reason, **kw):
        if full:
            reasons.append((round(clock[0], 1), reason))
        return orig_obs(det, rect, full=full, reason=reason, **kw)

    monkeypatch.setattr(eng, "_observed_scan", tracked)
    eng._vision_loop()

    layout_calls = [r for _, r in reasons if r == "layout"]
    fallback_calls = [r for _, r in reasons if r == "fallback"]
    assert len(layout_calls) == 1
    # 未被锁死为 proven（3600s），12 秒内仍正常执行 5s 兜底
    assert len(fallback_calls) >= 1
