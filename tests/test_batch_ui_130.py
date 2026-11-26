"""v1.3.0 海克斯暗金主题、Qt 渲染缓存、高缩放多屏与官方契约融合回归测试。"""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtWidgets = pytest.importorskip("PySide6.QtWidgets")
from PySide6.QtCore import QObject, QPoint, QRect, Qt, Signal  # noqa: E402
from PySide6.QtGui import QColor, QImage, QPalette  # noqa: E402


@pytest.fixture
def qapp():
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    old = (app.style().objectName(), app.palette(), app.styleSheet())
    yield app
    app.setStyleSheet(old[2])
    app.setStyle(QtWidgets.QStyleFactory.create(old[0]) or "Fusion")
    app.setPalette(old[1])
    if zh := getattr(app, "_zh", None):
        app.removeTranslator(zh)
    app.processEvents()


@pytest.fixture
def ui_env(store, tmp_path, monkeypatch, qapp):
    from lolhex.config import Settings
    from lolhex.engine import Engine
    from lolhex.ui import mainwindow, overlay, theme

    monkeypatch.setattr(Engine, "_prefetch_hero", lambda *a: None)
    monkeypatch.setattr(mainwindow.QMessageBox, "information", staticmethod(lambda *a, **k: None))
    theme.apply(qapp)
    eng = Engine(Settings(), home=tmp_path, store=store)
    ov = overlay.Overlay(eng)
    ov.timer.stop()
    mw = mainwindow.MainWindow(eng, ov)
    mw.timer.stop()
    mw._update_timer.stop()
    mw._notify_timer.stop()
    yield mw, ov, eng, qapp
    ov.close()
    mw.hide()
    for w in (mw, ov.panel, ov.badges, ov.champ):
        w.deleteLater()
    eng.stop()
    qapp.processEvents()


def test_dark_hextech_theme_tokens_and_color_scheme(qapp, monkeypatch):
    from lolhex.ui import theme

    schemes = []
    orig_set = qapp.styleHints().setColorScheme
    monkeypatch.setattr(qapp.styleHints(), "setColorScheme", lambda s: (schemes.append(s), orig_set(s)))
    theme.apply(qapp)
    assert theme.BG == "#0b1018"
    assert theme.CARD == "#121a26"
    assert theme.ACCENT == "#c8aa6e"
    assert schemes == [Qt.ColorScheme.Dark]
    assert qapp.palette().color(QPalette.Highlight) == QColor("#c8aa6e")
    assert qapp.palette().color(QPalette.Window) == QColor(theme.BG)
    assert "QMainWindow#main QToolTip" in theme.stylesheet()
    assert "QMainWindow#main QFrame#offerCard[verdict=\"best\"]" in theme.stylesheet()
    assert "QToolTip{" in theme.TOOLTIP_QSS
    assert "QScrollBar:vertical{" in theme.SCROLLBAR_QSS


@pytest.mark.source
def test_source_mode_about_html_and_check_failed_preserved(qapp, monkeypatch):
    from lolhex import official
    from lolhex.ui import mainwindow

    assert not official.available() and not official.updatable()
    html = mainwindow.about_html()
    assert ">官网<" not in html and ">GitHub<" in html and ">统计数据<" in html

    captured = {}

    class FakeBox:
        def __init__(self, icon, title, text, parent=None):
            captured["icon"] = icon
            captured["title"] = title
            captured["text"] = text
            captured["buttons"] = []

        def addButton(self, label, role):
            btn = (label, role)
            captured["buttons"].append(label)
            return btn

        def exec(self):
            return 0

        def clickedButton(self):
            return None

    monkeypatch.setattr(mainwindow, "QMessageBox", SimpleNamespace(
        Information="info", Warning="warn", ActionRole=1, RejectRole=2, __call__=FakeBox,
    ))
    # 直接验证 _check_failed 在非官方包下的文案与按钮
    monkeypatch.setattr(mainwindow, "QMessageBox", type("MB", (FakeBox,), {
        "Information": "info", "Warning": "warn", "ActionRole": 1, "RejectRole": 2,
    }))
    fake_win = SimpleNamespace(_data_line=lambda: "\n数据最新")
    mainwindow.MainWindow._check_failed(fake_win, "not official")
    assert captured["icon"] == "info"
    assert "这不是官方安装包，不会自动更新。" in captured["text"]
    assert captured["buttons"] == ["下载页", "关闭"]


def test_app_icon_safe_without_qapplication_and_cached(monkeypatch, qapp):
    from lolhex.ui import mainwindow

    monkeypatch.setattr(mainwindow, "_ICON_CACHE", None)
    monkeypatch.setattr(mainwindow.QApplication, "instance", staticmethod(lambda: None))
    empty = mainwindow.app_icon()
    assert empty.isNull()

    monkeypatch.setattr(mainwindow.QApplication, "instance", staticmethod(lambda: qapp))
    i1 = mainwindow.app_icon()
    i2 = mainwindow.app_icon()
    assert not i1.isNull() and i1 is i2


def test_mainwindow_search_keeps_hero_on_miss_and_guards_completer_double_trigger(ui_env):
    mw, _, eng, _ = ui_env
    mw.show()
    mw.refresh()
    eng.set_hero("17")
    mw.search.setText("根本不存在的英雄xyz")
    mw._search_pick()
    assert eng.state["hero_id"] == "17"
    assert not mw.search_feedback.isHidden()

    mw.search.setText("")
    assert mw.search_feedback.isHidden()

    # 模拟补全弹窗可见且选中某一项时，returnPressed 不应与 activated 双触发
    comp = mw.search.completer()
    assert comp is not None
    assert comp.popup().objectName() == "heroPopup"
    comp.setCompletionPrefix("提莫")
    popup = comp.popup()
    popup.setCurrentIndex(comp.completionModel().index(0, 0))
    popup.show()
    mw.search.setText("不存在文字")
    mw._search_pick()
    assert mw.search_feedback.isHidden()  # 被双触发防护拦下，不会误报未找到
    popup.hide()


def test_mainwindow_offer_cards_verdict_styles_and_four_choice_stretch(ui_env):
    mw, _, _, _ = ui_env
    ev4 = {
        "advice": "首选「虚幻武器」",
        "slots": [
            {"index": 0, "verdict": "best", "name": "虚幻武器", "rarity": "gold", "score": 3.2},
            {"index": 1, "verdict": "ok", "name": "炽燃利息", "rarity": "gold", "score": 1.1},
            {"index": 2, "verdict": "reroll", "name": "冷门卡", "rarity": "silver", "score": -2.5},
            {"index": 3, "verdict": "ok", "name": "第四张", "rarity": "prismatic", "score": 0.4},
        ],
    }
    mw._render_offer(ev4, True)
    assert [fr.property("verdict") for fr in mw.offer_frames] == ["best", "ok", "reroll", "ok"]
    assert [mw.offer_grid.columnStretch(i) for i in range(4)] == [1, 1, 1, 1]
    assert all(not fr.isHidden() for fr in mw.offer_frames)
    # 切回三选一时第 4 格隐藏、拉伸归零、文案与语义属性清空
    mw._render_offer({"advice": "首选", "slots": ev4["slots"][:3]}, True)
    assert mw.offer_frames[3].isHidden()
    assert mw.offer_grid.columnStretch(3) == 0
    assert mw.offer_frames[3].property("verdict") == ""
    assert mw.offer_cards[3].text() == ""
    # pending 列保持精确文案 Redline
    mw._render_offer(ev4, True, pending=(True, False, False, False))
    assert mw.offer_cards[0].text() == "<span style='color:#777'>识别中…</span>"
    assert mw.offer_frames[0].property("verdict") == ""


def test_mainwindow_html_dedup_icon_tooltip_and_data_status_exact_matches(ui_env, monkeypatch):
    from lolhex.ui import buildview, mainwindow
    from lolhex.ui.data_status import data_status_html

    mw, _, _, _ = ui_env
    calls = []
    lab = SimpleNamespace(_t="", text=lambda: lab._t, setText=lambda s: (calls.append(s), setattr(lab, "_t", s)))
    mainwindow._set_widget_html(lab, "<b>hi</b>")
    mainwindow._set_widget_html(lab, "<b>hi</b>")
    assert calls == ["<b>hi</b>"]

    shown, hidden = [], []
    monkeypatch.setattr(mainwindow.QToolTip, "showText", staticmethod(lambda pos, text, w: shown.append(text)))
    monkeypatch.setattr(mainwindow.QToolTip, "hideText", staticmethod(lambda: hidden.append(True)))
    href = buildview.item(SimpleNamespace(local=lambda *a: "C:/x.png"), {"id": "3089", "name": "灭世者的死亡之帽"}, 24)
    url = href.split('href="', 1)[1].split('"', 1)[0]
    mw._show_icon_tip(url)
    mw._show_icon_tip("")
    assert shown == ["灭世者的死亡之帽"] and hidden == [True]

    assert "1,234 局" in data_status_html({"dataset": True, "dataset_patch": "16.22", "dataset_matches": 1234})
    assert "7 万局" in data_status_html({"dataset": True, "dataset_patch": "16.22", "dataset_matches": 70000})
    assert "局" not in data_status_html({"dataset": True, "dataset_patch": "16.22", "dataset_matches": True})
    assert "局" not in data_status_html({"dataset": True, "dataset_patch": "16.22", "dataset_matches": 0})


def test_deferred_toast_queue_nonblocking_update_and_cloud_popups(ui_env, monkeypatch):
    from lolhex import update
    from lolhex.ui import mainwindow

    mw, _, eng, app = ui_env
    toasts = []
    mw._toast = toasts.append

    # 多条推迟提示排队不互相覆盖，且 _deferred_toast 保持字符串视图
    mainwindow._enqueue_deferred_toast(mw, "提示一")
    mainwindow._enqueue_deferred_toast(mw, "提示二")
    mainwindow._enqueue_deferred_toast(mw, "提示一")  # 去重
    assert "提示一" in mw._deferred_toast and "提示二" in mw._deferred_toast
    eng._set(phase="lobby")
    mw._notify_tick()
    assert toasts == ["提示一", "提示二"]
    assert mw._deferred_toast is None and mw._deferred_toasts == []

    # _update_found 手动确认更新时遇到运行中的 QObject worker：异步连接 finished，不调用阻塞 wait()
    class RunningQWorker(QObject):
        finished = Signal()

        def isRunning(self):
            return True

        def wait(self, *a):
            pytest.fail("不应在主线程阻塞调用 wait()")

    w = RunningQWorker()
    mw._worker = w
    started = []
    monkeypatch.setattr(mw, "_start_update", lambda: started.append(True))
    monkeypatch.setattr(mainwindow.QMessageBox, "question", staticmethod(lambda *a, **k: mainwindow.QMessageBox.Yes))
    mw._update_found({"version": "9.9.9", "url": "https://example.invalid/a.exe"}, manual=True)
    assert started == []
    w.finished.emit()
    app.processEvents()
    assert started == [True]

    # _cloud_popups 最低版本弹窗点「立即更新」且无 _update_info 时，不联网调 update.pan_links()
    monkeypatch.setattr(update, "pan_links", lambda *a, **k: pytest.fail("主线程不应联网拉取 pan_links"))
    offered = []
    monkeypatch.setattr(mw, "_offer_manual", lambda reason, links: offered.append((reason, links)))
    mw._update_info = None
    mw._held_update = None

    class AcceptBox:
        Warning = mainwindow.QMessageBox.Warning
        AcceptRole = mainwindow.QMessageBox.AcceptRole
        RejectRole = mainwindow.QMessageBox.RejectRole

        def __init__(self, *a, **k):
            self._accept = None

        def addButton(self, text, role):
            btn = object()
            if role == self.AcceptRole:
                self._accept = btn
            return btn

        def exec(self):
            return 0

        def clickedButton(self):
            return self._accept

    monkeypatch.setattr(mainwindow, "QMessageBox", AcceptBox)
    mw._cloud_popups({"min_version": "99.0.0", "downloads": {"setup": "https://pan.example/s"}})
    assert offered == [("", {"setup": "https://pan.example/s"})]


def test_smoothing_games_cloud_change_reevaluates_and_show_and_raise_pulls_offscreen(ui_env, monkeypatch):
    from lolhex import cloud

    mw, _, eng, app = ui_env
    reevals = []
    monkeypatch.setattr(eng, "_reevaluate", lambda: reevals.append(True))
    cfg = cloud._merge({"settings": [{"id": "sm1", "force": {"smoothing_games": 500}}]})
    mw._apply_cloud_settings(cfg)
    assert eng.settings.smoothing_games == 500 and reevals == [True]

    # 窗口坐标漂移到所有屏幕之外时，show_and_raise 拉回可见屏幕内
    avail = QRect(0, 0, 1280, 720)
    fake_screen = SimpleNamespace(availableGeometry=lambda: avail)
    monkeypatch.setattr(mw, "screen", lambda: fake_screen)
    monkeypatch.setattr(QtWidgets.QApplication, "screens", staticmethod(lambda: [fake_screen]))
    mw.move(9000, 9000)
    mw.show_and_raise()
    app.processEvents()
    assert avail.intersects(mw.frameGeometry())


def test_tray_tooltip_dedup_timer_parent_and_close_cleanup(ui_env, monkeypatch):
    from lolhex.ui import mainwindow

    mw, ov, eng, _ = ui_env
    tray = mainwindow.Tray(eng, mw, ov)
    tray.timer.stop()
    assert tray.timer.parent() is tray
    assert tray.contextMenu().objectName() == "tray"

    tips = []
    monkeypatch.setattr(tray, "setToolTip", lambda t: tips.append(t))
    eng._set(phase="ingame", hero_id="17")
    tray._tooltip()
    tray._tooltip()
    assert len(tips) == 1 and "提莫" in tips[0]

    closed = []
    monkeypatch.setattr(ov, "close", lambda: closed.append(True))
    monkeypatch.setattr(mainwindow, "quit_app", lambda e: closed.append("quit"))
    tray.quit()
    assert closed == [True, "quit"] and tray._menu is None


def test_control_panel_hide_hint_render_cache_scroll_clamp_and_physical_hover(ui_env, monkeypatch):
    from lolhex.ui import overlay
    from lolhex.vision import window

    mw, ov, eng, app = ui_env
    p = ov.panel
    p.show()
    p.expanded = True
    eng._set(phase="ingame", hero_id="17")

    # render_key 感知 corner / overlay_on_demand / phase 变化，且内容不变时直接命中缓存不重设 HTML
    p.update_from(eng.snapshot())
    assert "收起后按钮隐藏，鼠标移过来浮现 ↗" in p.hero_label.text()
    first_key = p._render_key
    info_writes = []
    orig_set = p.info.setText
    monkeypatch.setattr(p.info, "setText", lambda s: (info_writes.append(s), orig_set(s)))
    p.update_from(eng.snapshot())
    assert info_writes == [] and p._render_key == first_key

    p.corner = "top-left"
    p.update_from(eng.snapshot())
    assert "左上角浮现" in p.hero_label.text()

    # 高缩放/矮屏幕下内容超出可用高度时：info_scroll 封顶滚动，bg_btn 仍在 body 可见范围内
    monkeypatch.setattr(window, "IS_WINDOWS", False)
    avail = QRect(0, 0, 800, 420)
    monkeypatch.setattr(p, "_available_work_logical", lambda: avail)
    p.move(740, 20)
    p.info.setText("<br>".join([f"装备方案第 {i} 行" for i in range(60)]))
    p._body_place_key = None
    p._place_body()
    app.processEvents()
    assert p.body_win.isVisible()
    assert p.body_win.y() + p.body_win.height() <= avail.bottom() + 2
    assert p.body_win.x() + p.body_win.width() <= avail.right() + 2
    assert p.body.rect().contains(p.bg_btn.geometry())
    assert p.info_scroll.verticalScrollBar().maximum() > 0

    # Windows 物理坐标悬停判定
    monkeypatch.setattr(window, "IS_WINDOWS", True)
    monkeypatch.setattr(window, "window_rect", lambda h: window.Rect(1000, 200, 48, 48) if h == int(p.winId()) else None)
    monkeypatch.setattr(window, "cursor_pos", lambda: (1020, 220))
    assert p._cursor_over_panel() is True
    monkeypatch.setattr(window, "cursor_pos", lambda: (100, 100))
    assert p._cursor_over_panel() is False


def test_badge_pixmap_lru_champ_font_cache_and_crashlog_throttle(ui_env, tmp_path, monkeypatch):
    from lolhex.ui import overlay

    _, ov, _, _ = ui_env
    badges = ov.badges
    badges.PIXMAP_CACHE_LIMIT = 4
    paths = []
    for i in range(6):
        img = QImage(16, 16, QImage.Format_ARGB32)
        img.fill(QColor(10 * i, 100, 200))
        fp = str(tmp_path / f"i{i}.png")
        img.save(fp)
        paths.append(fp)
    for fp in paths:
        pm = badges._cached_pixmap(fp)
        assert not pm.isNull()
    assert len(badges._pixmap_cache) == 4
    assert all(k[0] in paths[-4:] for k in badges._pixmap_cache)

    # ChampSelectLayer 字体缓存命中
    f1 = ov.champ._fonts_for(14)
    f2 = ov.champ._fonts_for(14)
    assert f1 is f2

    # Overlay._tick 降频执行 crashlog.enforce_limit（每 20 tick 一次）
    calls = []
    monkeypatch.setattr(overlay.crashlog, "enforce_limit", lambda: calls.append(True))
    ov.visible = False
    ov._crashlog_ticks = 0
    for _ in range(41):
        ov._tick()
    assert len(calls) == 3  # tick 0, 20, 40
