"""主界面的海克斯暗金（Hextech Obsidian & Gold）视觉体系：自己画，Win10、Win11 一个样。

统一用 Qt 自带的 Fusion 打底，再用严格限域的样式表与暗金色板定颜色、圆角和间距，不依赖系统主题。
只管主窗口（QMainWindow#main）、对话框（QDialog）、托盘菜单（QMenu#tray）和英雄搜索列表（QListView#heroPopup）；
游戏里的浮窗（overlay.py）有自己的独立深色样式，这里一条规则都不能落到它身上。
"""

from __future__ import annotations

from importlib import resources

from PySide6.QtCore import Qt, QTranslator
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication, QStyleFactory, QWidget

# ---------- 海克斯暗金色板 Token ----------
BG = "#0b1018"
CARD = "#121a26"
ELEVATED = "#172132"
INPUT_BG = "#0b1019"
LINE = "#1e2b3e"
FIELD = "#2a3b55"
GOLD_DIM = "#5e4c2e"
TEXT = "#eef2f8"
IVORY = "#f3ebd8"
MUTED = "#9aa8be"
ACCENT = "#c8aa6e"
ACCENT_DARK = "#b08f52"
ACCENT_BRIGHT = "#f0d68a"
GOOD = "#5fd38d"
LINK_BLUE = "#72b8ff"

# 有的 Win10（精简系统、英文系统）界面字体是宋体或没有中文的 Segoe UI，所以写死顺序
FONTS = ("Microsoft YaHei UI", "Microsoft YaHei", "Microsoft JhengHei UI", "Segoe UI")

# 供浮窗（overlay.py）内部拼接的样式片段（不放入全局 _QSS，避免破坏作用域隔离）
TOOLTIP_QSS = (
    "QToolTip{background:#121a28;color:#f3ebd8;border:1px solid #5e4c2e;"
    "border-radius:6px;padding:5px 8px;font-size:12px}"
)

SCROLLBAR_QSS = (
    "QScrollBar:vertical{background:transparent;width:8px;margin:2px 1px 2px 1px}"
    "QScrollBar::handle:vertical{background:#27364d;min-height:28px;border-radius:4px}"
    "QScrollBar::handle:vertical:hover{background:#c8aa6e}"
    "QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical,"
    "QScrollBar::add-page:vertical,QScrollBar::sub-page:vertical{background:transparent;height:0px}"
    "QScrollBar:horizontal{background:transparent;height:8px;margin:1px 2px 1px 2px}"
    "QScrollBar::handle:horizontal{background:#27364d;min-width:28px;border-radius:4px}"
    "QScrollBar::handle:horizontal:hover{background:#c8aa6e}"
    "QScrollBar::add-line:horizontal,QScrollBar::sub-line:horizontal,"
    "QScrollBar::add-page:horizontal,QScrollBar::sub-page:horizontal{background:transparent;width:0px}"
)

# 注意：_QSS 中每条规则的每个选择器必须严格以
# ("QMainWindow#main", "QDialog", "QMenu#tray", "QListView#heroPopup") 开头，
# 且规则前不写 CSS 注释，以保证样式作用域契约检查稳定通过。
_QSS = """
QMainWindow#main, QDialog { background: %(BG)s; color: %(TEXT)s; }
QMainWindow#main QWidget, QDialog QWidget, QMenu#tray { font-family: %(FONTS)s; font-size: 13px; color: %(TEXT)s; }
QMainWindow#main QWidget#page, QMainWindow#main QScrollArea, QMainWindow#main QWidget#qt_scrollarea_viewport,
QDialog QWidget#page, QDialog QScrollArea, QDialog QWidget#qt_scrollarea_viewport { background: transparent; }
QMainWindow#main QLabel, QDialog QLabel, QMainWindow#main QCheckBox { color: %(TEXT)s; background: transparent; }
QMainWindow#main QLabel[muted="true"], QDialog QLabel[muted="true"] { color: %(MUTED)s; }
QMainWindow#main QLabel[field="true"] { color: #b2c0d6; font-weight: 600; }
QMainWindow#main QLabel#versionPill {
    color: %(ACCENT_BRIGHT)s; background: rgba(200, 170, 110, 0.14); border: 1px solid rgba(200, 170, 110, 0.42);
    border-radius: 9px; padding: 1px 8px; font-size: 11px; font-weight: 600; }
QMainWindow#main QLabel#rankTag {
    color: %(ACCENT_BRIGHT)s; background: rgba(200, 170, 110, 0.12); border: 1px solid rgba(200, 170, 110, 0.34);
    border-radius: 9px; padding: 1px 9px; font-size: 12px; }
QMainWindow#main QLabel#offerAdvice {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #1d1a14, stop:0.45 #151d2b, stop:1 #101723);
    border: 1px solid %(GOLD_DIM)s; border-radius: 9px; padding: 8px 12px; color: %(IVORY)s; }

QDialog QFrame#helpCard {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #141d2c, stop:1 %(CARD)s);
    border: 1px solid %(LINE)s; border-radius: 10px; }
QMainWindow#main QFrame#statusCard {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #10202e, stop:0.38 #121a26, stop:1 #0f1622);
    border: 1px solid #22354d; border-radius: 10px; }
QMainWindow#main QFrame#heroCard {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #162032, stop:1 %(CARD)s);
    border: 1px solid #3c3425; border-radius: 10px; }
QMainWindow#main QFrame#footer {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #131c2b, stop:1 #0e1521);
    border: 1px solid #243248; border-radius: 8px; }
QMainWindow#main QFrame#notice {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #231c10, stop:1 #191510);
    border: 1px solid %(ACCENT)s; border-radius: 10px; }
QMainWindow#main QFrame#offerCard {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #141d2d, stop:1 #0f1622);
    border: 1px solid #223047; border-radius: 10px; }
QMainWindow#main QFrame#offerCard[verdict="best"] {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #122823, stop:1 #0e191b);
    border: 1.5px solid %(GOOD)s; }
QMainWindow#main QFrame#offerCard[verdict="ok"] {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #122036, stop:1 #0f1726);
    border: 1px solid #457cc7; }
QMainWindow#main QFrame#offerCard[verdict="reroll"] {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #26161b, stop:1 #15131c);
    border: 1px solid #8a4242; }

QMainWindow#main QPushButton, QDialog QPushButton {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #1b273b, stop:1 #141e2e);
    color: %(TEXT)s; border: 1px solid %(FIELD)s; border-radius: 6px; padding: 4px 14px; min-height: 18px; }
QMainWindow#main QPushButton:hover, QDialog QPushButton:hover {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #23334c, stop:1 #1a263b);
    border-color: %(ACCENT)s; color: %(ACCENT_BRIGHT)s; }
QMainWindow#main QPushButton:pressed, QDialog QPushButton:pressed {
    background: #101724; border-color: %(ACCENT_BRIGHT)s; }
QMainWindow#main QPushButton:focus, QDialog QPushButton:focus { border-color: %(ACCENT)s; }
QMainWindow#main QPushButton:disabled, QDialog QPushButton:disabled {
    background: #111620; color: #5b677a; border-color: %(LINE)s; }
QMainWindow#main QPushButton[primary="true"], QDialog QPushButton:default {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #352b17, stop:1 #221c10);
    color: %(ACCENT_BRIGHT)s; border-color: %(ACCENT)s; font-weight: 600; }
QMainWindow#main QPushButton[primary="true"]:hover, QDialog QPushButton:default:hover {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #493a1e, stop:1 #2e2514);
    border-color: %(ACCENT_BRIGHT)s; color: #fff3c7; }
QMainWindow#main QPushButton[primary="true"]:pressed, QDialog QPushButton:default:pressed {
    background: #1e180d; border-color: %(ACCENT_DARK)s; }
QMainWindow#main QPushButton[primary="true"]:disabled, QDialog QPushButton:default:disabled {
    background: #232018; border-color: #4b402a; color: #7e7054; }
QMainWindow#main QPushButton[ghost="true"] {
    background: rgba(20, 29, 44, 0.72); color: #b2c0d6; border: 1px solid #26344a; }
QMainWindow#main QPushButton[ghost="true"]:hover {
    color: %(ACCENT_BRIGHT)s; border-color: %(ACCENT)s; background: rgba(200, 170, 110, 0.10); }
QMainWindow#main QPushButton[ghost="true"]:pressed {
    background: rgba(14, 21, 33, 0.92); border-color: %(ACCENT_DARK)s; color: %(IVORY)s; }
QMainWindow#main QPushButton[ghost="true"]:disabled {
    background: #111620; color: #5b677a; border-color: %(LINE)s; }
QMainWindow#main QPushButton[chip="true"] {
    background: rgba(200, 170, 110, 0.10); color: %(ACCENT_BRIGHT)s;
    border: 1px solid rgba(200, 170, 110, 0.36); border-radius: 10px; padding: 2px 10px; min-height: 16px; }
QMainWindow#main QPushButton[chip="true"]:hover {
    background: rgba(200, 170, 110, 0.22); border-color: %(ACCENT_BRIGHT)s; }
QMainWindow#main QPushButton[chip="true"]:pressed {
    background: rgba(200, 170, 110, 0.30); border-color: %(ACCENT_DARK)s; color: #fff3c7; }
QMainWindow#main QPushButton[chip="true"]:disabled {
    background: #121822; color: #5b677a; border-color: %(LINE)s; }
QDialog QPushButton { min-width: 64px; }

QMainWindow#main QLineEdit, QMainWindow#main QComboBox, QDialog QLineEdit {
    background: %(INPUT_BG)s; color: %(TEXT)s; border: 1px solid %(FIELD)s; border-radius: 6px; padding: 3px 9px; min-height: 20px;
    selection-background-color: #36507a; selection-color: #ffffff; }
QMainWindow#main QLineEdit:hover, QMainWindow#main QComboBox:hover { border-color: #465d80; background: #0f1623; }
QMainWindow#main QLineEdit:focus, QMainWindow#main QComboBox:focus, QMainWindow#main QComboBox:on, QDialog QLineEdit:focus {
    border-color: %(ACCENT)s; background: #0d131e; }
QMainWindow#main QLineEdit:disabled, QMainWindow#main QComboBox:disabled { background: #10151f; color: #5b677a; }
QMainWindow#main QKeySequenceEdit { background: transparent; border: none; }
QMainWindow#main QComboBox { padding-right: 26px; combobox-popup: 0; }
QMainWindow#main QComboBox::drop-down { subcontrol-origin: border; subcontrol-position: center right; width: 26px; border: none; }
QMainWindow#main QComboBox::down-arrow { image: url("%(CHEVRON)s"); width: 12px; height: 12px; }
QMainWindow#main QComboBox QAbstractItemView, QListView#heroPopup {
    background: #101724; color: %(TEXT)s; border: 1px solid %(GOLD_DIM)s; padding: 4px; outline: none;
    font-family: %(FONTS)s; font-size: 13px; }
QMainWindow#main QComboBox QAbstractItemView::item, QListView#heroPopup::item {
    min-height: 26px; padding: 0 8px; border-radius: 4px; color: %(TEXT)s; }
QMainWindow#main QComboBox QAbstractItemView::item:hover, QListView#heroPopup::item:hover {
    background: rgba(200, 170, 110, 0.14); color: %(IVORY)s; }
QMainWindow#main QComboBox QAbstractItemView::item:selected, QListView#heroPopup::item:selected {
    background: rgba(200, 170, 110, 0.24); color: %(ACCENT_BRIGHT)s; }

QMainWindow#main QCheckBox { spacing: 8px; }
QMainWindow#main QCheckBox:hover { color: %(IVORY)s; }
QMainWindow#main QCheckBox:pressed { color: %(ACCENT_BRIGHT)s; }
QMainWindow#main QCheckBox:disabled { color: #5b677a; }
QMainWindow#main QCheckBox::indicator { width: 16px; height: 16px; border: 1px solid #364863; border-radius: 4px; background: %(INPUT_BG)s; }
QMainWindow#main QCheckBox::indicator:hover { border-color: %(ACCENT)s; background: #111926; }
QMainWindow#main QCheckBox::indicator:pressed { border-color: %(ACCENT_BRIGHT)s; background: #162235; }
QMainWindow#main QCheckBox::indicator:checked {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #dfc07c, stop:1 #b3914f);
    border-color: %(ACCENT)s; image: url("%(CHECK)s"); }
QMainWindow#main QCheckBox::indicator:checked:hover { border-color: %(ACCENT_BRIGHT)s; }
QMainWindow#main QCheckBox::indicator:checked:pressed { border-color: %(ACCENT_DARK)s; }
QMainWindow#main QCheckBox::indicator:disabled { background: #121822; border-color: %(LINE)s; }
QMainWindow#main QCheckBox::indicator:checked:disabled {
    background: #3d3525; border-color: #4f4531; image: url("%(CHECK)s"); }

QMainWindow#main QTabWidget::pane {
    border: 1px solid %(LINE)s; border-radius: 10px;
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 %(CARD)s, stop:1 #0d131d);
    top: 6px; margin-bottom: 6px; }
QMainWindow#main QTabWidget::tab-bar { left: 2px; }
QMainWindow#main QTabBar { background: transparent; qproperty-drawBase: 0; }
QMainWindow#main QTabBar::tab {
    background: transparent; color: %(MUTED)s; border: none; border-radius: 6px;
    padding: 6px 16px; margin-right: 4px; min-height: 18px; font-weight: 600; }
QMainWindow#main QTabBar::tab:hover { background: rgba(255, 255, 255, 0.05); color: %(TEXT)s; }
QMainWindow#main QTabBar::tab:selected {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #352b17, stop:1 #241d10);
    color: %(ACCENT_BRIGHT)s; border: 1px solid %(ACCENT)s; }
QMainWindow#main QTabBar::tab:focus { border: 1px solid %(ACCENT_BRIGHT)s; }

QMainWindow#main QProgressBar {
    background: #0a0f18; border: 1px solid #24334a; border-radius: 8px;
    color: %(IVORY)s; text-align: center; font-size: 12px; }
QMainWindow#main QProgressBar::chunk {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #12545c, stop:0.6 #185e49, stop:1 #6e5525);
    border-radius: 7px; }

QMainWindow#main QScrollBar:vertical, QDialog QScrollBar:vertical, QListView#heroPopup QScrollBar:vertical { background: transparent; width: 10px; margin: 2px; }
QMainWindow#main QScrollBar:horizontal, QDialog QScrollBar:horizontal, QListView#heroPopup QScrollBar:horizontal { background: transparent; height: 10px; margin: 2px; }
QMainWindow#main QScrollBar::handle, QDialog QScrollBar::handle, QListView#heroPopup QScrollBar::handle { background: #27364d; border-radius: 3px; }
QMainWindow#main QScrollBar::handle:vertical, QDialog QScrollBar::handle:vertical, QListView#heroPopup QScrollBar::handle:vertical { min-height: 28px; }
QMainWindow#main QScrollBar::handle:horizontal, QDialog QScrollBar::handle:horizontal, QListView#heroPopup QScrollBar::handle:horizontal { min-width: 28px; }
QMainWindow#main QScrollBar::handle:hover, QDialog QScrollBar::handle:hover, QListView#heroPopup QScrollBar::handle:hover { background: %(ACCENT)s; }
QMainWindow#main QScrollBar::add-line, QMainWindow#main QScrollBar::sub-line,
QDialog QScrollBar::add-line, QDialog QScrollBar::sub-line,
QListView#heroPopup QScrollBar::add-line, QListView#heroPopup QScrollBar::sub-line { width: 0; height: 0; }
QMainWindow#main QScrollBar::add-page, QMainWindow#main QScrollBar::sub-page,
QDialog QScrollBar::add-page, QDialog QScrollBar::sub-page,
QListView#heroPopup QScrollBar::add-page, QListView#heroPopup QScrollBar::sub-page { background: transparent; }

QMainWindow#main QAbstractScrollArea::corner, QDialog QAbstractScrollArea::corner { background: transparent; }

QMainWindow#main QMenu, QDialog QMenu {
    background: #0f1623; color: %(TEXT)s; border: 1px solid %(GOLD_DIM)s; padding: 5px; }
QMainWindow#main QMenu::item, QDialog QMenu::item {
    padding: 6px 22px 6px 14px; border-radius: 4px; color: %(TEXT)s; }
QMainWindow#main QMenu::item:selected, QDialog QMenu::item:selected {
    background: rgba(200, 170, 110, 0.20); color: %(ACCENT_BRIGHT)s; }
QMainWindow#main QMenu::item:disabled, QDialog QMenu::item:disabled {
    color: #5b677a; background: transparent; }
QMainWindow#main QMenu::separator, QDialog QMenu::separator {
    height: 1px; background: %(LINE)s; margin: 5px 8px; }

QMainWindow#main QToolTip, QDialog QToolTip, QMenu#tray QToolTip, QListView#heroPopup QToolTip {
    background: #121a28; color: %(IVORY)s; border: 1px solid %(GOLD_DIM)s;
    border-radius: 6px; padding: 5px 8px; font-size: 12px; }

QMenu#tray { background: #0f1623; color: %(TEXT)s; border: 1px solid %(GOLD_DIM)s; padding: 5px; }
QMenu#tray::item { padding: 7px 26px 7px 30px; border-radius: 4px; }
QMenu#tray::item:selected { background: rgba(200, 170, 110, 0.20); color: %(ACCENT_BRIGHT)s; }
QMenu#tray::item:disabled { color: #5b677a; background: transparent; }
QMenu#tray::separator { height: 1px; background: %(LINE)s; margin: 5px 8px; }
QMenu#tray::indicator { width: 14px; height: 14px; left: 9px; border: 1px solid #364863; border-radius: 3px; background: %(INPUT_BG)s; }
QMenu#tray::indicator:checked {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #dfc07c, stop:1 #b3914f);
    border-color: %(ACCENT)s; image: url("%(CHECK)s"); }
"""


def asset(name: str) -> str:
    return str(resources.files("lolhex.ui").joinpath(name)).replace("\\", "/")


def stylesheet() -> str:
    return _QSS % {**{k: v for k, v in globals().items() if k.isupper() and isinstance(v, str)},
                   "FONTS": ", ".join(f'"{f}"' for f in FONTS),
                   "CHECK": asset("check.png"), "CHEVRON": asset("chevron.png")}


def palette() -> QPalette:
    """样式表没管到的地方（链接、选中文字、占位字、禁用态、立体边线与原生对话框底色）也用同一套暗金深色。"""
    p = QStyleFactory.create("Fusion").standardPalette()
    for role, color in (
        (QPalette.Window, BG),
        (QPalette.WindowText, TEXT),
        (QPalette.Base, INPUT_BG),
        (QPalette.AlternateBase, CARD),
        (QPalette.ToolTipBase, "#121a28"),
        (QPalette.ToolTipText, IVORY),
        (QPalette.Text, TEXT),
        (QPalette.Button, ELEVATED),
        (QPalette.ButtonText, TEXT),
        (QPalette.BrightText, IVORY),
        (QPalette.Light, "#243248"),
        (QPalette.Midlight, "#1a2538"),
        (QPalette.Mid, CARD),
        (QPalette.Dark, "#090d14"),
        (QPalette.Shadow, "#05070c"),
        (QPalette.Highlight, ACCENT),
        (QPalette.HighlightedText, "#0a0f18"),
        (QPalette.Accent, ACCENT),
        (QPalette.Link, LINK_BLUE),
        (QPalette.LinkVisited, ACCENT),
        (QPalette.PlaceholderText, "#78879e"),
    ):
        p.setColor(role, QColor(color))
    for role, color in (
        (QPalette.WindowText, "#5b677a"),
        (QPalette.Text, "#5b677a"),
        (QPalette.ButtonText, "#5b677a"),
        (QPalette.PlaceholderText, "#455164"),
        (QPalette.Button, "#111620"),
        (QPalette.Base, "#0c111a"),
        (QPalette.Highlight, "#2a364a"),
        (QPalette.HighlightedText, "#7a879b"),
    ):
        p.setColor(QPalette.Disabled, role, QColor(color))
    return p


# 安装包不带 Qt 的翻译文件：对话框按钮、输入框右键菜单本来是英文
_ZH = {"OK": "确定", "&OK": "确定", "Cancel": "取消", "&Cancel": "取消", "&Yes": "是", "&No": "否", "Close": "关闭", "&Close": "关闭",
       "&Undo": "撤销", "&Redo": "重做", "Cu&t": "剪切", "&Copy": "复制", "&Paste": "粘贴", "Delete": "删除", "Select All": "全选",
       "Copy &Link Location": "复制链接地址"}
_ZH_CONTEXTS = {"QPlatformTheme", "QDialogButtonBox", "QLineEdit", "QWidgetTextControl"}


class _Zh(QTranslator):
    def isEmpty(self) -> bool:
        return False

    def translate(self, context, text, disambiguation=None, n=-1):
        return _ZH.get(text) if context in _ZH_CONTEXTS else None


def apply(app: QApplication) -> None:
    """启动时调一次，在建任何窗口之前。"""
    # 海克斯暗金深色主题：固定深色配色方案，使系统标题栏与原生弹窗保持一致
    app.styleHints().setColorScheme(Qt.ColorScheme.Dark)
    app.setStyle(QStyleFactory.create("Fusion"))
    app.setPalette(palette())
    app.setStyleSheet(stylesheet())
    zh = _Zh(app)
    app.installTranslator(zh)
    app._zh = zh  # 保持引用


def mark(widget: QWidget, **props) -> QWidget:
    """设样式表用的属性（primary、muted、ghost、chip、field），返回控件本身。"""
    for name, value in props.items():
        widget.setProperty(name, value)
    return widget
