"""主界面与系统托盘。

- 主窗口：数据状态、当前英雄（识别结果/候选/搜索手动选）、英雄评级与出装加点、当前三选一推荐、设置。
- 关闭主窗口只是隐藏到托盘；退出要在托盘菜单里点「退出」。
- 托盘：双击打开主界面；右键菜单。
"""

from __future__ import annotations

import logging
import os
import random
import threading
import webbrowser
from html import escape
from importlib import resources

from PySide6.QtCore import QModelIndex, QObject, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QAction, QCursor, QIcon, QKeySequence, QPixmap
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog, QFrame, QGridLayout,
                               QHBoxLayout, QKeySequenceEdit, QLabel, QLineEdit, QMainWindow, QMenu, QMessageBox, QProgressBar, QScrollArea,
                               QPushButton, QSizePolicy, QSystemTrayIcon, QTabWidget, QToolTip, QVBoxLayout, QWidget)

from .. import DATA_HOMEPAGE, HOMEPAGE, __version__, cloud, cloudsettings, i18n, logupload, official, patch, rank, recommend, update
from ..config import is_portable
from ..vision import window as win
from ..data.public import BANDS, norm_band
from . import autostart, buildview, theme
from .badgepos import POSITIONS as BADGE_POSITIONS, BadgePosPreview
from .data_status import data_status_html
from .herosearch import hero_completer

RARITY_CN = {"silver": "白银", "gold": "黄金", "prismatic": "棱彩"}
RARITY_COLOR = {"silver": "#b9c4d6", "gold": "#f0d68a", "prismatic": "#c89bff"}
GRADE_HEX = {"S": "#f0d68a", "A": "#5fd38d", "B": "#62a8ff", "C": "#b8c4d6", "D": "#ff7a6b"}
# 云控强制设置时提示用的名字
SETTING_NAMES = {"idle_ocr_guard": "空闲时减少识别开销", "overlay_on_demand": "对局中按需显示浮窗按钮", "show_winrate": "显示胜率数字", "overlay": "显示游戏内浮窗", "overlay_corner": "浮窗位置",
                 "badge_position": "三选一标签", "speed": "识别频率",
                 "check_data_updates": "自动获取最新海克斯数据", "game_lang": "游戏语言", "data_band": "参考分数段"}
VERDICT_CN = {"best": ("首选", "#5fd38d"), "ok": ("可选", "#62a8ff"), "reroll": ("可考虑刷新", "#ff7a6b"),
              "unknown": ("未知", "#8b98ae"), "nodata": ("无数据", "#8b98ae")}
PHASE_CN = {None: "未检测到英雄联盟", "client": "客户端（选英雄界面会自动识别英雄）", "ingame": "对局中"}
PHASE_DOT = {None: "#6d7b91", "client": "#62a8ff", "ingame": "#5fd38d"}
VISION_CN = {"idle": "待机", "paused": "游戏不在前台，暂停", "scanning": "扫描中"}
SAVED_TEXT = "<span style='color:#5fd38d'>已保存</span>"


_ICON_BYTES: bytes | None = None
_ICON_CACHE: tuple[object, QIcon] | None = None


def _reset_icon_cache(*_) -> None:
    global _ICON_CACHE
    _ICON_CACHE = None


def app_icon() -> QIcon:
    global _ICON_BYTES, _ICON_CACHE
    if _ICON_BYTES is None:
        _ICON_BYTES = resources.files("lolhex.ui").joinpath("icon.png").read_bytes()
    app = QApplication.instance()
    if app is None:
        return QIcon()
    if _ICON_CACHE is not None and _ICON_CACHE[0] is app:
        return _ICON_CACHE[1]
    pm = QPixmap()
    pm.loadFromData(_ICON_BYTES)
    icon = QIcon(pm)
    if _ICON_CACHE is None or _ICON_CACHE[0] is not app:
        app.destroyed.connect(_reset_icon_cache)
    _ICON_CACHE = (app, icon)
    return icon


def _pct(x) -> str:
    return "—" if x is None else f"{x * 100:.1f}%"


def _set_checked_quietly(widget, on: bool) -> None:
    """改勾选状态但不触发 toggled（两处「开机自动启动」互相同步时用）。"""
    old = widget.blockSignals(True)
    widget.setChecked(on)
    widget.blockSignals(old)


def _enqueue_deferred_toast(target, text: str) -> None:
    """推迟到游戏外的托盘提示队列：多条不互相覆盖，同时保持 _deferred_toast 字符串视图兼容既有检查。"""
    if not text:
        return
    queue = getattr(target, "_deferred_toasts", None)
    if not isinstance(queue, list):
        prev = getattr(target, "_deferred_toast", None)
        if isinstance(prev, list):
            queue = [t for t in prev if t]
        elif prev:
            queue = [prev]
        else:
            queue = []
        target._deferred_toasts = queue
    if text not in queue:
        queue.append(text)
    target._deferred_toast = "\n".join(queue)


def _progress_bar() -> QProgressBar:
    bar = QProgressBar()
    bar.setTextVisible(True)
    bar.setMaximumHeight(18)
    bar.hide()
    return bar


def show_progress(bar: QProgressBar, label: str, done: int | None = None, total: int | None = None) -> None:
    """进度条上写"<在做什么> 已下载 / 总共 MB"；不知道总量时只写文字。"""
    if total:
        bar.setRange(0, 1000)
        bar.setValue(int(1000 * min(done or 0, total) / total))
        bar.setFormat(f"{label} {(done or 0) / 1e6:.1f} / {total / 1e6:.1f} MB")
    else:
        bar.setRange(0, 1)
        bar.setValue(0)
        bar.setFormat(label)
    bar.show()


def _card(name: str = "card") -> QFrame:
    f = QFrame()
    f.setObjectName(name)
    return f


def _page() -> QWidget:
    """透明底的容器页：底色由外面的窗口或标签页决定。"""
    w = QWidget()
    w.setObjectName("page")
    return w


def _card_layout(card: QFrame) -> QVBoxLayout:
    lay = QVBoxLayout(card)
    lay.setContentsMargins(14, 10, 14, 10)
    lay.setSpacing(6)
    return lay


def _set_card_verdict(frame, verdict: str) -> None:
    """按推荐语义切换卡片样式属性；兼容测试里传入的轻量占位控件。"""
    if frame is None or not hasattr(frame, "setProperty"):
        return
    if frame.property("verdict") != verdict:
        frame.setProperty("verdict", verdict)
        st = frame.style() if hasattr(frame, "style") else None
        if st is not None:
            st.unpolish(frame)
            st.polish(frame)


def _set_widget_html(widget, html: str) -> None:
    """仅在文本实际变化时写入，避免重复富文本排版；兼容测试里传入的轻量占位控件。"""
    if widget.text() != html:
        widget.setText(html)


def hard_exit_later(seconds: float = 5.0, reason: str = "退出超时，强制结束以便更新") -> None:
    """更新要替换文件：正常退出卡住（后台线程、网络请求没结束）时，几秒后强制结束本进程。
    1.0.9 之前出现过：旧助手没退出，文件被占用，更新被还原。"""
    import threading

    def go():
        logging.getLogger(__name__).warning(reason)
        logging.shutdown()
        os._exit(0)
    t = threading.Timer(seconds, go)
    t.daemon = True
    t.start()


QUIT_TIMEOUT_S = 3.0
_DETACHED_THREADS: list = []  # 退出时仍在运行的 QThread 脱离主窗口后暂存于此，避免未结束前被析构触发 Qt Abort


def _detach_worker(worker) -> None:
    if worker is None:
        return
    try:
        worker.blockSignals(True)
    except Exception:
        pass
    try:
        worker.disconnect()
    except Exception:
        pass
    try:
        if hasattr(worker, "setParent"):
            worker.setParent(None)
    except Exception:
        pass
    try:
        if hasattr(worker, "isRunning") and worker.isRunning():
            _DETACHED_THREADS.append(worker)
            if hasattr(worker, "finished"):
                worker.blockSignals(False)

                def _release(w=worker):
                    if w in _DETACHED_THREADS:
                        _DETACHED_THREADS.remove(w)
                    if hasattr(w, "deleteLater"):
                        w.deleteLater()

                worker.finished.connect(_release)
        elif hasattr(worker, "deleteLater"):
            worker.deleteLater()
    except Exception:
        pass


def quit_app(engine) -> None:
    """托盘「退出」和浮窗「退出」：停后台线程、结束事件循环；几秒内没退干净就强制结束进程。
    1.0.91 出现过：点了退出，后台线程都停了，界面事件循环却没结束，进程一直留着、文件删不掉。"""
    logging.getLogger(__name__).info("退出")
    app = QApplication.instance()
    if app is not None:
        app.setProperty("quitting", True)  # 主窗口的关闭不再改成缩到托盘
    engine.stop()
    hard_exit_later(QUIT_TIMEOUT_S, "退出超时，强制结束")
    QApplication.exit(0)


class RankWorker(QThread):
    done = Signal(dict)
    failed = Signal(str)

    def __init__(self, riot_id: str, parent=None):
        super().__init__(parent)
        self.riot_id = riot_id

    def run(self):
        try:
            self.done.emit(rank.lookup(self.riot_id))
        except rank.RankError as e:
            self.failed.emit(str(e))
        except Exception as e:
            logging.getLogger(__name__).warning("查分出错：%s", e)
            self.failed.emit("查询出错，请稍后再试")


class UpdateWorker(QThread):
    """后台线程：mode=check 查有没有新版本（手动检查时先同步统计数据，结果发 data_done）；
    mode=download 先试增量更新（只下变了的文件，官网优先），不行再从 GitHub 下完整安装包；
    增量失败、安装包下不了或太慢、便携版要整包，都发 manual（原因, 网盘链接）让用户去网盘下载。
    strict=True（手动检查）时连不上会发 failed，没有新版本发 uptodate。"""
    found = Signal(dict)
    uptodate = Signal()
    progress = Signal(int, int)
    ready = Signal(str)
    patched = Signal(list, list)
    phase = Signal(str)  # 当前在做什么（检查更新文件 / 比对本机文件 / 下载更新 / 下载安装包）
    failed = Signal(str)
    data_done = Signal(str)
    manual = Signal(str, dict)
    cloud = Signal(dict)

    def __init__(self, mode: str, info: dict | None = None, parent=None, strict: bool = False, data_sync=None):
        super().__init__(parent)
        self.mode, self.info, self.strict, self.data_sync = mode, info, strict, data_sync

    def run(self):
        try:
            if self.mode == "check":
                self.cloud.emit(cloud.refresh())
                if self.data_sync:
                    try:
                        self.data_done.emit(self.data_sync())
                    except Exception as e:
                        logging.getLogger(__name__).warning("手动同步统计数据失败：%s", e)
                        self.data_done.emit("统计数据这次没连上，稍后会自动再试。")
                info = update.check(__version__, strict=self.strict)
                if info:
                    self.found.emit(info)
                else:
                    self.uptodate.emit()
            else:
                log = logging.getLogger(__name__)
                try:
                    changed, stale = patch.prepare(self.info["version"], self.progress.emit, phase=self.phase.emit)
                    self.patched.emit(changed, stale)
                    return
                except patch.NotWritable as e:
                    log.info("软件所在的文件夹不能写入：%s", e)
                    self.manual.emit("软件所在的文件夹不能写入（比如装在 Program Files），这次需要手动下载安装。",
                                     update.pan_links())
                    return
                except patch.NeedFullInstall as e:
                    log.info("要整包更新：%s", e)
                    reason = str(e) if isinstance(e, patch.IncompleteRollback) else "这次更新需要重新下载安装包。"
                except Exception as e:
                    log.warning("增量更新失败：%s", e)
                    self.manual.emit("更新文件下载失败。", update.pan_links())
                    return
                if not self.info.get("url") or is_portable():
                    self.manual.emit(reason, update.pan_links())
                    return
                self.phase.emit("从 GitHub 下载安装包…")
                try:
                    self.ready.emit(str(update.download(self.info, self.progress.emit)))
                except update.SlowDownload as e:
                    log.info("GitHub %s", e)
                    self.manual.emit("从 GitHub 下载太慢。", update.pan_links())
                except Exception as e:
                    log.warning("从 GitHub 下载安装包失败：%s", e)
                    self.manual.emit("从 GitHub 下载安装包失败。", update.pan_links())
        except Exception as e:  # 更新失败不能影响助手本身
            self.failed.emit(str(e))


BAND_CHOICES = [("", "全体")] + [(c, BANDS[c]) for c in BANDS]


def about_html() -> str:
    a = "style='color:#72b8ff;text-decoration:none'"
    links = [f"<a href='{cloud.site()}' {a}>官网</a>"] if official.available() else []
    links += [f"<a href='{HOMEPAGE}' {a}>GitHub</a>", f"<a href='{DATA_HOMEPAGE}' {a}>统计数据</a>"]
    for c in cloud.community():  # 云控：QQ 群、B 站、赞助……
        label = escape(c["name"] + (" " + c["text"] if c.get("text") else ""))
        links.append(f"<a href='{escape(c['url'])}' {a}>{label}</a>" if c.get("url") else label)
    return (f"<b style='color:#f3ebd8'>AramHex 海克斯大乱斗助手</b> "
            f"<span style='color:#c8aa6e'>{escape(str(__version__))}</span>"
            f"{'（便携版）' if is_portable() else ''}<br>"
            + " <span style='color:#44546d'>·</span> ".join(links))


class MainWindow(QMainWindow):
    def __init__(self, engine, overlay):
        super().__init__()
        self.engine = engine
        self.overlay = overlay
        self._names: dict[str, str] = {}
        self._cand_ids: list = []
        self._panel_hero = None
        self._hint_shown = False
        self._compact = False
        self.setObjectName("main")  # 样式表（theme.py）只认它里面的控件，不影响浮窗
        self.setWindowTitle(f"海克斯大乱斗助手 v{__version__}")
        self.setWindowIcon(app_icon())
        self.resize(700, 820)
        self.setMinimumSize(360, 260)

        root = _page()
        lay = QVBoxLayout(root)
        lay.setContentsMargins(16, 12, 16, 12)
        lay.setSpacing(10)

        # 顶部状态
        head = QHBoxLayout()
        head.setSpacing(10)
        logo = self._logo = QLabel()
        logo.setPixmap(app_icon().pixmap(40, 40))
        title = QLabel("<span style='font-size:17px;font-weight:700;color:#f3ebd8'>海克斯大乱斗助手</span>")
        version_pill = QLabel(f"v{__version__}")
        version_pill.setObjectName("versionPill")
        version_pill.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        head.addWidget(logo)
        head.addWidget(title)
        head.addWidget(version_pill, 0, Qt.AlignVCenter)
        head.addStretch(1)
        self.btn_comm = theme.mark(QPushButton(), ghost=True)  # 云控里标了 primary 的社区入口（比如 QQ 群），没有就不显示
        self.btn_comm.setCursor(Qt.PointingHandCursor)
        self.btn_comm.clicked.connect(self._open_primary)
        self.btn_comm.hide()
        head.addWidget(self.btn_comm)
        self.btn_dash = theme.mark(QPushButton("帮助"), ghost=True)
        self.btn_dash.setCursor(Qt.PointingHandCursor)
        self.btn_dash.setToolTip("查看官网使用指南与常见问题" if official.available() else "查看本地使用指南与快捷说明")
        self.btn_dash.clicked.connect(self._open_help)
        head.addWidget(self.btn_dash)
        self._show_primary()
        lay.addLayout(head)

        # 有新版本时才显示
        self.update_bar = _card("notice")
        ubv = _card_layout(self.update_bar)
        ub = QHBoxLayout()
        ubv.addLayout(ub)
        self.update_text = QLabel()
        self.update_text.setWordWrap(True)
        self.btn_update = theme.mark(QPushButton("立即更新"), primary=True)
        self.btn_update.setCursor(Qt.PointingHandCursor)
        self.btn_update.clicked.connect(self._start_update)
        ub.addWidget(self.update_text, 1)
        ub.addWidget(self.btn_update)
        self.update_progress = _progress_bar()  # 更新时显示：在做什么、下了多少
        ubv.addWidget(self.update_progress)
        self.update_bar.hide()
        lay.addWidget(self.update_bar)
        self._update_info = None
        self._worker = None
        # 助手常驻托盘，可能好几天不重启：平时也定时查更新
        self._update_timer = QTimer(self)
        self._update_timer.timeout.connect(self.check_update)
        self._update_timer.start(self._check_interval_ms())
        # 提示和弹窗都不在对局中出现（会抢游戏的焦点）：对局中先攒着，回到游戏外再出
        self._deferred_cloud: dict | None = None
        self._popup_open = False  # 有提醒类弹窗开着（不叠第二个）
        self._pending_welcome = False
        self._welcome_timer: QTimer | None = None
        self._deferred_toast: str | None = None
        self._deferred_toasts: list[str] = []
        self._shown_note = None
        self._asked_offers: set = set()
        self._notify_timer = QTimer(self)
        self._notify_timer.timeout.connect(self._notify_tick)
        self._notify_timer.start(3000)

        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)
        self.status.setTextFormat(Qt.RichText)
        sc = _card("statusCard")
        scl = _card_layout(sc)
        scl.addWidget(self.status)
        self.data_progress = _progress_bar()  # 下载统计数据时显示
        scl.addWidget(self.data_progress)
        lay.addWidget(sc)

        # 英雄
        hc = _card("heroCard")
        hl = _card_layout(hc)
        self.hero_label = QLabel()
        self.hero_label.setTextFormat(Qt.RichText)
        hl.addWidget(self.hero_label)
        self.cs_label = QLabel()  # 选人界面：待选栏按胜率排序的汇总
        self.cs_label.setTextFormat(Qt.RichText)
        self.cs_label.setWordWrap(True)
        self.cs_label.hide()
        hl.addWidget(self.cs_label)
        self.cands = QHBoxLayout()
        self.cands.setSpacing(6)
        hl.addLayout(self.cands)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索英雄")
        self.search.returnPressed.connect(self._search_pick)
        self.search.textChanged.connect(lambda txt: self.search_feedback.hide() if not txt.strip() else None)
        btn_clear = theme.mark(QPushButton("清除"), ghost=True)
        btn_clear.setCursor(Qt.PointingHandCursor)
        btn_clear.clicked.connect(self._clear_hero)
        row.addWidget(self.search, 1)
        row.addWidget(btn_clear)
        # 分段和搜索放一行：设置页要在默认窗口里一屏放下
        row.addSpacing(8)
        row.addWidget(theme.mark(QLabel("分段"), field=True))
        self.band_box = QComboBox()
        for code, label in BAND_CHOICES:
            self.band_box.addItem(label, code)
        self.band_box.setCurrentIndex(max(0, self.band_box.findData(engine.settings.data_band or "")))
        self.band_box.currentIndexChanged.connect(lambda i: self.engine.set_band(self.band_box.itemData(i) or None))
        row.addWidget(self.band_box)
        hl.addLayout(row)
        self.search_feedback = QLabel("未找到英雄，请输入英雄名或从候选项选择")
        self.search_feedback.setWordWrap(True)
        self.search_feedback.setStyleSheet("color:#f0d68a;font-size:12px")
        self.search_feedback.hide()
        hl.addWidget(self.search_feedback)
        self.my_rank_label = QLabel()
        self.my_rank_label.setObjectName("rankTag")
        self.my_rank_label.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self.my_rank_label.hide()  # 查过分才有这一行
        hl.addWidget(self.my_rank_label)
        lay.addWidget(hc)

        # 标签页
        self.tabs = QTabWidget()
        self.tab_hero = QLabel()
        self.tab_hero.setTextFormat(Qt.RichText)
        self.tab_hero.setWordWrap(True)
        self.tab_hero.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        self.tab_hero.setOpenExternalLinks(False)
        self.tab_hero.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.LinksAccessibleByMouse)
        self.tab_hero.linkHovered.connect(self._show_icon_tip)
        w1 = _page()
        l1 = QVBoxLayout(w1)
        l1.setContentsMargins(14, 12, 14, 12)
        l1.addWidget(self.tab_hero)
        # 出装、加点很长：放进滚动区，不然标签页按最高的一页定高度，选了英雄后设置页的「检查更新」被挤出窗口
        w1_scroll = QScrollArea()
        w1_scroll.setWidget(w1)
        w1_scroll.setWidgetResizable(True)
        w1_scroll.setFrameShape(QFrame.NoFrame)
        w1_scroll.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        self.tabs.addTab(w1_scroll, "出装与加点")

        w2 = _page()
        l2 = QVBoxLayout(w2)
        l2.setContentsMargins(14, 12, 14, 12)
        l2.setSpacing(10)
        self.offer_advice = QLabel("<span style='color:#9aa8be'>未在选海克斯</span>")
        self.offer_advice.setTextFormat(Qt.RichText)
        self.offer_advice.setObjectName("offerAdvice")
        self.offer_advice.setWordWrap(True)
        l2.addWidget(self.offer_advice)
        grid = QGridLayout()
        grid.setSpacing(8)
        self.offer_grid = grid
        self.offer_cards, self.offer_frames = [], []
        for i in range(4):  # 第 4 格只在四选一时显示
            lab = QLabel()
            lab.setTextFormat(Qt.RichText)
            lab.setWordWrap(True)
            lab.setAlignment(Qt.AlignTop)
            fr = _card("offerCard")
            fl = QVBoxLayout(fr)
            fl.setContentsMargins(10, 10, 10, 10)
            fl.addWidget(lab)
            grid.addWidget(fr, 0, i)
            vis = i < 3
            fr.setVisible(vis)
            grid.setColumnStretch(i, 1 if vis else 0)
            self.offer_cards.append(lab)
            self.offer_frames.append(fr)
        l2.addLayout(grid)
        btns = QHBoxLayout()
        btns.setSpacing(8)
        b1 = theme.mark(QPushButton("重新识别"), primary=True)
        b1.setCursor(Qt.PointingHandCursor)
        b1.clicked.connect(self.engine.rescan)
        b2 = QPushButton("重新校准卡片位置")
        b2.setCursor(Qt.PointingHandCursor)
        b2.clicked.connect(self._recalibrate)
        btns.addWidget(b1)
        btns.addWidget(b2)
        btns.addStretch(1)
        l2.addLayout(btns)
        l2.addStretch(1)
        w2_scroll = QScrollArea()
        w2_scroll.setWidget(w2)
        w2_scroll.setWidgetResizable(True)
        w2_scroll.setFrameShape(QFrame.NoFrame)
        w2_scroll.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        self.tabs.addTab(w2_scroll, "海克斯选择")

        self.tabs.addTab(self._settings_tab(), "设置")
        lay.addWidget(self.tabs, 1)
        # 小屏或高缩放时保留完整内容，允许滚动，不让底部操作落到屏幕外。
        root.setMinimumWidth(640)
        viewport = QScrollArea()
        viewport.setWidgetResizable(True)
        viewport.setFrameShape(QScrollArea.NoFrame)
        viewport.setWidget(root)
        self.setCentralWidget(viewport)
        self._root_layout, self._card_layouts = lay, [scl, hl, ubv]

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(1000)
        self.refresh()

    # ---------- 设置 ----------

    def _settings_tab(self) -> QWidget:
        """设置页：一屏放下，不用滚动；改了马上生效，没有「保存」按钮。"""
        s = self.engine.settings
        w = _page()
        outer = QVBoxLayout(w)
        outer.setContentsMargins(14, 10, 14, 10)
        outer.setSpacing(8)
        g = QGridLayout()
        g.setVerticalSpacing(7)
        g.setHorizontalSpacing(10)
        g.setColumnStretch(1, 1)
        outer.addLayout(g)

        def label(text: str) -> QLabel:
            lab = theme.mark(QLabel(text), field=True)
            lab.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
            return lab

        # 外服：游戏客户端的语言
        self.set_lang = QComboBox()
        for code, name in i18n.LANGS:
            self.set_lang.addItem(name, code)
        self.set_lang.setCurrentIndex(max(0, self.set_lang.findData(i18n.normalize_lang(s.game_lang))))
        self.set_lang.setToolTip("国服选简体中文；外服按游戏客户端的语言选")
        self.set_corner = QComboBox()
        self.set_corner.addItems(["右上角", "左上角"])
        self.set_corner.setCurrentIndex(0 if s.overlay_corner == "top-right" else 1)
        self.set_corner.setToolTip("对局中收起详情后按钮隐藏，鼠标移到原位置附近再出现，点击可展开。\n"
                                   "选英雄、三选一推荐标签和未识别英雄的提示照常显示。")
        # 详情的背景只在详情里点「背景」按钮换，设置页没有这一项：存设置、马上生效
        panel = getattr(self.overlay, "panel", None)
        if hasattr(panel, "bg_picked"):
            panel.bg_picked.connect(self._bg_picked)
        # 1.2.0：不再有详情快捷键（不好按），只靠鼠标唤出，这里写明怎么唤出
        self.corner_hint = QLabel("按钮游戏内隐藏，鼠标移过去浮现")
        self.corner_hint.setWordWrap(True)
        theme.mark(self.corner_hint, muted=True)
        self.set_hotkey = QKeySequenceEdit(QKeySequence(s.overlay_hotkey))
        self.set_hotkey.setMaximumSequenceLength(1)
        self.set_hotkey.setClearButtonEnabled(True)
        edit = self.set_hotkey.findChild(QLineEdit)
        if edit is not None:  # Qt 默认的占位字是英文「Press shortcut」
            edit.setPlaceholderText("点这里按下快捷键")
        self.set_hotkey.setToolTip("点击后按下组合键，包含 Ctrl 或 Alt，可再加 Shift；支持字母、数字、F1～F11。\n"
                                   "默认不绑定：点击浮窗或把鼠标移到按钮位置也能看详情；海克斯推荐自动出现，选完自动收起。\n"
                                   "只在游戏或选英雄在前台时启用。建议避开 F 键和游戏、聊天、录屏软件已用的键位。")
        hotkey_row = QHBoxLayout()
        hotkey_row.addWidget(self.set_hotkey, 1)
        clear_hotkey = theme.mark(QPushButton("清空"), ghost=True)
        clear_hotkey.setCursor(Qt.PointingHandCursor)
        clear_hotkey.setToolTip("不绑定快捷键（默认）；仍可点击浮窗查看详情。")
        clear_hotkey.clicked.connect(self.set_hotkey.clear)
        hotkey_row.addWidget(clear_hotkey)
        hotkey_service = getattr(self.overlay, "hotkey", None)
        self.hotkey_status = QLabel(hotkey_service.status if hotkey_service else "游戏或选英雄在前台时启用。")
        self.hotkey_status.setWordWrap(True)
        theme.mark(self.hotkey_status, muted=True)
        if hotkey_service:
            hotkey_service.status_changed.connect(self.hotkey_status.setText)
        # 快捷键一行连同状态说明放一起，云控 features.overlay_hotkey 关着（默认）时整块不显示
        self.hotkey_box = QWidget()
        hotkey_lay = QVBoxLayout(self.hotkey_box)
        hotkey_lay.setContentsMargins(0, 0, 0, 0)
        hotkey_lay.addLayout(hotkey_row)
        hotkey_lay.addWidget(self.hotkey_status)
        self.hotkey_label = label("详情快捷键")
        # 三选一标签放卡片上方还是下方，右边的示意图跟着选项变
        self.set_badge = QComboBox()
        for code, name in BADGE_POSITIONS:
            self.set_badge.addItem(name, code)
        self.set_badge.setCurrentIndex(max(0, self.set_badge.findData(s.badge_position)))
        self.badge_preview = BadgePosPreview(s.badge_position)
        self.set_badge.currentIndexChanged.connect(
            lambda i: self.badge_preview.set_position(self.set_badge.itemData(i)))
        self.set_auto = QCheckBox("开机自动启动")
        self.set_auto.setCursor(Qt.PointingHandCursor)
        self.set_auto.setChecked(autostart.is_enabled())
        self.set_data = QCheckBox("自动获取最新海克斯数据（建议开启）")
        self.set_data.setCursor(Qt.PointingHandCursor)
        self.set_data.setChecked(s.check_data_updates)
        self.set_usage = QCheckBox("帮助改善软件（匿名）")
        self.set_usage.setCursor(Qt.PointingHandCursor)
        self.set_usage.setChecked(s.send_usage)
        self.set_usage.setToolTip("开着时：联网时带一个随机编号（和账号、硬件无关），用来统计有多少人在用；\n"
                                  "排查问题时开发者可能请这台电脑上传运行日志，上传前去掉游戏账号名和电脑用户名。\n"
                                  "关掉就都不发。")

        g.addWidget(label("游戏语言"), 0, 0)
        g.addWidget(self.set_lang, 0, 1, 1, 2)
        g.addWidget(label("浮窗位置"), 2, 0)
        g.addWidget(self.set_corner, 2, 1, 1, 2)
        g.addWidget(self.corner_hint, 3, 1, 1, 2)
        g.addWidget(self.hotkey_label, 4, 0)
        g.addWidget(self.hotkey_box, 4, 1, 1, 2)
        self._show_hotkey_row()
        # 示意图比下拉框高：左边下拉框下面接着放三个勾选项，示意图在右边占这四行
        g.addWidget(label("三选一标签"), 5, 0)
        g.addWidget(self.set_badge, 5, 1)
        g.addWidget(self.set_auto, 6, 1)
        g.addWidget(self.set_data, 7, 1)
        g.addWidget(self.set_usage, 8, 1)
        g.addWidget(self.badge_preview, 5, 2, 4, 1, Qt.AlignTop | Qt.AlignRight)

        # 改了就生效、马上写进设置文件
        for combo in (self.set_lang, self.set_corner, self.set_badge):
            combo.currentIndexChanged.connect(self._settings_edited)
        for box in (self.set_data, self.set_usage):
            box.toggled.connect(self._settings_edited)
        self.set_auto.toggled.connect(self._autostart_edited)
        self.set_hotkey.keySequenceChanged.connect(self._hotkey_edited)

        # 我的水平：和上面的设置项排成一样的一行
        rrow = QHBoxLayout()
        rrow.setSpacing(8)
        rank_online = official.available()
        self.rank_input = QLineEdit(s.riot_id)
        self.rank_input.setPlaceholderText("名字#编号")
        self.rank_input.returnPressed.connect(self._query_rank)
        self.btn_rank = QPushButton("查询")
        if rank_online:
            theme.mark(self.btn_rank, primary=True)
            self.btn_rank.setCursor(Qt.PointingHandCursor)
        else:
            self.rank_input.setEnabled(False)
            self.btn_rank.setEnabled(False)
        self.btn_rank.setMinimumWidth(90)
        self.btn_rank.clicked.connect(self._query_rank)
        rrow.addWidget(self.rank_input, 1)
        rrow.addWidget(self.btn_rank)
        g.addWidget(label("我的水平"), 9, 0)
        g.addLayout(rrow, 9, 1, 1, 2)
        self.rank_result = QLabel()
        self.rank_result.setWordWrap(True)
        g.addWidget(self.rank_result, 10, 1, 1, 2)
        self._show_rank(s.my_rank)
        self._rank_worker = None
        outer.addStretch(1)
        # 版本和检查更新固定在页底，设置项较多时只滚动上面的表单。
        card = _card("footer")
        about_row = QHBoxLayout(card)
        about_row.setContentsMargins(14, 9, 14, 9)
        cv = QVBoxLayout()
        cv.setSpacing(5)
        about_row.addLayout(cv, 1)
        about = QLabel(about_html())
        about.setTextFormat(Qt.RichText)
        about.setWordWrap(True)
        about.setOpenExternalLinks(True)
        self.about_label = about
        cv.addWidget(about)
        self.about_note = theme.mark(QLabel("非官方工具，与腾讯、Riot Games 无关。"), muted=True)
        cv.addWidget(self.about_note)
        self.about_data = QLabel()
        theme.mark(self.about_data, muted=True)
        self.about_data.setWordWrap(True)
        cv.addWidget(self.about_data)
        self.btn_check = theme.mark(QPushButton("检查更新"), primary=True)
        self.btn_check.setCursor(Qt.PointingHandCursor)
        self.btn_check.setMinimumWidth(120)
        self.btn_check.setMinimumHeight(32)
        self.btn_check.clicked.connect(lambda: self.check_update(manual=True))
        # 没有「保存」按钮：改完在检查更新下面短暂显示绿色「已保存」，平时空着。
        # 右边这一栏本来比左边的说明矮，放这里页底不变高，设置项仍一屏放下
        self.save_hint = QLabel()
        self.save_hint.setAlignment(Qt.AlignCenter)
        self.save_hint.setMinimumHeight(self.save_hint.fontMetrics().height())  # 空着也占一行：出现、消失时按钮不跳
        self._saved_timer = QTimer(self)
        self._saved_timer.setSingleShot(True)
        self._saved_timer.timeout.connect(self.save_hint.clear)
        side = QVBoxLayout()
        side.setSpacing(4)
        side.addStretch(1)
        side.addWidget(self.btn_check)
        side.addWidget(self.save_hint)
        side.addStretch(1)
        about_row.addLayout(side)
        # 设置项越来越多：放进可滚动区域，窗口矮的时候不会被压扁
        scroll = QScrollArea()
        scroll.setWidget(w)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        # 表单的建议高度不能撑大整页，否则外层滚动区仍会把页底按钮推到屏幕外。
        scroll.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        tab = _page()
        tab_layout = QVBoxLayout(tab)
        tab_layout.setContentsMargins(1, 1, 1, 10)
        tab_layout.addWidget(scroll, 1)
        foot = QHBoxLayout()
        foot.setContentsMargins(14, 0, 14, 0)
        foot.addWidget(card)
        tab_layout.addLayout(foot)
        return tab

    # ---------- 查我的水平 ----------

    def _show_rank(self, res: dict):
        text = rank.describe(res)
        if not text:
            if official.available():
                text = "<span style='color:#9aa8be'>填自己的「名字#编号」，查区内排名，自动选对应分段</span>"
            else:
                text = "<span style='color:#9aa8be'>开源自构建版本不含在线查分服务，请在上方「分段」下拉框手动选择参考分段</span>"
        self.rank_result.setText(text)
        r = (res or {}).get("results") or []
        if hasattr(self, "my_rank_label"):
            label = f"你：{r[0]['band_name']}（前 {rank.top_pct(r[0]['top'])}）" if r else ""
            self.my_rank_label.setText(label)
            self.my_rank_label.setVisible(bool(label))

    def _retire_when_done(self, attr: str, worker) -> None:
        """查询/更新线程跑完就删掉：父对象是主窗口，不删的话每查一次留一个 QThread（助手常驻托盘好几天）。"""
        def done():
            if getattr(self, attr) is worker:
                setattr(self, attr, None)
            worker.deleteLater()
        worker.finished.connect(done)

    def _query_rank(self, silent: bool = False):
        if self._rank_worker and self._rank_worker.isRunning():
            if not silent:
                self.rank_result.setText("<span style='color:#f0d68a'>正在后台查询中，请稍候…</span>")
            return
        rid = self.rank_input.text().strip()
        if not silent:
            self.btn_rank.setEnabled(False)
            self.btn_rank.setText("查询中…")
        self._rank_worker = RankWorker(rid, self)
        self._rank_worker.done.connect(lambda res: self._rank_done(rid, res, silent))
        self._rank_worker.failed.connect(lambda msg: self._rank_failed(msg, silent))
        self._rank_worker.finished.connect(
            lambda: (self.btn_rank.setEnabled(official.available()), self.btn_rank.setText("查询"))
        )
        self._retire_when_done("_rank_worker", self._rank_worker)
        self._rank_worker.start()

    def _rank_done(self, rid: str, res: dict, silent: bool):
        import time
        s = self.engine.settings
        old = (s.my_rank or {}).get("results") or []
        old_band = norm_band(old[0]["band"]) if old else ""
        rid = rank.normalize(rid)
        s.riot_id, s.my_rank = rid, {**res, "queried_at": time.time()}
        if hasattr(self, "rank_input") and self.rank_input.text().strip() != rid:
            self.rank_input.setText(rid)
        pending = getattr(self, "_recheck_pending", None)
        if silent and pending:  # 查分库更新后的自动重查成功了：这个日期不再查
            s.extra["rank_rechecked"] = pending
            self._recheck_pending = None
        s.save()
        self._show_rank(s.my_rank)
        band = norm_band(res["results"][0]["band"])
        if silent and old and band != old_band and band in BANDS:
            # 查分库更新后自动重查，分段变了：告诉玩家；参考分段原来跟着查分选的，就跟着换
            self._toast(f"查分数据更新了：你现在是{BANDS[band]}（前 {rank.top_pct(res['results'][0]['top'])}），"
                        f"原来是{BANDS.get(old_band, old_band)}")
            if (s.data_band or "") == old_band:
                silent = False
        if not silent and band in BANDS:
            i = self.band_box.findData(band)
            if i >= 0:
                self.band_box.setCurrentIndex(i)  # 触发 engine.set_band，记住选择

    def _rank_failed(self, msg: str, silent: bool):
        if silent:
            logging.getLogger(__name__).info("自动查分失败：%s", msg)
            return
        self.rank_result.setText(f"<span style='color:#ff7a6b'>{escape(msg)}</span>")

    def refresh_rank_if_stale(self):
        """启动时：上次查分超过 7 天就悄悄再查一次（不改你选的分段）。"""
        if not official.available():
            return
        import time
        s = self.engine.settings
        if s.riot_id and time.time() - float((s.my_rank or {}).get("queried_at") or 0) > 7 * 86400:
            self._query_rank(silent=True)

    def recheck_rank_if_newer(self, cfg: dict) -> bool:
        """云控 rank.as_of（查分库最新数据日期）比本机上次查到的新：悄悄重查一次。
        同一个 as_of 查成功一次就不再查（查分库还没换完时不反复查）；查失败、对局中、选英雄中，下次刷新云控再试。"""
        s = self.engine.settings
        latest = str(((cfg or {}).get("rank") or {}).get("as_of") or "")
        mine = str((s.my_rank or {}).get("as_of") or "")
        if not (s.riot_id and latest and latest > mine and s.extra.get("rank_rechecked") != latest):
            return False
        if self._busy():  # 分段变了会弹提示：别在对局、选英雄时弹
            return False
        self._recheck_pending = latest
        if self.rank_input.text().strip() != s.riot_id:
            self.rank_input.setText(s.riot_id)
        logging.getLogger(__name__).info("查分库更新到 %s（本机上次 %s），自动重查", latest, mine or "无")
        self._query_rank(silent=True)
        return True

    # ---------- 云控 ----------

    def _show_primary(self):
        p = cloud.primary_link()
        if p:
            self.btn_comm.setText(p["name"])
            self.btn_comm.setToolTip(p.get("text") or "")
        self.btn_comm.setVisible(bool(p))

    def _open_primary(self):
        p = cloud.primary_link()
        if p:
            webbrowser.open(p["url"])

    def _build_help_dialog(self) -> QDialog:
        dlg = QDialog(self)
        dlg.setWindowTitle("使用帮助")
        dlg.setWindowIcon(app_icon())
        dlg.resize(480, 380)
        dlg.setMinimumSize(380, 280)
        root = QVBoxLayout(dlg)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        head = QLabel("<b style='font-size:16px;color:#f3ebd8'>AramHex 快速使用指南</b> "
                      f"<span style='color:#c8aa6e'>v{escape(str(__version__))}</span>")
        head.setTextFormat(Qt.RichText)
        root.addWidget(head)

        body = _page()
        bl = QVBoxLayout(body)
        bl.setContentsMargins(0, 0, 4, 0)
        bl.setSpacing(8)
        items = (
            ("1. 窗口模式设置（必看）",
             "请先在游戏内「设置 → 视频 → 窗口模式」选择 <b style='color:#f0d68a'>无边框</b> 或 "
             "<b style='color:#f0d68a'>窗口化</b>；全屏模式下系统无法截取画面，海克斯无法识别。"),
            ("2. 游戏内浮窗呼出与收起",
             "选英雄界面会自动展开浮窗；进入对局且完成第一次海克斯选择后，按钮会自动隐藏。"
             "将鼠标移至右上角（或设置中选择的左上角）原位置附近即可重新浮现，点击展开详情并可切换背景透明度。"),
            ("3. 手动选择英雄",
             "若中途启动或未识别到英雄，可在主界面或浮窗搜索框输入英雄名、外号或拼音缩写"
             "（如「提莫 / 提百万 / tm」），或点击候选标签快速切换。"),
            ("4. 参考分段切换",
             "开源自构建版本不含在线查分服务，可在上方「分段」下拉框手动切换全体、中分、前 5% 等参考分段；"
             "点击设置页「检查更新」仍可手动同步最新公开统计数据。"),
        )
        for title, desc in items:
            card = _card("helpCard")
            cl = _card_layout(card)
            t = QLabel(f"<b style='color:#f0d68a'>{escape(title)}</b>")
            t.setTextFormat(Qt.RichText)
            d = QLabel(desc)
            d.setTextFormat(Qt.RichText)
            d.setWordWrap(True)
            cl.addWidget(t)
            cl.addWidget(d)
            bl.addWidget(card)
        bl.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidget(body)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        root.addWidget(scroll, 1)

        btns = QHBoxLayout()
        btns.setSpacing(8)
        b_gh = QPushButton("前往 GitHub")
        b_gh.setCursor(Qt.PointingHandCursor)
        b_gh.clicked.connect(lambda: webbrowser.open(HOMEPAGE))
        b_close = QPushButton("关闭")
        b_close.setCursor(Qt.PointingHandCursor)
        b_close.setDefault(True)
        b_close.clicked.connect(dlg.accept)
        btns.addWidget(b_gh)
        btns.addStretch(1)
        btns.addWidget(b_close)
        root.addLayout(btns)
        return dlg

    def _open_help(self):
        if official.available():
            webbrowser.open(cloud.help_page())
            return
        self._popup_open = True
        try:
            dlg = self._build_help_dialog()
            dlg.exec()
        finally:
            self._popup_open = False

    def schedule_welcome(self, delay_ms: int = 1200) -> None:
        """首次欢迎弹窗并入空闲队列：不在游戏/选人/最小化或有其他弹窗时抢焦点。"""
        if self.engine.settings.seen_welcome:
            return
        self._pending_welcome = True
        if self._welcome_timer is None:
            self._welcome_timer = QTimer(self)
            self._welcome_timer.setSingleShot(True)
            self._welcome_timer.timeout.connect(self._notify_tick)
        self._welcome_timer.start(delay_ms)

    def _in_game(self) -> bool:
        return self.engine.snapshot().get("phase") == "ingame"

    def _busy(self) -> bool:
        """对局中或正在选英雄：这时不弹窗（会抢游戏或客户端的焦点）。"""
        snap = self.engine.snapshot()
        return snap.get("phase") == "ingame" or bool(snap.get("champ_select"))

    def _modal_open(self) -> bool:
        """有弹窗开着（提醒类，或设置已保存、检查更新这类别的对话框）：不再叠一个。"""
        return self._popup_open or QApplication.activeModalWidget() is not None

    def _enqueue_toast(self, text: str) -> None:
        _enqueue_deferred_toast(self, text)

    def _toast(self, text: str) -> None:
        tray = getattr(self, "tray", None)
        if tray:
            tray.showMessage("海克斯大乱斗助手", text, app_icon(), 6000)

    def _notify_tick(self):
        """游戏外才出：攒下的公告/新版本提示、首次欢迎提示、数据已更新的提示、关了自动更新时的「是否更新」。
        弹窗还要避开选英雄；已经有弹窗开着时不再叠一个（计时器在弹窗打开期间也会跑）。"""
        if self._in_game() or self._modal_open():
            return
        if (getattr(self, "_pending_welcome", False)
                and not self._busy()
                and not self._modal_open()
                and self.isVisible()
                and not self.isMinimized()):
            self._pending_welcome = False
            s = self.engine.settings
            if not s.seen_welcome:
                s.seen_welcome = True
                s.save()
                self._popup_open = True
                try:
                    QMessageBox.information(
                        self, "使用前",
                        "请在游戏内设置-窗口模式中选择无边框/窗口。\n\n"
                        "全屏模式下截不到画面，识别不了。",
                    )
                finally:
                    self._popup_open = False
                return
        if self._deferred_cloud is not None and not self._busy():
            cfg, self._deferred_cloud = self._deferred_cloud, None
            if hasattr(self, "_cloud_popups"):
                if hasattr(self, "recheck_rank_if_newer"):
                    try:
                        self.recheck_rank_if_newer(cfg)
                    except Exception:
                        logging.getLogger(__name__).exception("自动重查出错")
                self._popup_open = True
                try:
                    self._cloud_popups(cfg)
                finally:
                    self._popup_open = False
            else:
                self._apply_cloud(cfg)
        raw_q = getattr(self, "_deferred_toasts", None)
        raw_s = getattr(self, "_deferred_toast", None)
        if raw_q or raw_s:
            if isinstance(raw_q, list) and raw_q:
                texts = list(raw_q)
            elif isinstance(raw_s, list):
                texts = [t for t in raw_s if t]
            elif raw_s:
                texts = [raw_s]
            else:
                texts = []
            if hasattr(self, "_deferred_toasts"):
                self._deferred_toasts = []
            self._deferred_toast = None
            for text in texts:
                self._toast(text)
        dd = self.engine.snapshot().get("data") or {}
        note = dd.get("data_note")
        if note and note.get("id") != self._shown_note:
            self._shown_note = note["id"]
            logging.getLogger(__name__).info("右下角提示：%s", note["text"])
            self._toast(note["text"])
        offer = dd.get("data_offer")
        if offer and offer.get("id") not in self._asked_offers and not self._busy() and not self._modal_open():
            self._asked_offers.add(offer["id"])  # 每份新数据只问一次；点了「稍后」下次启动再问
            self._popup_open = True
            try:
                ask = QMessageBox.question(self, "统计数据", f"检测到新数据（{offer['text']}），现在更新吗？")
            finally:
                self._popup_open = False
            if ask == QMessageBox.Yes:
                st = self.engine.store
                threading.Thread(target=lambda: st.sync_data(force=True, manual=True), daemon=True).start()

    @staticmethod
    def _check_interval_ms() -> int:
        """定时检查的间隔：云控 update.check_minutes，每台电脑随机错开 ±10%，免得同一时刻一起请求。"""
        return int(cloud.check_minutes() * 60_000 * random.uniform(0.9, 1.1))

    def _upload_logs(self, cfg: dict) -> None:
        try:
            logupload.maybe_upload(self.engine.settings, cfg)
        except Exception:
            logging.getLogger(__name__).exception("上传日志出错")

    def _apply_cloud_settings(self, cfg: dict) -> None:
        """云控设置（cloudsettings.py）：改了值的马上生效，设置页跟着变；强制的原因每条规则提示一次。"""
        s = self.engine.settings
        res = cloudsettings.apply(s, cfg, __version__)
        changed = set(res["changed"])
        if changed:
            s.save()
            if "data_band" in changed:
                self.engine.set_band(s.data_band or None, by_user=False)
            if "game_lang" in changed:
                self.engine.set_game_lang(s.game_lang)
            if "smoothing_games" in changed and hasattr(self.engine, "_reevaluate"):
                self.engine._reevaluate()
            if "check_data_updates" in changed and hasattr(self.engine.store, "check_updates"):
                self.engine.store.check_updates = s.check_data_updates
            if "overlay_bg" in changed and hasattr(self, "overlay"):
                self.overlay.apply_bg()
            if changed & {"overlay", "overlay_corner"} and hasattr(self, "overlay"):
                self.overlay.set_visible(s.overlay)
                self.overlay.panel.corner = s.overlay_corner
            self._sync_settings_form()
        seen = s.extra.get("seen_force") if isinstance(s.extra.get("seen_force"), list) else []
        for rid, reason in res["reasons"]:
            if rid not in seen:
                seen.append(rid)
                s.extra["seen_force"] = seen[-20:]
                s.save()
                if self._busy():  # 1.1.8：对局中、选英雄时先攒着，回到游戏外再提示（1.1.7 会在对局里弹）
                    logging.getLogger(__name__).info("对局中或选英雄中，云控设置提示推迟到打完")
                    _enqueue_deferred_toast(self, reason)
                else:
                    self._toast(reason)

    def _sync_settings_form(self) -> None:
        """设置页的控件按当前设置重新显示（云控改了值以后），不触发各自的处理函数。"""
        s = self.engine.settings
        if not hasattr(self, "set_data"):
            return
        pairs = [(self.set_data, lambda w: w.setChecked(s.check_data_updates)),
                 (self.set_corner, lambda w: w.setCurrentIndex(0 if s.overlay_corner == "top-right" else 1)),
                 (self.set_badge, lambda w: w.setCurrentIndex(max(0, w.findData(s.badge_position)))),
                 (self.set_lang, lambda w: w.setCurrentIndex(max(0, w.findData(s.game_lang)))),
                 (self.band_box, lambda w: w.setCurrentIndex(max(0, w.findData(s.data_band or ""))))]
        for w, fn in pairs:
            old = w.blockSignals(True)
            try:
                fn(w)
            finally:
                w.blockSignals(old)
        self.badge_preview.set_position(s.badge_position)

    def _show_hotkey_row(self) -> None:
        """1.2.0 起设置页不显示「详情快捷键」，「浮窗位置」下面写怎么用鼠标唤出；
        云控 features.overlay_hotkey=true 退回 1.1.9（快捷键一行显示，说明不显示）。"""
        on = cloud.feature("overlay_hotkey", False)
        self.hotkey_label.setVisible(on)
        self.hotkey_box.setVisible(on)
        self.corner_hint.setVisible(not on)

    def _apply_cloud(self, cfg: dict):
        if hasattr(self.engine, "cloud_changed"):
            self.engine.cloud_changed()
        if hasattr(self, "hotkey_box"):
            self._show_hotkey_row()  # 云控 features.overlay_hotkey 开关变了：设置页跟着变
        try:
            self._apply_cloud_settings(cfg)
        except Exception:
            logging.getLogger(__name__).exception("云控设置出错")
        if hasattr(self, "overlay"):
            self.overlay.apply_bg()  # 云控 features.overlay_bg 开关变了：详情的背景、按钮跟着变
        try:
            logupload.apply_verbose(self.engine.settings, cfg)
        except Exception:
            logging.getLogger(__name__).exception("远程详细日志出错")
        try:
            self.recheck_rank_if_newer(cfg)
            threading.Thread(target=self._upload_logs, args=(cfg,), daemon=True).start()
        except Exception:
            logging.getLogger(__name__).exception("自动重查、上传日志出错")
        if hasattr(self, "_update_timer"):
            self._update_timer.setInterval(self._check_interval_ms())
        if hasattr(self, "about_label"):
            self.about_label.setText(about_html())
        if hasattr(self, "btn_comm"):
            self._show_primary()
        busy = self._busy()
        if busy or self._modal_open():  # 公告、版本太旧都是弹窗：打完这局、选完英雄再弹；已有弹窗时也等一等
            if self._deferred_cloud is None:
                why = ("对局中" if self._in_game() else "选英雄中") if busy else "已有弹窗开着"
                logging.getLogger(__name__).info("%s，云控公告/版本检查推迟", why)
            self._deferred_cloud = cfg
            return
        self._popup_open = True
        try:
            self._cloud_popups(cfg)
        finally:
            self._popup_open = False

    def _cloud_popups(self, cfg: dict):
        s = self.engine.settings
        notice = cfg.get("notice") or {}
        if notice.get("id") and notice.get("text") and notice["id"] != s.seen_notice:
            s.seen_notice = notice["id"]
            s.save()
            box = QMessageBox(QMessageBox.Information, "公告", notice["text"], parent=self)
            b_open = box.addButton("查看", QMessageBox.AcceptRole) if notice.get("url") else None
            box.addButton("知道了", QMessageBox.RejectRole)
            box.exec()
            if b_open is not None and box.clickedButton() is b_open:
                webbrowser.open(notice["url"])
        minv = cfg.get("min_version") or ""
        if minv and update.is_newer(minv, __version__) and not getattr(self, "_min_warned", False):
            self._min_warned = True
            box = QMessageBox(QMessageBox.Warning, "需要更新", f"当前版本 {__version__} 太旧，请更新到最新版本。", parent=self)
            b_up = box.addButton("立即更新", QMessageBox.AcceptRole)
            box.addButton("稍后", QMessageBox.RejectRole)
            box.exec()
            if box.clickedButton() is b_up:
                self._update_info = self._update_info or getattr(self, "_held_update", None)
                if self._update_info:
                    self._start_update()
                else:
                    # 直接使用已拉取的云控配置里的网盘地址，避免在 UI 主线程里同步联网阻塞
                    raw = (cfg or {}).get("downloads") or (cloud.get() or {}).get("downloads")
                    links = {k: str(raw[k]) for k in ("setup", "portable") if isinstance(raw, dict) and raw.get(k)}
                    self._offer_manual("", links)

    def _restore_hotkey_input(self) -> None:
        old = self.set_hotkey.blockSignals(True)
        try:
            self.set_hotkey.setKeySequence(QKeySequence(self.engine.settings.overlay_hotkey))
        finally:
            self.set_hotkey.blockSignals(old)

    def _hotkey_edited(self, seq) -> None:
        """录完一个组合键（或点了清空）马上生效。不能用的键（单按、被占用）不改原来的设置，恢复输入框并说明原因。"""
        from .hotkey import parse_shortcut
        s = self.engine.settings
        text = seq.toString(QKeySequence.PortableText)
        try:
            parse_shortcut(text)
        except ValueError as exc:
            self.hotkey_status.setText(f"<span style='color:#ff7a6b'>{escape(str(exc))}</span>")
            self._restore_hotkey_input()
            return
        hotkey_service = getattr(self.overlay, "hotkey", None)
        error = hotkey_service.validate(text) if hotkey_service else ""
        if error:
            self.hotkey_status.setText(f"<span style='color:#ff7a6b'>{escape(error)}</span>")
            self._restore_hotkey_input()
            return
        if text == s.overlay_hotkey:
            return
        s.set_by_user("overlay_hotkey", text)
        self._write_settings()

    def _bg_picked(self, code: str) -> None:
        """详情里点了「背景」按钮：记成玩家选的（以后云控改默认值不碰），马上生效并写进设置文件。"""
        self.engine.settings.set_by_user("overlay_bg", code)
        self.overlay.apply_bg()
        self._write_settings()

    def _autostart_edited(self, on: bool) -> None:
        try:
            autostart.set_enabled(on)
        except OSError as e:
            self.sync_autostart()
            QMessageBox.warning(self, "开机自启", f"设置失败：{e}")
        else:
            self._flash_saved()
        tray = getattr(self, "tray", None)
        if tray is not None:  # 托盘菜单的勾跟着变
            tray.sync_autostart()

    def sync_autostart(self) -> None:
        """设置页「开机自动启动」按注册表的实际状态重新显示（托盘改了、写失败时）。"""
        if hasattr(self, "set_auto"):
            _set_checked_quietly(self.set_auto, autostart.is_enabled())

    def _settings_edited(self, *_):
        """设置页任意一项改了：马上生效并写进设置文件（没有「保存」按钮）。"""
        s = self.engine.settings
        before = {k: getattr(s, k) for k in cloudsettings.SPEC}
        s.check_data_updates = self.set_data.isChecked()
        usage_changed = s.send_usage != self.set_usage.isChecked()
        s.send_usage = self.set_usage.isChecked()
        cloud.set_install_id(s.install_id if s.send_usage else None)
        try:
            logupload.apply_verbose(s, cloud.get())  # 关了「帮助改善软件」，远程详细日志马上停
        except Exception:
            logging.getLogger(__name__).exception("远程详细日志出错")
        if hasattr(self.engine.store, "check_updates"):
            self.engine.store.check_updates = s.check_data_updates  # 马上生效，不用重开
        s.overlay_corner = "top-right" if self.set_corner.currentIndex() == 0 else "top-left"
        s.badge_position = self.set_badge.currentData() or "top"
        lang = self.set_lang.currentData() or "zh_CN"
        if lang != s.game_lang:
            self.engine.set_game_lang(lang)
        mine = [k for k, v in before.items() if getattr(s, k) != v]
        s.mark_user(*mine)  # 玩家自己改的：以后云控改默认值不碰
        held = [k for k in mine if k in s.forced]
        for k in held:  # 云控正在强制的项：记下玩家要的值，云控撤掉后用它
            s.forced[k] = getattr(s, k)
        if held or usage_changed:
            # 改回强制值，并让语言、数据更新等跟着生效；开关使用统计会换掉匿名编号，
            # 按编号挑的规则（ids、percent 分组）要马上重算，关了统计就马上撤掉（1.1.9）
            try:
                self._apply_cloud_settings(cloud.get())
            except Exception:
                logging.getLogger(__name__).exception("云控设置出错")
        if held:
            QMessageBox.information(self, "设置", "这几项现在按官方临时设置，撤掉后会改回你选的："
                                    + "、".join(SETTING_NAMES.get(k, k) for k in held))
        self.overlay.panel.corner = s.overlay_corner
        self._write_settings()

    def _write_settings(self) -> None:
        """写设置文件；写不进去只提醒一次，免得每改一项弹一次。"""
        if self.engine.settings.save():
            self._save_warned = False
            self._flash_saved()
        elif not getattr(self, "_save_warned", False):
            self._save_warned = True
            QMessageBox.warning(self, "设置", "设置文件写不进去，改动关掉助手后会丢失。")

    def _flash_saved(self) -> None:
        """设置页没有「保存」按钮：改完在页底短暂显示「已保存」，玩家知道改动已经写进去了。"""
        hint = getattr(self, "save_hint", None)
        if hint is None:
            return
        hint.setText(SAVED_TEXT)
        self._saved_timer.start(2000)

    def _recalibrate(self):
        self.engine.reset_calibration()
        QMessageBox.information(self, "重新校准", "已清除卡片位置，下次出现海克斯三选一时会重新校准。")

    # ---------- 更新 ----------

    def check_update(self, manual: bool = False):
        """启动、再次打开助手时各查一次，平时按云控 update.check_minutes 查（默认 3 小时）；
        只提示，用户点了「立即更新」才下载安装。正在查或正在下载时跳过。
        manual=True 是设置页「检查更新」按钮：结果（最新 / 有新版本 / 失败）都弹窗告诉用户。"""
        if not manual and not official.updatable() and not official.available():
            return
        if self._worker and self._worker.isRunning():
            if manual:
                QMessageBox.information(self, "检查更新", "正在检查或下载更新，请稍候。")
            return
        self._data_msg = ""
        self._worker = UpdateWorker("check", parent=self, strict=manual,
                                    data_sync=self._sync_data_now if manual else None)
        self._worker.found.connect(lambda info: self._update_found(info, manual))
        self._worker.cloud.connect(self._apply_cloud)
        if manual:
            self.btn_check.setEnabled(False)
            self.btn_check.setText("检查中…")
            self._worker.data_done.connect(lambda m: setattr(self, "_data_msg", m))
            self._worker.uptodate.connect(lambda: QMessageBox.information(
                self, "检查更新", f"软件已是最新版本（{__version__}）。" + self._data_line()))
            self._worker.failed.connect(self._check_failed)
            self._worker.finished.connect(lambda: (self.btn_check.setEnabled(True),
                                                   self.btn_check.setText("检查更新")))
        self._retire_when_done("_worker", self._worker)
        self._worker.start()

    def _sync_data_now(self) -> str:
        """「检查更新」按钮：马上查统计数据（不管自动更新开关）和官方资料，返回结果。"""
        st = self.engine.store
        changed = st.sync_data(force=True, manual=True)
        if changed:  # 结果在「检查更新」的对话框里说了，右下角不再提示一遍
            self._shown_note = (getattr(st, "data_note", None) or {}).get("id")
        ds = st.dataset
        tail = f"（{ds.patch} 版本，截至 {str(ds.snapshot_at)[5:10]}）" if ds else ""
        deferred = getattr(st, "sync_deferred_reason", None)
        deferred_map = {
            "hold": "正在对局中，统计数据同步已推迟到打完本局。",
            "in_game": "正在对局中，统计数据同步已推迟到打完本局。",
            "ingame": "正在对局中，统计数据同步已推迟到打完本局。",
            "busy": "后台正在同步统计数据，请稍后再试。",
            "locked": "后台正在同步统计数据，请稍后再试。",
            "running": "后台正在同步统计数据，请稍后再试。",
        }
        if changed:
            msg = f"统计数据已更新{tail}。"
        elif deferred:
            key = str(deferred).strip()
            msg = deferred_map.get(key.lower(), key if key.endswith(("。", "！", "!")) else key + "。")
        elif st.sync_error:
            msg = "统计数据这次没连上，稍后会自动再试。"
        else:
            msg = f"统计数据已是最新{tail}。"
        # 官方资料（英雄、海克斯、装备、召唤师技能）平时按云控间隔查（可能 30 天一次），按钮上也马上查一次。
        # 只在换上新一版时多说一句；没变化、连不上都不提，免得多一行看不懂的话
        if hasattr(st, "sync_official"):
            try:
                if st.sync_official(force=True):
                    rev = st.official.status().get("official_revision")
                    msg += f"\n官方资料已更新（第 {rev} 版）。"
            except Exception:
                logging.getLogger(__name__).exception("检查官方资料出错")
        return msg

    def _data_line(self) -> str:
        msg = getattr(self, "_data_msg", "")
        return f"\n{msg}" if msg else ""

    def _check_failed(self, msg: str):
        own_build = not official.updatable()  # 自己打的包不自动更新，不是失败
        logger = logging.getLogger(__name__)
        if own_build:
            logger.info("跳过自动更新（非官方安装包）：%s", msg)
        else:
            logger.warning("检查更新失败：%s", msg)
        box = QMessageBox(QMessageBox.Information if own_build else QMessageBox.Warning, "检查更新",
                          ("这不是官方安装包，不会自动更新。" if own_build else "检查更新失败，请稍后再试。")
                          + self._data_line(), parent=self)
        b_site = box.addButton("官网下载" if official.available() else "下载页", QMessageBox.ActionRole)
        box.addButton("关闭", QMessageBox.RejectRole)
        box.exec()
        if box.clickedButton() is b_site:
            webbrowser.open(update.download_page())

    def _update_found(self, info: dict, manual: bool = False):
        known = (self._update_info or {}).get("version")
        minv = cloud.get().get("min_version") or ""
        if not manual and not (minv and update.is_newer(minv, __version__)) \
                and not cloud.offer_update(info["version"], getattr(self.engine.settings, "install_id", None)):
            # 分批推送还没轮到这台电脑（或暂停了）：先不提示；手动「检查更新」和「最低版本」照常
            self._held_update = info
            logging.getLogger(__name__).info("有新版本 %s，分批推送还没轮到本机，先不提示", info["version"])
            return
        self._update_info = info
        notes = f"<br><span style='color:#9aa8be'>{escape(info['notes'][:200])}</span>" if info.get("notes") else ""
        # 打包后的程序都能先试增量更新；源码运行时只有带安装包地址的才能直接装
        direct = patch.install_root() is not None or (bool(info.get("url")) and not is_portable())
        self.update_text.setText(f"<b style='color:#f0d68a'>有新版本 {escape(str(info['version']))}</b> "
                                 f"<span style='color:#9aa8be'>（当前 {escape(str(__version__))}）</span>{notes}")
        self.btn_update.setText("立即更新" if direct else "去下载")
        self.update_bar.show()
        tray = getattr(self, "tray", None)
        if manual:
            ask = QMessageBox.question(self, "检查更新", f"有新版本 {info['version']}（当前 {__version__}）。"
                                       + (f"\n\n{info['notes']}" if info.get("notes") else "")
                                       + (f"\n\n{self._data_msg}" if getattr(self, "_data_msg", "") else "")
                                       + "\n\n现在更新吗？")
            if ask == QMessageBox.Yes:
                w = self._worker
                if isinstance(w, QObject) and w.isRunning():
                    triggered = [False]

                    def _kick():
                        if not triggered[0]:
                            triggered[0] = True
                            QTimer.singleShot(0, self._start_update)

                    w.finished.connect(_kick)
                else:
                    self._start_update()
        elif tray and known != info["version"]:  # 同一个版本只弹一次通知；对局中先攒着
            text = f"有新版本 {info['version']}，打开主界面点「立即更新」。"
            if self._in_game():
                logging.getLogger(__name__).info("对局中，新版本提示推迟到打完")
                _enqueue_deferred_toast(self, text)
            else:
                self._toast(text)

    def _start_update(self):
        if not self._update_info or (self._worker and self._worker.isRunning()):
            return
        # 源码运行、又没有安装包地址：只能打开下载页
        if patch.install_root() is None and (is_portable() or not self._update_info.get("url")):
            webbrowser.open(cloud.site())
            return
        if self._busy():
            # 选英雄时也不更新：重启那几十秒正好错过选英雄界面，这局就认不出英雄（10-29 日志：1.1.2→1.1.3 更新后 48 局）
            QMessageBox.information(self, "更新", "正在选英雄或对局中，打完这局再更新。")
            return
        self.btn_update.setEnabled(False)
        self.btn_update.setText("更新中…")
        self._update_stage = "准备更新…"
        show_progress(self.update_progress, self._update_stage)
        self._worker = UpdateWorker("download", info=self._update_info, parent=self)
        self._worker.phase.connect(self._update_phase)
        self._worker.progress.connect(
            lambda done, total: show_progress(self.update_progress, self._update_stage.rstrip("…"), done, total))
        self._worker.ready.connect(self._install)
        self._worker.patched.connect(self._apply_patch)
        self._worker.manual.connect(self._offer_manual)
        self._worker.failed.connect(self._update_failed)
        self._retire_when_done("_worker", self._worker)
        self._worker.start()

    def _update_phase(self, text: str):
        self._update_stage = text
        show_progress(self.update_progress, text)

    def _apply_patch(self, changed: list, stale: list):
        show_progress(self.update_progress, "下载完成，正在重启助手…", 1, 1)
        root = patch.install_root()
        try:
            patch.launch_apply(root, changed, stale, self._update_info["version"], relaunch=str(root / "AramHex.exe"))
        except OSError as e:
            return self._update_failed(str(e))
        self.tray.quit()  # 退出让出文件；替换完自动重新打开
        hard_exit_later()

    def _offer_manual(self, reason: str, links: dict | None = None):
        """更新没能在软件里完成：提示原因，按钮直接打开网盘下载（有链接时）或官网下载/下载页。"""
        self.update_progress.hide()
        self.btn_update.setEnabled(True)
        self.btn_update.setText("重试更新")
        links = links or {}
        pan = links.get("portable" if is_portable() else "setup")
        instructions = ("请下载便携版，解压到新目录；退出旧助手后，将旧目录的 userdata 文件夹复制到新目录以保留设置。"
                        if is_portable() else "请下载新版本，直接覆盖安装，设置会保留。")
        text = f"{reason}\n{instructions}" if reason else instructions
        box = QMessageBox(QMessageBox.Information, "更新", text, parent=self)
        b_pan = box.addButton("网盘下载", QMessageBox.AcceptRole) if pan else None
        b_site = box.addButton("官网下载" if official.available() else "下载页",
                               QMessageBox.ActionRole if b_pan is not None else QMessageBox.AcceptRole)
        box.addButton("取消", QMessageBox.RejectRole)
        box.setDefaultButton(b_pan or b_site)
        box.exec()
        if b_pan is not None and box.clickedButton() is b_pan:
            webbrowser.open(pan)
        elif box.clickedButton() is b_site:
            webbrowser.open(update.download_page())

    def _install(self, path: str):
        show_progress(self.update_progress, "下载完成，正在启动安装程序…", 1, 1)
        try:
            update.launch_installer(path)
        except OSError as e:
            return self._update_failed(str(e))
        self.tray.quit()  # 退出让安装程序替换文件；装完会自动重新打开
        hard_exit_later()

    def _update_failed(self, msg: str):
        logging.getLogger(__name__).warning("更新失败：%s", msg)
        self._offer_manual("更新失败。")

    def _ensure_completer(self):
        heroes = self.engine.store.heroes
        if self._names or not heroes:
            return
        comp, self._names = hero_completer(self.engine.store, self)
        comp.activated.connect(self._completer_pick)
        self.search.setCompleter(comp)

    def _completer_pick(self, text: str) -> None:
        comp = self.search.completer()
        if comp is not None and comp.popup() is not None:
            comp.popup().clearSelection()
            comp.popup().setCurrentIndex(QModelIndex())
        hid = self._names.get(text)
        if hid:
            self.engine.set_hero(hid)
            self.search.clear()
            self.search_feedback.hide()

    def _clear_hero(self) -> None:
        self.search.clear()
        self.search_feedback.hide()
        self.engine.set_hero(None)

    def _search_pick(self):
        comp = self.search.completer()
        if comp is not None:
            popup = comp.popup()
            if popup is not None and popup.isVisible() and popup.currentIndex().isValid():
                sel = popup.selectionModel()
                if sel is None or sel.hasSelection():
                    return
        t = self.search.text().strip()
        if not t:
            self.search_feedback.hide()
            return
        hid = self.engine.store.resolve_hero(self._names.get(t, t))
        if not hid:
            self.search_feedback.show()
            return
        self.engine.set_hero(hid)
        self.search.clear()
        self.search_feedback.hide()

    def _set_candidates(self, cands):
        ids = [c.get("id") for c in cands]
        if ids == self._cand_ids:
            return
        self._cand_ids = ids
        while self.cands.count():
            it = self.cands.takeAt(0)
            if it.widget():
                it.widget().deleteLater()
        if cands:
            self.cands.addWidget(theme.mark(QLabel("候选："), muted=True))
        for c in cands[:6]:
            b = theme.mark(QPushButton(c.get("name") or c.get("id")), chip=True)
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(lambda _=False, hid=c.get("id"): (self.search_feedback.hide(), self.engine.set_hero(hid)))
            self.cands.addWidget(b)
        self.cands.addStretch(1)

    # ---------- 刷新 ----------

    @staticmethod
    def _set_html(widget, html: str) -> None:
        _set_widget_html(widget, html)

    def refresh(self):
        if not self.isVisible():
            return
        snap = self.engine.snapshot()
        self._ensure_completer()
        dd = snap.get("data", {})
        v = snap.get("vision", {})
        phase = snap.get("phase")
        dot = PHASE_DOT.get(phase, "#6d7b91")
        dot_html = f"<span style='color:{dot}'>●</span> "
        sep = " <span style='color:#44546d'>·</span> "
        status_data = data_status_html(dd)
        self._set_html(
            self.status,
            f"<span style='color:#9aa8be'>状态：</span>{dot_html}<span style='color:#eef2f8'>{escape(str(PHASE_CN.get(phase, phase)))}</span><br>"
            f"<span style='color:#9aa8be'>海克斯识别：</span><span style='color:#eef2f8'>{escape(str(VISION_CN.get(v.get('status'), v.get('status'))))}</span>"
            f"{' · <span style=\"color:#ff7a6b\">游戏可能是全屏模式，无法识别。请在游戏内设置-窗口模式中选择无边框/窗口。</span>' if v.get('blank') else ''}<br>"
            f"<span style='color:#9aa8be'>数据：</span><span style='color:#c8aa6e'>{escape(str(BANDS.get(dd.get('band_effective'), '全体')))}</span>"
            f"{sep}<span style='color:#b2c0d6'>{status_data}</span>")
        if hasattr(self, "about_data"):
            self._set_html(self.about_data, "统计数据：" + status_data)
        dp = dd.get("data_progress")
        if dp:
            show_progress(self.data_progress, "统计数据更新中", dp.get("done"), dp.get("total"))
        else:
            self.data_progress.hide()

        h, hid = snap.get("hero"), snap.get("hero_id")
        show_win = snap.get("settings", {}).get("show_winrate", True)
        d = self.engine.hero_panel(hid) if hid else None
        b = self.engine.hero_brief(hid) if (h and hid) else {}
        if h:
            r = (d or {}).get("rank") or {}
            rating = []
            if b.get("grade"):
                gcol = GRADE_HEX.get(b["grade"], "#eef2f8")
                rating.append(f"<b style='color:{gcol}'>评级 {escape(str(b['grade']))}</b>")
            if b.get("rank"):
                rating.append(f"<span style='color:#d4deed'>胜率排名 {b['rank']}/{b.get('total') or '?'}</span>")
            if show_win and r.get("win") is not None:
                rating.append(f"<span style='color:#5fd38d'>胜率 {_pct(r['win'])}</span>")
            if r.get("pick") is not None:
                rating.append(f"<span style='color:#9aa8be'>出场率 {_pct(r['pick'])}</span>")
            tail = f"<br>{sep.join(rating)}" if rating else ""
            self._set_html(
                self.hero_label,
                f"<span style='font-size:18px;color:#f3ebd8'><b>{escape(str(h.get('name') or ''))}</b></span> "
                f"<span style='color:#9aa8be'>{escape(str(h.get('nick') or ''))}</span>{tail}")
        else:
            self._set_html(self.hero_label, "<b style='color:#b2c0d6'>未识别到英雄，请手动选择</b>")
        cs = snap.get("champ_select")
        if cs and (cs.get("bench") or cs.get("cards")):
            from .overlay import champ_select_summary
            self._set_html(self.cs_label, champ_select_summary(cs, show_win))
            self.cs_label.show()
        else:
            self.cs_label.hide()
        self._set_candidates(snap.get("candidates") or [])

        brief_key = (b.get("grade"), b.get("rank"), b.get("total")) if h else None
        key = (hid, id(d), d.get("date"), d.get("data_revision"), d.get("official_revision"),
               d.get("official_origin"), self.engine.icons.version, dd.get("band_effective"), show_win, brief_key) if d else None
        if d and self._panel_hero != key:
            self._panel_hero = key
            self._set_html(self.tab_hero, self._hero_html(d, show_win))
        elif not d:
            self._panel_hero = None
            self._set_html(self.tab_hero, "<span style='color:#9aa8be'>还没有选英雄</span>")
        self._render_offer(snap.get("evaluation"), show_win,
                           (snap.get("offer") or {}).get("pending_columns"))

    def _show_icon_tip(self, href: str) -> None:
        tip = buildview.tooltip_from_href(href)
        if tip:
            QToolTip.showText(QCursor.pos(), tip, self.tab_hero)
        else:
            QToolTip.hideText()

    def _hero_html(self, d, show_win) -> str:
        blocks = []
        for line in buildview.lines(d, self.engine.icons, show_win, size=28):
            top_gap = 8 if (blocks and "<b style='color:" in line and not line.startswith("　")) else 4
            blocks.append(f"<div style='margin:{top_gap}px 0 3px 0'>{line}</div>")
        sk = buildview.skills_line(d, show_win)
        if sk:
            blocks.append(f"<div style='margin:8px 0 3px 0'>{sk}</div>")
        top = [a for a in d.get("augments", []) if a.get("delta") is not None and a.get("sample") != "low"]
        top.sort(key=lambda a: -a["delta"])
        if top:
            blocks.append("<div style='margin:10px 0 4px 0'><b style='color:#e6c77c'>推荐海克斯</b></div>")
            for a in top[:8]:
                rcol = RARITY_COLOR.get(a.get("rarity"), "#9aa8be")
                rcn = RARITY_CN.get(a.get("rarity"), "")
                tier = escape(str(a.get("tier") or ""))
                meta = f"<span style='color:{rcol}'>{rcn}</span>" if rcn else ""
                if tier:
                    meta += f" <span style='color:#9aa8be'>{tier}</span>"
                blocks.append(f"<div style='margin:3px 0'>　<span style='color:#eef2f8'>{escape(str(a['name']))}</span> {meta} "
                              f"<b style='color:#5fd38d'>{a['delta']:+.1f}</b></div>")
        return "".join(blocks)

    def _render_offer(self, ev, show_win, pending=None):
        frames = getattr(self, "offer_frames", ())
        grid = getattr(self, "offer_grid", None)
        if not ev:
            _set_widget_html(self.offer_advice, "<span style='color:#9aa8be'>未在选海克斯</span>")
            for i, lab in enumerate(self.offer_cards):
                _set_widget_html(lab, "")
                if i < len(frames):
                    vis = i < 3
                    frames[i].setVisible(vis)
                    _set_card_verdict(frames[i], "")
                    if grid is not None:
                        grid.setColumnStretch(i, 1 if vis else 0)
            return
        waiting = any(pending or ())
        pk = recommend.pentakill_text(ev.get("pentakill")) if not waiting else ""
        advice = "卡片更新中，等待识别确认" if waiting else ev['advice']
        _set_widget_html(
            self.offer_advice,
            f"<span style='color:#c8aa6e'>◆</span> <b style='font-size:15px;color:#f3ebd8'>{escape(str(advice))}</b>"
            + (f"<br><span style='color:#c89bff'>{escape(pk)}</span>" if pk else ""))
        cols = max(3, min(len(self.offer_cards), len(ev["slots"])))
        for i, fr in enumerate(frames):
            vis = i < cols
            fr.setVisible(vis)
            if grid is not None:
                grid.setColumnStretch(i, 1 if vis else 0)
            if not vis and i < len(self.offer_cards):
                _set_card_verdict(fr, "")
                _set_widget_html(self.offer_cards[i], "")
        for i, (lab, r) in enumerate(zip(self.offer_cards, ev["slots"])):
            fr = frames[i] if i < len(frames) else None
            if pending and r["index"] < len(pending) and pending[r["index"]]:
                _set_card_verdict(fr, "")
                _set_widget_html(lab, "<span style='color:#777'>识别中…</span>")
                continue
            _set_card_verdict(fr, r["verdict"])
            v, col = VERDICT_CN.get(r["verdict"], VERDICT_CN["unknown"])
            if r["verdict"] == "best" and r.get("sample_warning"):
                v = "相对较好，仅供参考"
            lines = [f"<b style='color:{col};font-size:13px'>{escape(str(v))}</b>",
                     f"<b style='color:#f3ebd8;font-size:14px'>{escape(str(r.get('name') or '未识别'))}</b>"]
            rcol = RARITY_COLOR.get(r.get("rarity"), "#9aa8be")
            meta_parts = []
            rcn = RARITY_CN.get(r.get("rarity"), "")
            if rcn:
                meta_parts.append(f"<span style='color:{rcol}'>{rcn}</span>")
            if r.get("tier"):
                meta_parts.append(f"<span style='color:#9aa8be'>{escape(str(r['tier']))}级</span>")
            if meta_parts:
                lines.append(" ".join(meta_parts))
            if r["verdict"] == "nodata":
                note = recommend.NEW_NOTE if r.get("basis") == "new" else recommend.NODATA_NOTE
                lines.append(f"<span style='color:#9aa8be'>{escape(str(note))}</span>")
            if r.get("basis") == "pbe":
                pbe = f"测试服 {r['pbe_games']} 局 · 胜率 {_pct(r['pbe_win'])}，" if r.get("pbe_games") else ""
                lines.append(f"<span style='color:#9aa8be'>{pbe}{escape(str(recommend.PBE_NOTE))}</span>")
            if r.get("score") is not None:
                s = f"<b style='color:#eef2f8'>{r['score']:+.1f}</b>"
                if show_win and recommend.win_text(r):
                    s += f" <span style='color:#4a5d78'>·</span> <span style='color:#c7d4e6'>{escape(str(recommend.win_text(r)))}</span>"
                if r.get("thin") or r.get("sample_warning"):
                    warn = "⚠ 样本太少" if r.get("thin") == "too_few" else "样本偏少"
                    s += f" <span style='color:#4a5d78'>·</span> <span style='color:#ff7a6b'>{warn}</span>"
                lines.append(s)
            _set_widget_html(lab, "<br>".join(lines))

    # ---------- 窗口行为 ----------

    COMPACT_HEIGHT = 560  # 比这矮（小屏、高缩放）就收紧间距，把地方留给标签页里的内容

    def resizeEvent(self, e):
        super().resizeEvent(e)
        compact = self.height() < self.COMPACT_HEIGHT
        if compact == self._compact:
            return
        self._compact = compact
        self._root_layout.setContentsMargins(*((16, 6, 16, 6) if compact else (16, 12, 16, 12)))
        self._root_layout.setSpacing(5 if compact else 10)
        for lay in self._card_layouts:
            lay.setContentsMargins(*((14, 5, 14, 5) if compact else (14, 10, 14, 10)))
            lay.setSpacing(4 if compact else 6)
        size = 26 if compact else 40
        self._logo.setPixmap(app_icon().pixmap(size, size))
        self.about_data.setVisible(not compact)  # 上面状态里有同样的内容
        self.about_note.setVisible(not compact)

    def show_and_raise(self):
        screen = self.screen() or QApplication.primaryScreen()
        if screen:
            available = screen.availableGeometry()
            self.resize(min(self.width(), max(360, available.width() - 16)),
                        min(self.height(), max(260, available.height() - 48)))
        self.show()
        self.setWindowState(self.windowState() & ~Qt.WindowMinimized)
        screens = [s.availableGeometry() for s in QApplication.screens()]
        if screen is not None:
            avail_cur = screen.availableGeometry()
            if avail_cur not in screens:
                screens.insert(0, avail_cur)
        frame = self.frameGeometry()
        min_w = min(80, max(1, frame.width()))
        min_h = min(40, max(1, frame.height()))
        on_screen = any(
            (inter := g.intersected(frame)).width() >= min_w and inter.height() >= min_h
            for g in screens
        )
        if screens and not on_screen:
            target = screen.availableGeometry() if screen else screens[0]
            x = max(target.left(), target.left() + (target.width() - self.width()) // 2)
            y = max(target.top(), target.top() + (target.height() - self.height()) // 2)
            self.move(x, y)
        self.raise_()
        self.activateWindow()
        self.refresh()

    def shutdown(self) -> None:
        """退出前停掉全部定时器并脱离仍在运行的后台线程，防止 Qt 析构 Abort。"""
        for t in self.findChildren(QTimer):
            try:
                t.stop()
            except RuntimeError:
                pass
        for name in ("timer", "_update_timer", "_notify_timer", "_saved_timer", "_welcome_timer"):
            t = getattr(self, name, None)
            if t is not None:
                try:
                    t.stop()
                except RuntimeError:
                    pass
        for attr in ("_worker", "_rank_worker"):
            w = getattr(self, attr, None)
            setattr(self, attr, None)
            _detach_worker(w)

    def closeEvent(self, e):
        if QApplication.instance().property("quitting"):
            self.shutdown()
            e.accept()
            return
        e.ignore()
        self.hide()
        if not self._hint_shown and QSystemTrayIcon.isSystemTrayAvailable():
            self._hint_shown = True
            tray = getattr(self, "tray", None)
            if tray:
                tray.showMessage("海克斯大乱斗助手", "助手仍在后台运行，右下角托盘图标可以重新打开或退出。",
                                 app_icon(), 4000)


class Tray(QSystemTrayIcon):
    def __init__(self, engine, window: MainWindow, overlay):
        super().__init__(app_icon())
        self.engine, self.window, self.overlay = engine, window, overlay
        panel = getattr(overlay, "panel", None)
        if panel is not None:
            panel.on_quit = self.quit
        self._last_tip = f"海克斯大乱斗助手 v{__version__}"
        self.setToolTip(self._last_tip)
        m = QMenu()
        m.setObjectName("tray")
        m.addAction("打开主界面", window.show_and_raise)
        m.addAction("重新识别", engine.rescan)
        m.addAction("检查更新", lambda: (window.show_and_raise(), window.check_update(manual=True)))
        self.messageClicked.connect(window.show_and_raise)
        self.act_auto = QAction("开机自动启动", m, checkable=True)
        self.act_auto.setChecked(autostart.is_enabled())
        self.act_auto.toggled.connect(self._toggle_auto)
        m.addAction(self.act_auto)
        m.aboutToShow.connect(self.sync_autostart)  # 设置页、别的程序改过注册表：打开菜单时按实际状态显示
        m.addSeparator()
        m.addAction("退出", self.quit)
        self.setContextMenu(m)
        self._menu = m
        self.destroyed.connect(self._cleanup_menu)
        self.activated.connect(self._activated)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tooltip)
        self.timer.start(3000)

    def _cleanup_menu(self, *_) -> None:
        m = getattr(self, "_menu", None)
        if m is not None:
            self._menu = None
            try:
                m.close()
                m.deleteLater()
            except RuntimeError:
                pass

    def _activated(self, reason):
        if reason in (QSystemTrayIcon.DoubleClick, QSystemTrayIcon.Trigger):
            self.window.show_and_raise()

    def sync_autostart(self) -> None:
        _set_checked_quietly(self.act_auto, autostart.is_enabled())

    def _toggle_auto(self, on: bool):
        try:
            autostart.set_enabled(on)
        except OSError as e:
            self.sync_autostart()  # 没写进去：勾改回实际状态（1.1.9 以前勾变了、实际没写，玩家不知道）
            self.showMessage("开机自动启动", f"设置失败：{e}", app_icon(), 6000)
        self.window.sync_autostart()

    def _tooltip(self):
        s = self.engine.snapshot()
        h = s.get("hero")
        tip = (f"海克斯大乱斗助手 v{__version__}\n" + PHASE_CN.get(s.get("phase"), "")
               + (f"\n英雄：{h['name']}" if h else ""))
        if tip != self._last_tip:
            self._last_tip = tip
            self.setToolTip(tip)

    def quit(self):
        self.timer.stop()
        self.hide()
        self._cleanup_menu()
        if getattr(self, "window", None) is not None and hasattr(self.window, "shutdown"):
            self.window.shutdown()
        if getattr(self, "overlay", None) is not None and hasattr(self.overlay, "close"):
            self.overlay.close()
        quit_app(self.engine)
