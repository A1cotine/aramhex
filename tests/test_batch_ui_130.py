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


def _wcag_contrast(hex1: str, hex2: str) -> float:
    def _lum(hx: str) -> float:
        hx = hx.lstrip("#")
        rgb = []
        for i in (0, 2, 4):
            c = int(hx[i:i + 2], 16) / 255.0
            rgb.append(c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4)
        return 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]
    l1, l2 = sorted((_lum(hex1), _lum(hex2)), reverse=True)
    return (l1 + 0.05) / (l2 + 0.05)


def test_theme_progress_contrast_disabled_palette_menus_and_dead_cleanup(qapp):
    import re
    from lolhex.ui import overlay, theme

    css = theme.stylesheet()
    m = re.search(r"QMainWindow#main QProgressBar::chunk\s*\{([^}]*)\}", css)
    assert m is not None
    stops = re.findall(r"#[0-9a-fA-F]{6}", m.group(1))
    assert len(stops) >= 2
    for bg in ["#0a0f18", *stops]:
        assert _wcag_contrast("#f3ebd8", bg) >= 5.5, (bg, _wcag_contrast("#f3ebd8", bg))

    for pal in (theme.palette(), overlay._overlay_palette()):
        for role in (QPalette.Text, QPalette.ButtonText, QPalette.WindowText):
            assert pal.color(QPalette.Disabled, role) == QColor("#5b677a")
        for role in (QPalette.Light, QPalette.Midlight, QPalette.Mid, QPalette.Dark, QPalette.Shadow):
            assert pal.color(role).lightness() < 80

    for snippet in (
        "QMainWindow#main QMenu, QDialog QMenu",
        "QMainWindow#main QMenu::item:selected",
        "QMainWindow#main QMenu::item:disabled",
        "QMainWindow#main QMenu::separator",
        "QDialog QScrollBar:vertical",
        'QMainWindow#main QPushButton[ghost="true"]:pressed',
        'QMainWindow#main QPushButton[ghost="true"]:disabled',
        'QMainWindow#main QPushButton[chip="true"]:pressed',
        'QMainWindow#main QPushButton[chip="true"]:disabled',
        "QMainWindow#main QCheckBox:disabled",
    ):
        assert snippet in css

    assert not any(hasattr(theme, name) for name in ("BAD", "OK_BLUE", "PRISMATIC"))
    assert "QMainWindow#main QFrame#card" not in css

    assert overlay.ControlPanel.PANEL_BG["standard"] == "#101318ee"
    assert overlay.ControlPanel.STYLE_BODY.startswith("QWidget#body{background:%s;")
    assert "QMenu{" in overlay.ControlPanel.STYLE_BODY
    assert overlay.HINT_BG.alpha() == 170


def test_mainwindow_status_word_wrap_and_zero_scroll_settings(ui_env):
    mw, _, _, app = ui_env
    assert mw.status.wordWrap() is True
    mw.show()
    mw.resize(700, 820)
    mw.status.setText(
        "<span style='color:#9aa8be'>状态：</span>对局中<br>"
        "<span style='color:#9aa8be'>海克斯识别：</span>扫描中 · "
        "<span style='color:#ff7a6b'>游戏可能是全屏模式，无法识别。请在游戏内设置-窗口模式中选择无边框/窗口。</span><br>"
        "<span style='color:#9aa8be'>数据：</span>全体 · 16.22 版本 · 109 万局 · 截至 10-22 · 游戏已更新到 16.23，统计数据还没更新"
    )
    mw.tabs.setCurrentIndex(2)
    for _ in range(5):
        app.processEvents()
    assert mw.centralWidget().horizontalScrollBar().maximum() == 0
    mw.resize(667, 424)
    for _ in range(5):
        app.processEvents()
    assert mw.centralWidget().horizontalScrollBar().maximum() == 0


@pytest.mark.source
def test_source_mode_ui_experience_help_dialog_and_skip_idle_workers(ui_env, monkeypatch, caplog):
    import logging
    from lolhex import official
    from lolhex.ui import mainwindow

    mw, _, eng, app = ui_env
    assert not official.available() and not official.updatable()

    mw.show()
    mw.resize(700, 820)
    mw.tabs.setCurrentIndex(2)
    for _ in range(5):
        app.processEvents()

    # 设置页：保留 rank_input 可见但禁用，btn_rank 禁用且无 primary 态，rank_result 柔和提示
    assert mw.rank_input.isVisible() and not mw.rank_input.isEnabled()
    assert not mw.btn_rank.isEnabled() and mw.btn_rank.property("primary") is not True
    assert "开源自构建版本不含在线查分服务，请在上方「分段」下拉框手动选择参考分段" in mw.rank_result.text()
    form = mw.tabs.widget(2).findChild(QtWidgets.QScrollArea)
    assert form.verticalScrollBar().maximum() == 0

    # refresh_rank_if_stale 与 check_update(manual=False) 跳过空转线程
    eng.settings.riot_id = "提莫#1"
    eng.settings.my_rank = {"queried_at": 0}
    rank_started = []
    monkeypatch.setattr(mw, "_query_rank", lambda *a, **k: rank_started.append(True))
    mw.refresh_rank_if_stale()
    assert rank_started == []

    started_workers = []

    class SpyWorker:
        def __init__(self, mode, **kw):
            self.mode = mode
            self.found = SimpleNamespace(connect=lambda fn: None)
            self.cloud = SimpleNamespace(connect=lambda fn: None)
            self.data_done = SimpleNamespace(connect=lambda fn: None)
            self.uptodate = SimpleNamespace(connect=lambda fn: None)
            self.failed = SimpleNamespace(connect=lambda fn: None)
            self.finished = SimpleNamespace(connect=lambda fn: None)

        def isRunning(self):
            return False

        def start(self):
            started_workers.append(self.mode)

    monkeypatch.setattr(mainwindow, "UpdateWorker", SpyWorker)
    mw.check_update(manual=False)
    assert started_workers == []
    mw.check_update(manual=True)
    assert started_workers == ["check"]

    # _check_failed 在 own_build 时走 INFO 而非 WARNING
    class QuietBox:
        Information, Warning, ActionRole, RejectRole = 1, 2, 3, 4

        def __init__(self, *a, **k):
            pass

        def addButton(self, *a):
            return object()

        def exec(self):
            return 0

        def clickedButton(self):
            return None

    monkeypatch.setattr(mainwindow, "QMessageBox", QuietBox)
    with caplog.at_level(logging.INFO, logger="lolhex.ui.mainwindow"):
        mw._check_failed("not official")
    assert any(r.levelno == logging.INFO and "非官方安装包" in r.getMessage() for r in caplog.records)
    assert not any(r.levelno >= logging.WARNING and "检查更新失败" in r.getMessage() for r in caplog.records)

    # 帮助按钮 Tooltip 与内置暗金 QDialog
    assert mw.btn_dash.toolTip()
    dlg = mw._build_help_dialog()
    try:
        texts = " ".join(lab.text() for lab in dlg.findChildren(QtWidgets.QLabel))
        btns = [b.text() for b in dlg.findChildren(QtWidgets.QPushButton)]
        assert "无边框" in texts and "浮窗" in texts and "手动选择英雄" in texts and "分段" in texts
        assert "前往 GitHub" in btns and "关闭" in btns
        opened_urls = []
        monkeypatch.setattr(mainwindow.webbrowser, "open", opened_urls.append)
        gh_btn = next(b for b in dlg.findChildren(QtWidgets.QPushButton) if b.text() == "前往 GitHub")
        gh_btn.click()
        assert opened_urls == [mainwindow.HOMEPAGE]
    finally:
        dlg.close()
        dlg.deleteLater()

    opened_help = []
    monkeypatch.setattr(mainwindow.webbrowser, "open", opened_help.append)
    exec_seen = []
    monkeypatch.setattr(QtWidgets.QDialog, "exec", lambda self: (exec_seen.append(self.windowTitle()), 0)[1])
    mw._open_help()
    assert exec_seen == ["使用帮助"] and opened_help == []


def test_sync_data_now_deferred_reason_and_offer_manual_buttons(ui_env, monkeypatch):
    from lolhex.ui import mainwindow

    mw, _, eng, _ = ui_env
    st = eng.store
    monkeypatch.setattr(st, "sync_data", lambda **k: False)
    monkeypatch.setattr(st, "sync_official", lambda **k: False, raising=False)
    monkeypatch.setattr(st, "sync_error", None, raising=False)

    st.sync_deferred_reason = "hold"
    msg_hold = mw._sync_data_now()
    assert "对局中" in msg_hold and "已是最新" not in msg_hold

    st.sync_deferred_reason = "busy"
    msg_busy = mw._sync_data_now()
    assert "后台正在同步" in msg_busy and "已是最新" not in msg_busy

    st.sync_deferred_reason = None
    msg_ok = mw._sync_data_now()
    assert "统计数据已是最新" in msg_ok

    # _offer_manual: pan 为空时不添加重复的「网盘下载」
    seen_buttons = []

    class CaptureBox:
        Information, AcceptRole, ActionRole, RejectRole = 1, 2, 3, 4

        def __init__(self, *a, **k):
            self._btns = []

        def addButton(self, label, role):
            b = (label, role)
            self._btns.append(label)
            return b

        def setDefaultButton(self, btn):
            pass

        def exec(self):
            seen_buttons.append(list(self._btns))
            return 0

        def clickedButton(self):
            return None

    monkeypatch.setattr(mainwindow, "QMessageBox", CaptureBox)
    monkeypatch.setattr(mainwindow, "is_portable", lambda: False)
    mw._offer_manual("下载失败", {})
    mw._offer_manual("下载失败", {"setup": "https://pan.example/s"})
    assert "网盘下载" not in seen_buttons[0] and len(seen_buttons[0]) == 2
    assert "网盘下载" in seen_buttons[1] and len(seen_buttons[1]) == 3


def test_data_status_patch_tuple_comparison():
    from lolhex.ui.data_status import data_status_html

    # 开源版数据超前不倒挂误报
    assert "还没更新" not in data_status_html({"dataset": True, "patch": "16.23", "dataset_patch": "16.24"})
    assert "还没更新" not in data_status_html({"dataset": True, "patch": "16.22", "dataset_patch": "16.22.0"})
    # 游戏版本真正高于统计数据时正常提示（含两位小数版本号）
    assert "游戏已更新到 16.22，统计数据还没更新" in data_status_html(
        {"dataset": True, "patch": "16.22", "dataset_patch": "16.21"}
    )
    assert "游戏已更新到 16.10，统计数据还没更新" in data_status_html(
        {"dataset": True, "patch": "16.10", "dataset_patch": "16.9"}
    )


def test_control_panel_place_body_no_stale_lock_upward_popup_and_reactive_updates(ui_env, monkeypatch):
    from lolhex.vision import window

    _, ov, _, app = ui_env
    p = ov.panel
    monkeypatch.setattr(window, "IS_WINDOWS", False)
    avail = QRect(0, 0, 800, 500)
    monkeypatch.setattr(p, "_available_work_logical", lambda: avail)
    p.show()
    p.move(740, 20)
    p.expanded = True

    # 长 → 短 → 长连续切换，高度不滞后锁死
    p.info.setText("<br>".join([f"第 {i} 行内容" for i in range(40)]))
    p._place_body()
    app.processEvents()
    h_long = p.body_win.height()
    p.info.setText("短内容")
    p._place_body()
    app.processEvents()
    h_short = p.body_win.height()
    assert h_short < h_long
    p.info.setText("<br>".join([f"恢复长内容 {i}" for i in range(40)]))
    p._place_body()
    app.processEvents()
    assert p.body_win.height() > h_short

    # 真实窗口尺寸被外力改偏离时，_body_place_key 不跳过并恢复目标尺寸
    expected_h = p.body_win.height()
    p.body_win.resize(360, 120)
    p._place_body()
    assert p.body_win.height() == expected_h

    # 靠屏底展开：下方空间不足且上方更充裕 -> 自动向上弹出且不遮挡图标
    p.move(740, 420)
    p.info.setText("<br>".join([f"底部展开行 {i}" for i in range(25)]))
    p._place_body()
    app.processEvents()
    assert p.body_win.y() + p.body_win.height() <= p.y() - 4
    assert p.body.rect().contains(p.bg_btn.geometry())

    # 物理路径不硬截断 bw.height() 切掉底部 bg_btn
    monkeypatch.setattr(window, "IS_WINDOWS", True)
    placed_rects = []
    icon_rect = window.Rect(740, 20, 48, 48)
    body_rect = [None]
    monkeypatch.setattr(window, "window_rect", lambda h: icon_rect if h == int(p.winId()) else body_rect[0])

    def _set_rect(h, r):
        if h == int(p.body_win.winId()):
            placed_rects.append(r)
            body_rect[0] = r

    monkeypatch.setattr(window, "set_window_rect", _set_rect)
    monkeypatch.setattr(window, "add_companion", lambda *a: None)
    monkeypatch.setattr(p, "_available_work_physical", lambda ic, k: window.Rect(0, 0, 800, 320))
    monkeypatch.setattr(p, "devicePixelRatioF", lambda: 1.0)
    p._body_place_key = None
    p._place_body()
    assert placed_rects and placed_rects[-1].height == p.body_win.height()
    assert p.body.rect().contains(p.bg_btn.geometry())

    # 模拟物理窗口尺寸偏离目标时，缓存键不跳过
    body_rect[0] = window.Rect(placed_rects[-1].left, placed_rects[-1].top, 360, 80)
    before_count = len(placed_rects)
    p._place_body()
    assert len(placed_rects) == before_count + 1

    # _set_candidates / search_feedback 变更同步触发 _place_body
    calls = []
    monkeypatch.setattr(p, "_place_body", lambda: calls.append(True))
    p._set_candidates([{"id": "17", "name": "提莫"}])
    assert len(calls) == 1
    p.search.setText("根本不存在xyz")
    p._search_pick()
    assert len(calls) == 2 and not p.search_feedback.isHidden()
    p.search.setText("")
    assert len(calls) == 3 and p.search_feedback.isHidden()


def test_multimonitor_scale_champ_layer_badge_pixels_and_four_edge_fit(ui_env, monkeypatch):
    from lolhex.ui import overlay
    from lolhex.vision import window

    _, ov, eng, _ = ui_env
    p = ov.panel
    # 多屏混合缩放：monitor_scale 正常值与异常回退
    monkeypatch.setattr(window, "IS_WINDOWS", True)
    monkeypatch.setattr(p, "devicePixelRatioF", lambda: 1.0)
    monkeypatch.setattr(window, "monitor_scale", lambda rect: 1.5, raising=False)
    rect = window.Rect(2560, 0, 1920, 1080)
    p.corner = "top-right"
    # 1.5x 缩放下右上角按需热区应以 1.5 换算
    monkeypatch.setattr(window, "cursor_pos", lambda: (rect.right - round(32 * 1.5), rect.top + round(110 * 1.5)))
    p._ingame_since, p._pin_over = 0.0, True
    assert p.button_needed(eng.snapshot(), rect, True) is True

    monkeypatch.setattr(window, "monitor_scale", lambda rect: float("nan"), raising=False)
    assert p._scale_for(rect) == 1.0
    monkeypatch.setattr(window, "monitor_scale", lambda rect: (_ for _ in ()).throw(RuntimeError("boom")), raising=False)
    assert p._scale_for(rect) == 1.0

    # ChampSelectLayer 拖动/变缩放立即重绘 + hideEvent 清缓存
    champ = ov.champ
    monkeypatch.setattr(window, "IS_WINDOWS", False)
    updates = []
    monkeypatch.setattr(champ, "update", lambda *a: updates.append(True))
    cs = {"mine": "17", "bench": [], "team": [], "cards": []}
    champ.update_from({"champ_select": cs, "settings": {}}, window.Rect(0, 0, 1280, 720))
    champ.update_from({"champ_select": cs, "settings": {}}, window.Rect(0, 0, 1280, 720))
    assert len(updates) == 1
    champ.update_from({"champ_select": cs, "settings": {}}, window.Rect(200, 100, 1280, 720))
    assert len(updates) == 2
    champ.hide()
    assert champ.cs is None and champ._painted_geo is None

    # BadgeLayer 像素字号防系统辅助文本放大
    assert ov.badges._f_big.pixelSize() == 16
    assert ov.badges._f_small.pixelSize() == 12
    assert ov.badges._f_small_bold.pixelSize() == 12
    assert ov.badges._f_hint_title.pixelSize() == 12

    # _Layer._place() 同时回缩左/上/右/下四边溢出
    lay = overlay.BadgeLayer()
    state = {"rect": window.Rect(0, 0, 10, 10)}
    placed = []
    monkeypatch.setattr(window, "IS_WINDOWS", True)
    monkeypatch.setattr(window, "window_rect", lambda h: state["rect"])
    monkeypatch.setattr(window, "dpi_info", lambda *a: "")

    def _mock_set(h, r):
        placed.append(r)
        if len(placed) == 1:
            # 模拟四边各溢出 2 像素
            state["rect"] = window.Rect(r.left - 2, r.top - 2, r.width + 4, r.height + 4)
        else:
            state["rect"] = r

    monkeypatch.setattr(window, "set_window_rect", _mock_set)
    lay.winId = lambda: 99
    target = window.Rect(100, 100, 800, 600)
    lay._place(target)
    assert placed[-1] == window.Rect(102, 102, 796, 596)
    lay.close()


def test_quit_chain_shutdown_welcome_queue_cache_keys_rank_busy_and_hotkey_restore(ui_env, monkeypatch):
    from PySide6.QtCore import QThread
    from PySide6.QtGui import QKeySequence
    from lolhex.ui import mainwindow

    mw, ov, eng, app = ui_env
    tray = mainwindow.Tray(eng, mw, ov)
    tray.timer.stop()

    # 浮窗「退出助手」链接调用注入的 tray.quit 回调
    quit_calls = []
    monkeypatch.setattr(tray, "quit", lambda: quit_calls.append("tray.quit"))
    ov.panel.on_quit = tray.quit
    ov.panel._link("quit")
    assert quit_calls == ["tray.quit"]

    # MainWindow.shutdown() 停全部定时器并脱离仍在运行的线程
    class FakeRunningThread(QThread):
        def __init__(self, parent=None):
            super().__init__(parent)
            self._running = True

        def isRunning(self):
            return self._running

    mw.timer.start(1000)
    mw._update_timer.start(1000)
    mw._notify_timer.start(1000)
    fake_w = FakeRunningThread(mw)
    mw._worker = fake_w
    mw.shutdown()
    assert not mw.timer.isActive() and not mw._update_timer.isActive() and not mw._notify_timer.isActive()
    assert mw._worker is None and fake_w.parent() is None
    fake_w._running = False
    if fake_w in mainwindow._DETACHED_THREADS:
        mainwindow._DETACHED_THREADS.remove(fake_w)
    fake_w.deleteLater()

    # 首次欢迎弹窗并入 _notify_tick() 空闲队列，期间持有 _popup_open
    popups = []
    popup_open_during = []

    def _fake_info(parent, title, text):
        popups.append((title, text))
        popup_open_during.append(mw._popup_open)

    monkeypatch.setattr(mainwindow.QMessageBox, "information", staticmethod(_fake_info))
    eng.settings.seen_welcome = False
    mw.schedule_welcome(delay_ms=10_000)
    mw._welcome_timer.stop()
    # 对局中不弹
    eng._set(phase="ingame")
    mw._notify_tick()
    assert popups == [] and not eng.settings.seen_welcome
    # 主窗口隐藏或最小化时不弹
    eng._set(phase="lobby")
    mw.hide()
    mw._notify_tick()
    assert popups == []
    # 主窗口可见且空闲时弹出一次，期间 _popup_open == True
    mw.show()
    app.processEvents()
    mw._notify_tick()
    assert len(popups) == 1 and popups[0][0] == "使用前"
    assert popup_open_during == [True] and mw._popup_open is False
    assert eng.settings.seen_welcome is True
    mw._notify_tick()
    assert len(popups) == 1

    # MainWindow 与 ControlPanel 缓存键感知 id(d) 与 hero_brief 评级三元组变化
    eng._set(phase="client", hero_id="17")
    brief_val = [{"grade": "A", "rank": 10, "total": 160}]
    monkeypatch.setattr(eng, "hero_brief", lambda hid: dict(brief_val[0]))
    ov.panel.expanded = True
    ov.panel.show()
    mw.refresh()
    ov.panel.update_from(eng.snapshot())
    assert "评级 A" in mw.hero_label.text() and "评级 A" in ov.panel.hero_label.text()
    old_mw_key, old_ov_key = mw._panel_hero, ov.panel._render_key
    brief_val[0] = {"grade": "S", "rank": 1, "total": 160}
    mw.refresh()
    ov.panel.update_from(eng.snapshot())
    assert mw._panel_hero != old_mw_key and ov.panel._render_key != old_ov_key
    assert "评级 S" in mw.hero_label.text() and "评级 S" in ov.panel.hero_label.text()

    # 即使 revision 字段相同，hero_panel 返回新 dict 对象（id(d) 变化）也必须打破缓存
    orig_panel = eng.hero_panel("17")
    clone_panel = dict(orig_panel)
    monkeypatch.setattr(eng, "hero_panel", lambda hid: clone_panel if hid == "17" else None)
    prev_mw_key, prev_ov_key = mw._panel_hero, ov.panel._render_key
    mw.refresh()
    ov.panel.update_from(eng.snapshot())
    assert mw._panel_hero != prev_mw_key and ov.panel._render_key != prev_ov_key

    # 静默查分运行中手动点「查询」给予反馈
    mw._rank_worker = SimpleNamespace(isRunning=lambda: True)
    mw._query_rank(silent=False)
    assert "正在后台查询中" in mw.rank_result.text()
    mw._rank_worker = None

    # 快捷键被拒时恢复输入框为原设置值
    eng.settings.overlay_hotkey = "Ctrl+Alt+H"
    mw.set_hotkey.blockSignals(True)
    mw.set_hotkey.setKeySequence(QKeySequence("Ctrl+Alt+H"))
    mw.set_hotkey.blockSignals(False)
    mw.set_hotkey.setKeySequence(QKeySequence("F8"))
    assert "Ctrl 或 Alt" in mw.hotkey_status.text()
    assert mw.set_hotkey.keySequence().toString(QKeySequence.PortableText) == "Ctrl+Alt+H"

    tray._cleanup_menu()


def test_p2_buildview_uri_and_autostart_validation(monkeypatch, tmp_path):
    import sys
    from lolhex.ui import autostart, buildview

    # buildview 清理死常量 SEP/GREEN，含 #/? 路径转 file:// URI，普通路径仍兼容既有契约
    assert not hasattr(buildview, "SEP") and not hasattr(buildview, "GREEN")
    special = str(tmp_path / "dir#1" / "item?2.png")
    html_special = buildview.item(SimpleNamespace(local=lambda *a: special), {"id": "3089", "name": "帽子"}, 24)
    assert 'src="file:///' in html_special and "%23" in html_special and "%3F" in html_special
    html_plain = buildview.item(SimpleNamespace(local=lambda *a: "C:/cache/item_3089.png"), {"id": "3089", "name": "帽子"}, 24)
    assert '<img src="C:/cache/item_3089.png"' in html_plain

    # autostart._command 仅替换文件名（大小写无关、不误伤父目录）
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setattr(sys, "executable", r"C:\python.exe\Python.exe")
    cmd = autostart._command()
    assert cmd == r'"C:\python.exe\pythonw.exe" -m lolhex --minimized'

    # autostart.is_enabled 校验注册表目标命令指向当前程序路径
    reg_val = [r'"C:\other\AramHex.exe" --minimized']

    class FakeKey:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    fake_winreg = SimpleNamespace(
        HKEY_CURRENT_USER=1,
        OpenKey=lambda *a: FakeKey(),
        QueryValueEx=lambda k, n: (reg_val[0], 1),
    )
    monkeypatch.setitem(sys.modules, "winreg", fake_winreg)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", r"C:\AramHex\AramHex.exe")
    assert autostart.is_enabled() is False
    reg_val[0] = r'"c:\aramhex\aramhex.exe" --minimized'
    assert autostart.is_enabled() is True


@pytest.mark.parametrize("is_official,expected_word", [(True, "官网"), (False, "下载页")])
def test_overlay_run_rollback_incomplete_text_and_welcome_schedule(tmp_path, monkeypatch, qapp, is_official, expected_word):
    from lolhex import official
    from lolhex.config import Settings
    from lolhex.engine import Engine
    from lolhex.ui import mainwindow, overlay

    monkeypatch.setenv("ARAMHEX_HOME", str(tmp_path))
    monkeypatch.setattr(official, "available", lambda: is_official)
    monkeypatch.setattr(overlay.single_instance, "acquire", lambda *a, **k: True)
    monkeypatch.setattr(overlay, "SINGLE_INSTANCE", f"aramhex-test-{id(tmp_path)}-{is_official}")
    monkeypatch.setattr(QtWidgets.QApplication, "exec", lambda self: 0)
    monkeypatch.setattr(Engine, "start", lambda self: None)
    monkeypatch.setattr(mainwindow.MainWindow, "check_update", lambda self, manual=False: None)
    monkeypatch.setattr(mainwindow.MainWindow, "refresh_rank_if_stale", lambda self: None)
    monkeypatch.setattr(overlay.patch, "take_failure", lambda: "boom")
    monkeypatch.setattr(overlay.patch, "rollback_incomplete", lambda: True)

    welcomes = []
    toasts = []
    monkeypatch.setattr(mainwindow.MainWindow, "schedule_welcome", lambda self, delay_ms=1200: welcomes.append(delay_ms))
    monkeypatch.setattr(mainwindow.Tray, "showMessage", lambda self, title, text, *a: toasts.append(text))

    s = Settings.load(tmp_path / "config.json")
    s.check_data_updates = False
    s.seen_welcome = False
    assert overlay.run(lambda: Engine(s), minimized=True) == 0
    assert welcomes == [1200]
    assert any(f"请到{expected_word}重新下载安装。" in msg for msg in toasts)
    # 清理 _keep 避免残留定时器/窗口
    app = QtWidgets.QApplication.instance()
    if app is not None and hasattr(app, "_keep"):
        ov, mw, tray, server = app._keep
        tray.timer.stop()
        tray._cleanup_menu()
        mw.shutdown()
        ov.close()
        server.close()
        delattr(app, "_keep")
        app.processEvents()
