"""本批 UI 渲染缓存、交互夹紧、暗金主题闭环、生命周期与打包自检回归测试。"""
from __future__ import annotations

import copy
import json
import os
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtWidgets = pytest.importorskip("PySide6.QtWidgets")
from PySide6.QtCore import QEvent, QPoint, QRect, Qt, QTimer  # noqa: E402
from PySide6.QtGui import QColor, QImage, QPaintEvent, QRegion  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QLabel, QScrollArea, QSizePolicy  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def _app():
    return QApplication.instance() or QApplication([])


# ---------- 1. Qt 主线程渲染缓存优化 ----------


def test_control_panel_render_cache_skips_rebuild_and_place_skips_redundant_work(store, tmp_path, monkeypatch):
    from lolhex.config import Settings
    from lolhex.engine import Engine
    from lolhex.ui import buildview, overlay

    _app()
    monkeypatch.setattr(Engine, "_prefetch_hero", lambda *a: None)
    monkeypatch.setattr(overlay.win, "IS_WINDOWS", False)
    engine = Engine(Settings(), home=tmp_path, store=store)
    engine._set(phase="ingame", hero_id="17")
    panel = overlay.ControlPanel(engine)
    try:
        panel.show()
        panel.toggle()
        lines_calls = 0
        orig_lines = buildview.lines

        def counted_lines(*a, **kw):
            nonlocal lines_calls
            lines_calls += 1
            return orig_lines(*a, **kw)

        monkeypatch.setattr(buildview, "lines", counted_lines)
        snap = engine.snapshot()
        panel.update_from(copy.deepcopy(snap))
        assert lines_calls == 1
        for _ in range(5):
            panel.update_from(copy.deepcopy(snap))
        assert lines_calls == 1  # 缓存键未变：跳过 HTML 重建与 icons.local

        engine.icons.version += 1
        panel.update_from(engine.snapshot())
        assert lines_calls == 2  # icons.version 变化：触发重建

        # place() 与 _place_body() 在几何/展开/内容未变时跳过 adjustSize 和 _publish
        rect = overlay.win.Rect(0, 0, 1920, 1080)
        panel.place(rect, in_client=False)
        body_adjusts, panel_adjusts, publishes = [], [], []
        orig_b_adj = panel.body_win.adjustSize
        orig_p_adj = panel.adjustSize
        orig_pub = panel._publish
        monkeypatch.setattr(panel.body_win, "adjustSize", lambda: (body_adjusts.append(1), orig_b_adj()))
        monkeypatch.setattr(panel, "adjustSize", lambda: (panel_adjusts.append(1), orig_p_adj()))
        monkeypatch.setattr(panel, "_publish", lambda: (publishes.append(1), orig_pub()))
        for _ in range(5):
            panel.place(rect, in_client=False)
        assert body_adjusts == [] and panel_adjusts == [] and publishes == []

        # 内容变化后重新 adjustSize 和 _publish
        panel.info.setText(panel.info.text() + "<br>新行")
        panel._place_body()
        assert len(body_adjusts) == 1 and len(publishes) == 1
    finally:
        panel.close()
        panel.deleteLater()
        _app().processEvents()


def test_badge_layer_fast_path_layout_cache_dirty_paint_and_pixmap_lru(tmp_path, monkeypatch):
    from lolhex.ui import overlay
    from lolhex.vision import window

    app = _app()
    monkeypatch.setattr(window, "IS_WINDOWS", False)
    layer = overlay.BadgeLayer()
    try:
        # 字体与按缩放缓存的 QFontMetrics 复用
        layer._scale = lambda: 1.0
        fm1 = layer._font_metrics()
        fm2 = layer._font_metrics()
        assert fm1[0] is fm2[0] and fm1[1] is fm2[1]
        layer._scale = lambda: 1.5
        fm3 = layer._font_metrics()
        assert fm3[0] is not fm1[0]
        layer._scale = lambda: 1.0

        # 快路径跳过 _badge_layout（无活跃 unread_since）
        layout_calls = 0
        orig_layout = layer._badge_layout

        def counted_layout(snap):
            nonlocal layout_calls
            layout_calls += 1
            return orig_layout(snap)

        monkeypatch.setattr(layer, "_badge_layout", counted_layout)
        game = window.Rect(0, 0, 1920, 1080)
        boxes = [[440, 420, 740, 460], [810, 420, 1110, 460], [1180, 420, 1480, 460]]
        snap = {
            "settings": {"show_winrate": True, "badge_position": "top"},
            "offer": {"boxes": boxes, "padded": True},
            "evaluation": {
                "hero_id": "17",
                "slots": [
                    {"index": 0, "augment_id": "1", "verdict": "best", "score": 3.0},
                    {"index": 1, "augment_id": "2", "verdict": "ok", "score": 1.0},
                    {"index": 2, "augment_id": "3", "verdict": "reroll", "score": -2.0},
                ],
            },
        }
        layer.update_from(copy.deepcopy(snap), game)
        assert layout_calls == 1
        for _ in range(5):
            layer.update_from(copy.deepcopy(snap), game)
        assert layout_calls == 1  # 快路径命中

        # paintEvent 直接复用 _layout_cache，不再重算 _badge_layout
        published = []
        monkeypatch.setattr(window, "set_drawn", lambda k, rs: published.append(list(rs)))
        card0_region = layer._painted[1][0][1]
        painted_texts = []
        orig_draw = overlay.QPainter.drawText

        def spy_draw(self_p, *args):
            if args and isinstance(args[-1], str):
                painted_texts.append(args[-1])
            return orig_draw(self_p, *args)

        monkeypatch.setattr(overlay.QPainter, "drawText", spy_draw)
        # 仅重绘第 0 张卡区域
        layer.paintEvent(QPaintEvent(card0_region))
        assert layout_calls == 1  # 复用了缓存 layout
        assert len(published[-1]) == 3  # drawn 仍完整登记 3 张卡
        assert "首选" in painted_texts
        assert "可考虑刷新" not in painted_texts  # 未相交的第 2 张卡未绘制

        # 活跃 unread_since 时不走快路径，超时后正常从「识别中…」切到「未知」
        clock = [100.0]
        monkeypatch.setattr(overlay.time, "monotonic", lambda: clock[0])
        snap_unread = copy.deepcopy(snap)
        snap_unread["evaluation"]["slots"][0] = {"index": 0, "augment_id": None, "verdict": "unknown"}
        snap_unread["offer"]["unread_since"] = [100.0, None, None]
        layer.update_from(copy.deepcopy(snap_unread), game)
        assert layer._painted[1][0][0][0] == "识别中…"
        clock[0] = 100.0 + overlay.READING_S + 0.5
        layer.update_from(copy.deepcopy(snap_unread), game)
        assert layer._painted[1][0][0][0] == "未知"

        # QPixmap 缓存按 (path, icons.version) 缓存且上限 64
        layer.icons = SimpleNamespace(version=1)
        paths = []
        img = QImage(16, 16, QImage.Format_ARGB32)
        img.fill(QColor("#c8aa6e"))
        for idx in range(70):
            p = str(tmp_path / f"i{idx}.png")
            img.save(p)
            paths.append(p)
        pm_a = layer._cached_pixmap(paths[0])
        pm_b = layer._cached_pixmap(paths[0])
        assert pm_a is pm_b
        layer.icons.version = 2
        pm_c = layer._cached_pixmap(paths[0])
        assert pm_c is not pm_a
        for p in paths:
            layer._cached_pixmap(p)
        assert len(layer._pixmap_cache) <= overlay.BadgeLayer.PIXMAP_CACHE_LIMIT
    finally:
        layer.close()
        layer.deleteLater()
        app.processEvents()


def test_champ_select_layer_font_cache():
    from lolhex.ui import overlay

    _app()
    layer = overlay.ChampSelectLayer()
    try:
        a = layer._fonts_for(14)
        b = layer._fonts_for(14)
        assert a is b
        c = layer._fonts_for(18)
        assert c is not a and c[0].pixelSize() == 18
    finally:
        layer.close()
        layer.deleteLater()


def test_mainwindow_set_html_dedup_tray_tooltip_and_crashlog_throttle(store, tmp_path, monkeypatch):
    from lolhex.config import Settings
    from lolhex.engine import Engine
    from lolhex.ui import mainwindow, overlay

    app = _app()
    monkeypatch.setattr(overlay.win, "IS_WINDOWS", False)
    monkeypatch.setattr(overlay.win, "watch_foreground", lambda: None)
    engine = Engine(Settings(), home=tmp_path, store=store)
    ov = overlay.Overlay(engine)
    ov.timer.stop()
    mw = mainwindow.MainWindow(engine, ov)
    for t in mw.findChildren(QTimer):
        t.stop()
    tray = mainwindow.Tray(engine, mw, ov)
    tray.timer.stop()
    try:
        mw.show()
        mw.refresh()
        # 再次刷新同状态：不重复触发 QLabel.setText，且 data_status_html 仅调用 1 次
        ds_calls = 0
        orig_ds = mainwindow.data_status_html

        def spy_ds(dd):
            nonlocal ds_calls
            ds_calls += 1
            return orig_ds(dd)

        monkeypatch.setattr(mainwindow, "data_status_html", spy_ds)
        set_calls = []
        for name in ("status", "about_data", "hero_label", "tab_hero", "offer_advice"):
            w = getattr(mw, name)
            orig = w.setText
            monkeypatch.setattr(w, "setText", lambda text, n=name, o=orig: (set_calls.append(n), o(text)))
        mw.refresh()
        assert ds_calls == 1
        assert set_calls == []

        # Tray._tooltip 去重
        tip_calls = []
        orig_tip = tray.setToolTip
        monkeypatch.setattr(tray, "setToolTip", lambda text: (tip_calls.append(text), orig_tip(text)))
        tray._tooltip()
        tray._tooltip()
        tray._tooltip()
        assert len(tip_calls) == 1
        engine._set(phase="ingame", hero_id="17")
        tray._tooltip()
        tray._tooltip()
        assert len(tip_calls) == 2

        # Overlay._tick 对 crashlog.enforce_limit 每 20 tick 执行一次
        enforces = []
        monkeypatch.setattr(overlay.crashlog, "enforce_limit", lambda: enforces.append(1))
        monkeypatch.setattr(overlay.win, "find_game_window", lambda: 0)
        monkeypatch.setattr(overlay.win, "find_client_window", lambda: 0)
        ov._crashlog_ticks = 0
        for _ in range(41):
            ov._tick()
        assert len(enforces) == 3  # ticks 0, 20, 40
    finally:
        tray.deleteLater()
        mw.hide()
        mw.deleteLater()
        ov.close()
        app.processEvents()


# ---------- 2. 高缩放浮窗滚动与夹紧 + 多屏物理悬停 + 主窗口四选一与搜索防误清 ----------


def test_control_panel_scroll_and_clamping(store, tmp_path, monkeypatch):
    from lolhex.config import Settings
    from lolhex.engine import Engine
    from lolhex.ui import overlay

    app = _app()
    monkeypatch.setattr(overlay.win, "IS_WINDOWS", False)
    engine = Engine(Settings(), home=tmp_path, store=store)
    panel = overlay.ControlPanel(engine, corner="top-right")
    try:
        # 模拟高缩放 200% 下的 1080p 逻辑屏（960x540，可用 960x500）
        avail = QRect(0, 0, 960, 500)
        monkeypatch.setattr(panel, "_available_work_logical", lambda: avail)
        panel.show()
        panel.move(900, 90)
        panel.toggle()
        # 短内容无滚动条
        panel.info.setText("<div>简短内容</div>")
        panel._place_body()
        app.processEvents()
        assert panel.info_scroll.verticalScrollBar().maximum() == 0
        assert panel.body_win.width() >= 360
        assert panel.body_win.x() + panel.body_win.width() == panel.x() + panel.width()

        # 超长内容：封顶在可用高内，出现滚动条，且 bg_btn 在 body_win 内完整可见
        panel.info.setText("<br>".join(f"超长推荐信息第 {i} 行" for i in range(60)))
        panel._place_body()
        app.processEvents()
        assert panel.info_scroll.verticalScrollBar().maximum() > 0
        assert panel.body_win.y() + panel.body_win.height() <= avail.bottom() + 2
        bg_pos = panel.bg_btn.mapTo(panel.body_win, QPoint(0, 0))
        assert panel.body_win.rect().contains(QRect(bg_pos, panel.bg_btn.size()))

        # 靠左边缘时（右上角模式但图标太靠左导致 icon.right - 360 < 0）水平夹紧回屏幕左边缘
        panel.move(20, 90)
        panel._place_body()
        assert panel.body_win.x() >= avail.left()
    finally:
        panel.close()
        panel.deleteLater()
        app.processEvents()


def test_cursor_over_panel_uses_physical_coords_on_windows(store, tmp_path, monkeypatch):
    from lolhex.config import Settings
    from lolhex.engine import Engine
    from lolhex.ui import overlay
    from lolhex.vision import window

    _app()
    engine = Engine(Settings(), home=tmp_path, store=store)
    panel = overlay.ControlPanel(engine)
    try:
        panel.show()
        panel.toggle()
        # 有真实物理 window_rect 时优先使用 win.cursor_pos()（即使 QCursor.pos 指向别处）
        monkeypatch.setattr(window, "IS_WINDOWS", True)
        icon_id, body_id = int(panel.winId()), int(panel.body_win.winId())
        monkeypatch.setattr(window, "window_rect", lambda h: {
            icon_id: window.Rect(-100, 100, 48, 48),
            body_id: window.Rect(-412, 154, 360, 400),
        }.get(h))
        monkeypatch.setattr(overlay.QCursor, "pos", staticmethod(lambda: QPoint(-9999, -9999)))
        monkeypatch.setattr(window, "cursor_pos", lambda: (-200, 300))
        assert panel._cursor_over_panel() is True
        monkeypatch.setattr(window, "cursor_pos", lambda: (500, 500))
        assert panel._cursor_over_panel() is False

        # 无真实 window_rect 时回退到 QCursor.pos() + frameGeometry()
        monkeypatch.setattr(window, "window_rect", lambda h: None)
        monkeypatch.setattr(overlay.QCursor, "pos", staticmethod(lambda: panel.frameGeometry().center()))
        assert panel._cursor_over_panel() is True
    finally:
        panel.close()
        panel.deleteLater()


def test_mainwindow_four_cards_stretch_and_w2_scroll(store, tmp_path, monkeypatch):
    from lolhex.config import Settings
    from lolhex.engine import Engine
    from lolhex.ui import mainwindow, overlay

    app = _app()
    monkeypatch.setattr(overlay.win, "IS_WINDOWS", False)
    engine = Engine(Settings(), home=tmp_path, store=store)
    ov = overlay.Overlay(engine)
    ov.timer.stop()
    mw = mainwindow.MainWindow(engine, ov)
    for t in mw.findChildren(QTimer):
        t.stop()
    try:
        # 四选一卡片移除 minimumWidth(136)
        assert all(lab.minimumWidth() == 0 for lab in mw.offer_cards)
        # 默认 3 列可见，第 4 列 stretch == 0
        assert [mw.offer_grid.columnStretch(i) for i in range(4)] == [1, 1, 1, 0]
        # w2 外包 QScrollArea 且纵向策略 Ignored
        tab1 = mw.tabs.widget(1)
        assert isinstance(tab1, QScrollArea)
        assert tab1.sizePolicy().verticalPolicy() == QSizePolicy.Ignored
        assert tab1.widget().objectName() == "tabPage"
        assert mw.tabs.widget(2).objectName() == "tabPage"

        # 切换到 4 张卡时 4 列均为 stretch == 1
        ev4 = {
            "advice": "四选一推荐",
            "slots": [
                {"index": i, "verdict": "best" if i == 0 else "ok", "name": f"海克斯{i}", "score": 2.0 - i}
                for i in range(4)
            ],
        }
        mw._render_offer(ev4, True)
        assert [mw.offer_grid.columnStretch(i) for i in range(4)] == [1, 1, 1, 1]
        assert not mw.offer_frames[3].isHidden()

        # 切回 3 张卡时第 4 列隐藏且 stretch == 0
        ev3 = {"advice": "三选一", "slots": ev4["slots"][:3]}
        mw._render_offer(ev3, True)
        assert [mw.offer_grid.columnStretch(i) for i in range(4)] == [1, 1, 1, 0]
        assert mw.offer_frames[3].isHidden()

        # 兼容外部测试用 SimpleNamespace 静态调用 MainWindow._render_offer
        fake = SimpleNamespace(offer_advice=QLabel(), offer_cards=[QLabel() for _ in range(4)])
        mainwindow.MainWindow._render_offer(fake, ev3, True)
        assert "三选一" in fake.offer_advice.text() and fake.offer_cards[0].text()
    finally:
        mw.hide()
        mw.deleteLater()
        ov.close()
        app.processEvents()


def test_search_pick_preserves_hero_on_miss_and_avoids_completer_double_trigger(store, tmp_path, monkeypatch):
    from lolhex.config import Settings
    from lolhex.engine import Engine
    from lolhex.ui import mainwindow, overlay

    app = _app()
    monkeypatch.setattr(Engine, "_prefetch_hero", lambda *a: None)
    monkeypatch.setattr(overlay.win, "IS_WINDOWS", False)
    engine = Engine(Settings(), home=tmp_path, store=store)
    ov = overlay.Overlay(engine)
    ov.timer.stop()
    mw = mainwindow.MainWindow(engine, ov)
    for t in mw.findChildren(QTimer):
        t.stop()
    try:
        mw.show()
        engine.set_hero("17")
        mw.refresh()
        assert mw.search_feedback.isHidden()

        # 未命中时不清空当前已识别英雄，显示行内提示
        mw.search.setText("完全不存在的英雄XYZ")
        mw._search_pick()
        assert engine.state["hero_id"] == "17"
        assert not mw.search_feedback.isHidden()

        # 命中有效英雄后隐藏提示
        mw.search.setText("安妮")
        mw._search_pick()
        assert engine.state["hero_id"] == "1"
        assert mw.search_feedback.isHidden()

        # 再次触发未命中，然后清空输入框 -> 隐藏提示
        mw.search.setText("不存在999")
        mw._search_pick()
        assert not mw.search_feedback.isHidden()
        mw.search.clear()
        assert mw.search_feedback.isHidden()

        # QCompleter 弹窗选中态按方向键+回车不双触发（MainWindow & ControlPanel）
        for holder in (mw, ov.panel):
            holder._ensure_completer()
            picks = []
            orig_set = engine.set_hero
            monkeypatch.setattr(engine, "set_hero", lambda hid, o=orig_set: (picks.append(hid), o(hid)))
            comp = holder.search.completer()
            holder.search.setText("提莫")
            comp.setCompletionPrefix("提莫")
            comp.complete()
            app.processEvents()
            QTest.keyClick(comp.popup(), Qt.Key_Down)
            app.processEvents()
            QTest.keyClick(comp.popup(), Qt.Key_Return)
            app.processEvents()
            assert picks == ["17"]
            monkeypatch.setattr(engine, "set_hero", orig_set)
    finally:
        mw.hide()
        mw.deleteLater()
        ov.close()
        app.processEvents()


# ---------- 3. 暗金主题闭环 + 生命周期 + 云控/窗口/查分 + 富文本转义与局数格式 ----------


def test_theme_qss_tokens_hextech_style_lifetime_and_offer_advice_init(store, tmp_path, monkeypatch):
    from lolhex.config import Settings
    from lolhex.engine import Engine
    from lolhex.ui import mainwindow, overlay, theme

    app = _app()
    assert not hasattr(theme.HextechStyle, "_draw_down_arrow")
    assert "QToolTip" in theme.TOOLTIP_QSS
    assert "QScrollBar:vertical" in theme.SCROLLBAR_QSS
    assert theme.TOOLTIP_QSS.strip() in theme.MAIN_WINDOW_QSS
    assert theme.SCROLLBAR_QSS.strip() in theme.MAIN_WINDOW_QSS
    assert theme.TOOLTIP_QSS.strip() in theme.COMPLETER_QSS
    assert theme.SCROLLBAR_QSS.strip() in theme.COMPLETER_QSS
    assert "QMenu::indicator" in theme.MENU_QSS
    assert "QTabWidget QStackedWidget, QWidget#tabPage" in theme.MAIN_WINDOW_QSS

    # 浮窗硬性红线 + 暗金样式注入
    assert overlay.ControlPanel.PANEL_BG["standard"] == "#101318ee"
    assert overlay.ControlPanel.STYLE_BODY.startswith("QWidget#body{background:%s;")
    assert theme.TOOLTIP_QSS.strip() in overlay.ControlPanel.STYLE_BODY
    assert theme.SCROLLBAR_QSS.strip() in overlay.ControlPanel.STYLE_BODY
    assert theme.TOOLTIP_QSS.strip() in overlay.ControlPanel.BTN_STYLE
    assert overlay.HINT_BG.alpha() == 170

    # HextechStyle 单例绑定 QApplication 并在 destroyed 时重置
    st1 = theme.hextech_style()
    assert st1.parent() is app
    assert theme.hextech_style() is st1
    st1.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    app.processEvents()
    st2 = theme.hextech_style()
    assert st2 is not st1 and st2.parent() is app

    # offer_advice 初始即 RichText 与 #78879e；MainWindow 无「背景」/「底色」标签
    engine = Engine(Settings(), home=tmp_path, store=store)
    ov = overlay.Overlay(engine)
    ov.timer.stop()
    mw = mainwindow.MainWindow(engine, ov)
    for t in mw.findChildren(QTimer):
        t.stop()
    try:
        assert mw.offer_advice.textFormat() == Qt.RichText
        assert "#78879e" in mw.offer_advice.text()
        assert not any("背景" in lab.text() or "底色" in lab.text() for lab in mw.findChildren(QLabel))
    finally:
        mw.hide()
        mw.deleteLater()
        ov.close()
        app.processEvents()


def test_lifecycle_app_icon_cache_tray_and_overlay_close(store, tmp_path, monkeypatch):
    from lolhex.config import Settings
    from lolhex.engine import Engine
    from lolhex.ui import mainwindow, overlay

    app = _app()
    monkeypatch.setattr(overlay.win, "IS_WINDOWS", False)
    i1 = mainwindow.app_icon()
    i2 = mainwindow.app_icon()
    assert not i1.isNull() and i1 is i2 and mainwindow._ICON_BYTES is not None

    engine = Engine(Settings(), home=tmp_path, store=store)
    ov = overlay.Overlay(engine)
    mw = mainwindow.MainWindow(engine, ov)
    tray = mainwindow.Tray(engine, mw, ov)
    try:
        assert tray.timer.parent() is tray
        assert ov.timer.isActive()
        ov.close()
        assert not ov.timer.isActive()
        assert not ov.panel.isVisible() and not ov.badges.isVisible() and not ov.champ.isVisible()
    finally:
        tray.timer.stop()
        tray.deleteLater()
        mw.hide()
        mw.deleteLater()
        app.processEvents()


def test_cloud_popups_update_deferred_queue_offscreen_window_and_rank_normalize(store, tmp_path, monkeypatch):
    from PySide6.QtCore import QObject, Signal
    from lolhex import cloud, update
    from lolhex.config import Settings
    from lolhex.engine import Engine
    from lolhex.ui import mainwindow, overlay

    app = _app()
    monkeypatch.setattr(overlay.win, "IS_WINDOWS", False)
    engine = Engine(Settings(), home=tmp_path, store=store)
    ov = overlay.Overlay(engine)
    ov.timer.stop()
    mw = mainwindow.MainWindow(engine, ov)
    for t in mw.findChildren(QTimer):
        t.stop()
    toasts = []
    mw._toast = toasts.append
    try:
        # 1) _cloud_popups 强制更新不调用同步 update.pan_links()，直接用 cfg["downloads"]
        monkeypatch.setattr(update, "pan_links", lambda *a, **k: pytest.fail("主线程不应同步调用 pan_links"))
        manual_calls = []
        monkeypatch.setattr(mw, "_offer_manual", lambda reason, links=None: manual_calls.append((reason, links)))

        class FakeBox:
            Information = mainwindow.QMessageBox.Information
            Warning = mainwindow.QMessageBox.Warning
            AcceptRole = mainwindow.QMessageBox.AcceptRole
            RejectRole = mainwindow.QMessageBox.RejectRole

            def __init__(self, *a, **k):
                self._btns = []

            def addButton(self, text, role):
                b = SimpleNamespace(text=text, role=role)
                self._btns.append(b)
                return b

            def exec(self):
                return 0

            def clickedButton(self):
                return self._btns[0]

        monkeypatch.setattr(mainwindow, "QMessageBox", FakeBox)
        mw._cloud_popups({"min_version": "99.0.0", "downloads": {"setup": "https://pan.example/s", "portable": "https://pan.example/p"}})
        assert manual_calls == [("", {"setup": "https://pan.example/s", "portable": "https://pan.example/p"})]

        # 2) _update_found 旧 worker 仍在运行时用信号衔接而非 wait()
        class FakeWorker(QObject):
            finished = Signal()

            def isRunning(self):
                return True

            def wait(self, *a):
                pytest.fail("主线程不应调用 worker.wait()")

        fw = FakeWorker()
        mw._worker = fw
        started = []
        monkeypatch.setattr(mw, "_start_update", lambda: started.append(True))
        monkeypatch.setattr(FakeBox, "Yes", 1, raising=False)
        monkeypatch.setattr(FakeBox, "question", staticmethod(lambda *a, **k: 1), raising=False)
        mw._update_found({"version": "9.9.9", "notes": "说明"}, manual=True)
        assert started == []
        fw.finished.emit()
        app.processEvents()
        assert started == [True]
        mw._worker = None

        # 3) _notify_tick 处理 _deferred_cloud 只补跑 recheck_rank_if_newer 和 _cloud_popups，不重复上传日志
        uploads, popups, rechecks = [], [], []
        monkeypatch.setattr(mw, "_upload_logs", lambda cfg: uploads.append(cfg))
        monkeypatch.setattr(mw, "_cloud_popups", lambda cfg: popups.append(cfg))
        monkeypatch.setattr(mw, "recheck_rank_if_newer", lambda cfg: (rechecks.append(cfg), False)[1])
        phase = {"phase": "ingame"}
        monkeypatch.setattr(engine, "snapshot", lambda: dict(phase))
        cfg = cloud._merge({"notice": {"id": "n1", "text": "公告"}})
        mw._apply_cloud(cfg)
        assert len(popups) == 0 and mw._deferred_cloud is cfg
        mw._enqueue_toast("提示一")
        mw._enqueue_toast("提示二")
        phase["phase"] = "lobby"
        before_uploads = len(uploads)
        mw._notify_tick()
        assert len(uploads) == before_uploads  # 不重复启动日志上传
        assert len(popups) == 1 and len(rechecks) == 2
        assert toasts == ["提示一", "提示二"]  # 列表队列不互相覆盖

        # 4) show_and_raise 把屏外窗口拉回可见区
        avail = QRect(0, 0, 1280, 720)
        monkeypatch.setattr(mw, "screen", lambda: SimpleNamespace(availableGeometry=lambda: avail))
        monkeypatch.setattr(QApplication, "screens", staticmethod(lambda: [SimpleNamespace(availableGeometry=lambda: avail)]))
        mw.move(5000, 5000)
        mw.show_and_raise()
        app.processEvents()
        assert avail.intersects(mw.frameGeometry())

        # 5) _rank_done 使用 rank.normalize 保存 riot_id
        mw._rank_done(" \u2066提莫\u2069 ＃ 12345 ", {
            "as_of": "2026-10-22",
            "results": [{"band": "high", "band_name": "前 5%", "top": 0.03, "region_name": "艾欧尼亚", "games": 50}],
        }, silent=True)
        assert engine.settings.riot_id == "提莫#12345"

        # 6) _apply_cloud_settings 改 smoothing_games 时触发 engine._reevaluate
        reevals = []
        monkeypatch.setattr(engine, "_reevaluate", lambda: reevals.append(1))
        cfg_sm = cloud._merge({"settings": [{"id": "sm1", "force": {"smoothing_games": 500}}]})
        monkeypatch.setattr(cloud, "get", lambda: cfg_sm)
        mw._apply_cloud_settings(cfg_sm)
        assert engine.settings.smoothing_games == 500 and reevals == [1]
    finally:
        mw.hide()
        mw.deleteLater()
        ov.close()
        app.processEvents()


def test_richtext_escaping_and_data_status_match_formatting(store, tmp_path, monkeypatch):
    from lolhex.config import Settings
    from lolhex.engine import Engine
    from lolhex.ui import buildview, mainwindow, overlay
    from lolhex.ui.data_status import data_status_html

    # data_status 局数格式：0 < matches < 10000 显示精确局数，>= 10000 显示万局，0 不显示 0 万局
    assert "3,250 局" in data_status_html({"dataset": True, "dataset_patch": "16.20", "dataset_matches": 3250})
    assert "12 万局" in data_status_html({"dataset": True, "dataset_patch": "16.20", "dataset_matches": 120000})
    assert "万局" not in data_status_html({"dataset": True, "dataset_patch": "16.20", "dataset_matches": 0})
    assert "&lt;b&gt;活动&lt;/b&gt;" in data_status_html({
        "dataset": True, "dataset_patch": "16.20", "event_fallback": True, "event_label": "<b>活动</b>",
    })

    # buildview 转义装备与召唤师技能名
    out = "".join(buildview.lines({
        "summoners": [{"spells": [{"id": "4", "name": "<闪现&>"}], "win": 0.5, "pick": 0.2}],
        "builds": {"core": [{"items": [{"id": "1", "name": "<影焰>"}], "win": 0.55}]},
    }, None, True))
    assert "&lt;闪现&amp;&gt;" in out and "&lt;影焰&gt;" in out
    assert "<闪现&>" not in out and "<影焰>" not in out

    # champ_select_summary、MainWindow 与 ControlPanel 转义英雄/海克斯名
    cs_html = overlay.champ_select_summary({
        "mine": "17",
        "team": [{"hero_id": "17", "name": "<提莫>", "grade": "S", "win": 0.52}],
        "bench": [{"hero_id": "1", "name": "<安妮&>", "grade": "S", "win": 0.55}],
    })
    assert "&lt;提莫&gt;" in cs_html and "&lt;安妮&amp;&gt;" in cs_html

    app = _app()
    engine = Engine(Settings(), home=tmp_path, store=store)
    ov = overlay.Overlay(engine)
    ov.timer.stop()
    mw = mainwindow.MainWindow(engine, ov)
    for t in mw.findChildren(QTimer):
        t.stop()
    try:
        mw._render_offer({
            "advice": "<首选>",
            "slots": [{"index": 0, "verdict": "best", "name": "<虚幻&武器>", "tier": "S", "score": 2.0}],
        }, True)
        assert "&lt;首选&gt;" in mw.offer_advice.text()
        assert "&lt;虚幻&amp;武器&gt;" in mw.offer_cards[0].text()
    finally:
        mw.hide()
        mw.deleteLater()
        ov.close()
        app.processEvents()


# ---------- 4. 打包交付、卸载自启与离线自检加固 ----------


def test_gui_selftest_extended_checks_without_settings_or_network(tmp_path, monkeypatch, no_network):
    from lolhex import config, gui_selftest

    monkeypatch.setattr(config.Settings, "load", classmethod(lambda cls, *a, **k: pytest.fail("自检不应调用 Settings.load()")))
    report_path = tmp_path / "selftest.json"
    code = gui_selftest.run(str(report_path))
    data = json.loads(report_path.read_text(encoding="utf-8"))
    assert code == 0, data
    for key in ("success", "version", "qt", "platform", "network_class", "gui_ok",
                "ocr_text", "ocr_score", "ocr_lines", "ocr_ok",
                "icon_ok", "theme_ok", "ipc_ok", "deps_ok"):
        assert key in data
    assert data["success"] is True and data["gui_ok"] is True and data["ocr_ok"] is True
    assert data["icon_ok"] is True and data["theme_ok"] is True and data["ipc_ok"] is True and data["deps_ok"] is True


def test_packaging_scripts_spec_and_iss_contracts():
    # 1) LolHex.iss 卸载路径隔离清自启
    iss = (ROOT / "packaging" / "LolHex.iss").read_text(encoding="utf-8")
    assert "procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);" in iss
    assert "usPostUninstall" in iss
    assert r"Software\Microsoft\Windows\CurrentVersion\Run" in iss
    assert "RegDeleteValue" in iss and "{app}\\AramHex.exe" in iss

    # 2) build.ps1 try/finally 保证 _build.py 必删 + 无 BOM UTF-8
    build_ps = (ROOT / "packaging" / "build.ps1").read_text(encoding="utf-8")
    assert "finally {" in build_ps and "Remove-Item -LiteralPath $buildInfo" in build_ps
    assert "[IO.File]::WriteAllText" in build_ps
    assert "[Text.UTF8Encoding]::new($false)" in build_ps

    # 3) test-installer.ps1 兼容 PS5.1/7（无 -Encoding utf8NoBOM）并测路径隔离清自启
    test_ps = (ROOT / "packaging" / "test-installer.ps1").read_text(encoding="utf-8")
    assert "utf8NoBOM" not in test_ps
    assert "[IO.File]::WriteAllText" in test_ps
    assert "Software\\Microsoft\\Windows\\CurrentVersion\\Run" in test_ps
    assert "Uninstall did not remove matching Run autostart value" in test_ps
    assert "Uninstall removed unrelated Run autostart value" in test_ps

    # PowerShell 语法解析校验（不执行脚本）
    for ps_file in ("build.ps1", "test-installer.ps1"):
        p = str(ROOT / "packaging" / ps_file)
        cmd = (
            f"$errors = $null; "
            f"[void][System.Management.Automation.Language.Parser]::ParseFile('{p}', [ref]$null, [ref]$errors); "
            f"if ($errors.Count -gt 0) {{ $errors | ForEach-Object {{ Write-Error $_.Message }}; exit 1 }}"
        )
        res = subprocess.run(["powershell", "-NoProfile", "-Command", cmd], capture_output=True, text=True)
        assert res.returncode == 0, f"{ps_file} 语法错误: {res.stderr}"

    # 4) lolhex.spec: VSVersionInfo 与 DROP_BINARIES 精确检查
    spec_text = (ROOT / "packaging" / "lolhex.spec").read_text(encoding="utf-8")
    assert "VSVersionInfo(" in spec_text
    assert "version=version_info" in spec_text
    assert "filevers=" in spec_text and "prodvers=" in spec_text
    assert '"ProductName"' in spec_text and '"FileDescription"' in spec_text

    expected_drops = [
        "Qt6Svg.dll", "iconengines/qsvgicon.dll", "imageformats/qsvg.dll",
        "imageformats/qjpeg.dll", "imageformats/qwebp.dll", "imageformats/qtiff.dll",
        "imageformats/qicns.dll", "imageformats/qgif.dll", "imageformats/qtga.dll",
        "imageformats/qwbmp.dll", "plugins/tls/", "plugins/networkinformation/",
        "platforms/qoffscreen.dll", "platforms/qminimal.dll", "generic/qtuiotouchplugin.dll",
        "PIL/_webp.", "PIL/_imagingcms.", "PIL/_imagingtk.",
    ]
    for item in expected_drops:
        assert f'"{item}"' in spec_text
    # 确认关键保留项绝不在 DROP_BINARIES 中
    drop_block = re.search(r"DROP_BINARIES\s*=\s*\((.*?)\)", spec_text, re.S).group(1)
    for keep in ("qico.dll", "Qt6Network", "_imagingft", "qwindows.dll", ".onnx"):
        assert keep.lower() not in drop_block.lower()
