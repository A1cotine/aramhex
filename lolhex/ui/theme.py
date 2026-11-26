"""海克斯暗金（Hextech Obsidian & Gold）界面视觉体系。

统一管理主窗口、托盘菜单与富文本的色彩 Token、Qt 样式表与高清矢量控件绘制。
所有样式限定在各自窗口/菜单作用域内，避免污染独立的浮层透明窗口。
"""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QApplication, QComboBox, QProxyStyle, QStyle, QStyleFactory

# ---------- 海克斯暗金色板 Token ----------
BG_CANVAS = "#090d14"
BG_CARD = "#111824"
BG_ELEVATED = "#172132"
BG_INPUT = "#0b1019"

BORDER_SUBTLE = "#1e2b3e"
BORDER_HOVER = "#354965"
BORDER_GOLD_DIM = "#5e4c2e"
BORDER_GOLD = "#c8aa6e"

GOLD = "#c8aa6e"
GOLD_BRIGHT = "#f0d68a"
GOLD_SOFT = "#252015"
CYAN = "#0ac8b9"
LINK_BLUE = "#72b8ff"

TEXT_PRIMARY = "#eef2f8"
TEXT_IVORY = "#f3ebd8"
TEXT_SECONDARY = "#a7b5ca"
TEXT_MUTED = "#78879e"

BEST_GREEN = "#5fd38d"
OK_BLUE = "#62a8ff"
REROLL_RED = "#ff7a6b"
PRISMATIC_PURPLE = "#c89bff"


class HextechStyle(QProxyStyle):
    """基于 Fusion 的轻量矢量代理样式：高 DPI 下锐利绘制海克斯勾选框。"""

    def __init__(self, parent=None):
        base = QStyleFactory.create("Fusion")
        super().__init__(base)
        if parent is not None:
            self.setParent(parent)

    def drawPrimitive(self, element, option, painter, widget=None):
        if element == QStyle.PE_IndicatorCheckBox:
            self._draw_checkbox(option, painter)
            return
        super().drawPrimitive(element, option, painter, widget)

    @staticmethod
    def _draw_checkbox(option, painter: QPainter) -> None:
        r = QRectF(option.rect).adjusted(1.5, 1.5, -1.5, -1.5)
        checked = bool(option.state & QStyle.State_On)
        hovered = bool(option.state & QStyle.State_MouseOver)
        enabled = bool(option.state & QStyle.State_Enabled)
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        if checked:
            grad = QLinearGradient(r.topLeft(), r.bottomRight())
            grad.setColorAt(0.0, QColor("#dfc07c" if enabled else "#6d6044"))
            grad.setColorAt(1.0, QColor("#b3914f" if enabled else "#564c36"))
            painter.setBrush(grad)
            painter.setPen(QPen(QColor("#f0d68a" if hovered else "#c8aa6e"), 1.2))
            painter.drawRoundedRect(r, 4, 4)
            path = QPainterPath()
            path.moveTo(r.left() + r.width() * 0.24, r.top() + r.height() * 0.52)
            path.lineTo(r.left() + r.width() * 0.44, r.top() + r.height() * 0.72)
            path.lineTo(r.left() + r.width() * 0.78, r.top() + r.height() * 0.30)
            pen = QPen(QColor("#0a0f18"), 2.0, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawPath(path)
        else:
            painter.setBrush(QColor("#111926" if hovered else "#0b1019"))
            painter.setPen(QPen(QColor("#c8aa6e" if hovered else "#364863"), 1.2))
            painter.drawRoundedRect(r, 4, 4)
        painter.restore()


_STYLE_INSTANCE: HextechStyle | None = None
_STYLE_APP = None


def _reset_style(*_) -> None:
    global _STYLE_INSTANCE, _STYLE_APP
    _STYLE_INSTANCE = None
    _STYLE_APP = None


def hextech_style() -> HextechStyle:
    global _STYLE_INSTANCE, _STYLE_APP
    app = QApplication.instance()
    if _STYLE_INSTANCE is not None and _STYLE_APP is app:
        try:
            _STYLE_INSTANCE.objectName()
            return _STYLE_INSTANCE
        except RuntimeError:
            _reset_style()
    style = HextechStyle(parent=app)
    style.destroyed.connect(_reset_style)
    if app is not None:
        app.destroyed.connect(_reset_style)
    _STYLE_INSTANCE = style
    _STYLE_APP = app
    return style


class HextechComboBox(QComboBox):
    """带高清矢量海克斯鎏金下拉箭头的 QComboBox（避免被 QSS 样式表吞掉原生箭头）。"""

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        cx = self.width() - 14.0
        cy = self.height() / 2.0
        size = 4.2
        if not self.isEnabled():
            color = QColor("#556173")
        elif self.underMouse() or self.view().isVisible() or self.hasFocus():
            color = QColor(GOLD_BRIGHT)
        else:
            color = QColor(GOLD)
        path = QPainterPath()
        path.moveTo(QPointF(cx - size, cy - size * 0.42))
        path.lineTo(QPointF(cx, cy + size * 0.52))
        path.lineTo(QPointF(cx + size, cy - size * 0.42))
        painter.setPen(QPen(color, 1.7, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        painter.setBrush(Qt.NoBrush)
        painter.drawPath(path)
        painter.end()


TOOLTIP_QSS = f"""
QToolTip {{
    background: #121a28;
    color: {TEXT_IVORY};
    border: 1px solid {BORDER_GOLD_DIM};
    border-radius: 6px;
    padding: 5px 8px;
    font-size: 12px;
}}
"""


SCROLLBAR_QSS = f"""
/* 极简现代滚动条 */
QScrollBar:vertical {{
    background: transparent;
    width: 8px;
    margin: 2px 1px 2px 1px;
}}
QScrollBar::handle:vertical {{
    background: #27364d;
    min-height: 28px;
    border-radius: 4px;
}}
QScrollBar::handle:vertical:hover {{
    background: {GOLD};
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
    background: transparent;
    height: 0px;
}}
QScrollBar:horizontal {{
    background: transparent;
    height: 8px;
    margin: 1px 2px 1px 2px;
}}
QScrollBar::handle:horizontal {{
    background: #27364d;
    min-width: 28px;
    border-radius: 4px;
}}
QScrollBar::handle:horizontal:hover {{
    background: {GOLD};
}}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal,
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{
    background: transparent;
    width: 0px;
}}
"""


MESSAGE_BOX_QSS = f"""
QMessageBox {{
    background: #0e1522;
    color: {TEXT_PRIMARY};
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 13px;
}}
QMessageBox QLabel {{
    color: {TEXT_PRIMARY};
    background: transparent;
}}
QMessageBox QPushButton {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #1b273b, stop:1 #141e2e);
    color: {TEXT_PRIMARY};
    border: 1px solid #2c3d57;
    border-radius: 7px;
    padding: 5px 14px;
    min-width: 68px;
    font-size: 12px;
    font-weight: 500;
}}
QMessageBox QPushButton:hover {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #23334c, stop:1 #1a263b);
    border-color: {GOLD};
    color: {GOLD_BRIGHT};
}}
QMessageBox QPushButton:pressed {{
    background: #101724;
    border-color: {GOLD_BRIGHT};
}}
{TOOLTIP_QSS}
"""


MAIN_WINDOW_QSS = f"""
QMainWindow#AramHexMain, QWidget#mainRoot {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #0d1522, stop:0.25 #090d14, stop:1 #080b11);
    color: {TEXT_PRIMARY};
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 13px;
}}

QScrollArea {{
    background: transparent;
    border: none;
}}
QScrollArea > QWidget > QWidget {{
    background: transparent;
}}

QLabel {{
    color: {TEXT_PRIMARY};
    background: transparent;
}}
QLabel#mutedLabel {{
    color: {TEXT_MUTED};
    font-size: 12px;
}}
QLabel#rankTag {{
    color: {GOLD_BRIGHT};
    background: rgba(200, 170, 110, 0.12);
    border: 1px solid rgba(200, 170, 110, 0.32);
    border-radius: 10px;
    padding: 2px 10px;
    font-size: 12px;
}}
QLabel#fieldLabel {{
    color: {TEXT_SECONDARY};
    font-weight: 600;
    font-size: 12px;
}}
QLabel#versionPill {{
    color: {GOLD_BRIGHT};
    background: rgba(200, 170, 110, 0.14);
    border: 1px solid rgba(200, 170, 110, 0.42);
    border-radius: 9px;
    padding: 2px 9px;
    font-size: 11px;
    font-weight: 600;
}}
QLabel#offerAdvice {{
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #1d1a14, stop:0.45 #151d2b, stop:1 #101723);
    border: 1px solid {BORDER_GOLD_DIM};
    border-radius: 9px;
    padding: 9px 12px;
    color: {TEXT_IVORY};
}}

/* 通用卡片与强调卡片 */
QFrame#card {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #141c2b, stop:1 #101723);
    border: 1px solid {BORDER_SUBTLE};
    border-radius: 10px;
}}
QFrame#statusCard {{
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #10202e, stop:0.35 #101825, stop:1 #0e1522);
    border: 1px solid #22354d;
    border-radius: 10px;
}}
QFrame#heroCard {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #162032, stop:1 #101724);
    border: 1px solid #3c3425;
    border-radius: 10px;
}}
QFrame#updateCard {{
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #231c10, stop:1 #191510);
    border: 1px solid {GOLD};
    border-radius: 10px;
}}
QFrame#footerCard {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #121a28, stop:1 #0e141f);
    border: 1px solid #243248;
    border-radius: 10px;
}}

/* 海克斯选择卡片按推荐语义动态着色 */
QFrame#offerCard {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #141d2d, stop:1 #0f1622);
    border: 1px solid #223047;
    border-radius: 10px;
}}
QFrame#offerCard[verdict="best"] {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #122823, stop:1 #0e191b);
    border: 1.5px solid {BEST_GREEN};
}}
QFrame#offerCard[verdict="ok"] {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #122036, stop:1 #0f1726);
    border: 1px solid #457cc7;
}}
QFrame#offerCard[verdict="reroll"] {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #26161b, stop:1 #15131c);
    border: 1px solid #8a4242;
}}

/* 按钮体系 */
QPushButton {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #1b273b, stop:1 #141e2e);
    color: {TEXT_PRIMARY};
    border: 1px solid #2c3d57;
    border-radius: 7px;
    padding: 5px 12px;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton:hover {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #23334c, stop:1 #1a263b);
    border-color: {GOLD};
    color: {GOLD_BRIGHT};
}}
QPushButton:pressed {{
    background: #101724;
    border-color: {GOLD_BRIGHT};
}}
QPushButton:disabled {{
    background: #111620;
    color: #556173;
    border-color: #1c2433;
}}

QPushButton#primaryBtn {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #352b17, stop:1 #221c10);
    color: {GOLD_BRIGHT};
    border: 1px solid {GOLD};
    font-weight: 600;
}}
QPushButton#primaryBtn:hover {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #493a1e, stop:1 #2e2514);
    border-color: {GOLD_BRIGHT};
    color: #fff3c7;
}}
QPushButton#primaryBtn:pressed {{
    background: #1e180d;
}}

QPushButton#ghostBtn {{
    background: rgba(20, 29, 44, 0.72);
    color: {TEXT_SECONDARY};
    border: 1px solid #26344a;
    border-radius: 7px;
    padding: 5px 12px;
}}
QPushButton#ghostBtn:hover {{
    color: {GOLD_BRIGHT};
    border-color: {GOLD};
    background: rgba(200, 170, 110, 0.10);
}}

QPushButton#chipBtn {{
    background: rgba(200, 170, 110, 0.09);
    color: {GOLD_BRIGHT};
    border: 1px solid rgba(200, 170, 110, 0.34);
    border-radius: 11px;
    padding: 2px 10px;
    font-size: 12px;
}}
QPushButton#chipBtn:hover {{
    background: rgba(200, 170, 110, 0.20);
    border-color: {GOLD_BRIGHT};
}}

/* 输入框、快捷键框与下拉框 */
QLineEdit, QKeySequenceEdit {{
    background: {BG_INPUT};
    color: {TEXT_PRIMARY};
    border: 1px solid #26354d;
    border-radius: 7px;
    padding: 5px 10px;
    selection-background-color: #36507a;
    selection-color: #ffffff;
}}
QLineEdit:hover, QKeySequenceEdit:hover {{
    border-color: #3b5070;
}}
QLineEdit:focus, QKeySequenceEdit:focus {{
    border-color: {GOLD};
    background: #0d131e;
}}

QComboBox {{
    background: {BG_INPUT};
    color: {TEXT_PRIMARY};
    border: 1px solid #26354d;
    border-radius: 7px;
    padding: 4px 28px 4px 10px;
    min-height: 20px;
}}
QComboBox:hover {{
    border-color: #465d80;
    background: #0f1623;
}}
QComboBox:on, QComboBox:focus {{
    border-color: {GOLD};
}}
QComboBox::drop-down {{
    subcontrol-origin: padding;
    subcontrol-position: top right;
    width: 24px;
    border: none;
    background: transparent;
}}
QComboBox::down-arrow {{
    image: none;
    width: 0px;
    height: 0px;
}}
QComboBox QAbstractItemView {{
    background: #101724;
    color: {TEXT_PRIMARY};
    border: 1px solid {BORDER_GOLD_DIM};
    border-radius: 7px;
    padding: 4px;
    outline: none;
    selection-background-color: rgba(200, 170, 110, 0.22);
    selection-color: {GOLD_BRIGHT};
}}
QComboBox QAbstractItemView::item {{
    min-height: 26px;
    padding: 2px 8px;
    border-radius: 4px;
}}

/* 复选框 */
QCheckBox {{
    color: {TEXT_PRIMARY};
    spacing: 8px;
    padding: 1px 0;
}}
QCheckBox:hover {{
    color: {TEXT_IVORY};
}}
QCheckBox::indicator {{
    width: 16px;
    height: 16px;
}}

/* 选项卡 */
QTabWidget::pane {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #111825, stop:1 #0d131d);
    border: 1px solid {BORDER_SUBTLE};
    border-radius: 10px;
    top: -1px;
}}
QTabWidget QStackedWidget, QWidget#tabPage {{
    background: transparent;
}}
QTabBar {{
    background: transparent;
}}
QTabBar::tab {{
    background: transparent;
    color: {TEXT_MUTED};
    border: none;
    border-bottom: 2px solid transparent;
    padding: 7px 18px 8px 18px;
    margin-right: 4px;
    font-size: 13px;
    font-weight: 600;
}}
QTabBar::tab:hover {{
    color: {TEXT_PRIMARY};
    background: rgba(255, 255, 255, 0.03);
    border-top-left-radius: 6px;
    border-top-right-radius: 6px;
}}
QTabBar::tab:selected {{
    color: {GOLD_BRIGHT};
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 rgba(200, 170, 110, 0.14), stop:1 rgba(200, 170, 110, 0.03));
    border-bottom: 2px solid {GOLD};
    border-top-left-radius: 6px;
    border-top-right-radius: 6px;
}}

/* 进度条 */
QProgressBar {{
    background: #0a0f18;
    color: {TEXT_IVORY};
    border: 1px solid #24334a;
    border-radius: 7px;
    text-align: center;
    font-size: 11px;
}}
QProgressBar::chunk {{
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #0ac8b9, stop:0.6 #5fd38d, stop:1 #e7c35a);
    border-radius: 6px;
}}

{SCROLLBAR_QSS}

/* 补全弹出列表与提示框 */
QListView {{
    background: #101826;
    color: {TEXT_PRIMARY};
    border: 1px solid {BORDER_GOLD_DIM};
    border-radius: 7px;
    padding: 4px;
    outline: none;
}}
QListView::item {{
    padding: 4px 8px;
    border-radius: 4px;
}}
QListView::item:selected, QListView::item:hover {{
    background: rgba(200, 170, 110, 0.22);
    color: {GOLD_BRIGHT};
}}
{TOOLTIP_QSS}
QMessageBox {{
    background: #0e1522;
    color: {TEXT_PRIMARY};
}}
QMessageBox QLabel {{
    color: {TEXT_PRIMARY};
}}
"""


MENU_QSS = f"""
QMenu {{
    background: #0f1623;
    color: {TEXT_PRIMARY};
    border: 1px solid {BORDER_GOLD_DIM};
    border-radius: 8px;
    padding: 5px;
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 12px;
}}
QMenu::item {{
    padding: 6px 22px 6px 26px;
    border-radius: 5px;
}}
QMenu::item:selected {{
    background: rgba(200, 170, 110, 0.20);
    color: {GOLD_BRIGHT};
}}
QMenu::indicator {{
    width: 14px;
    height: 14px;
    margin-left: 6px;
    border: 1px solid #364863;
    border-radius: 3px;
    background: #0b1019;
}}
QMenu::indicator:selected {{
    border-color: {GOLD};
}}
QMenu::indicator:checked {{
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 #dfc07c, stop:1 #b3914f);
    border: 1px solid {GOLD_BRIGHT};
}}
QMenu::separator {{
    height: 1px;
    background: #1e2c40;
    margin: 4px 8px;
}}
"""


COMPLETER_QSS = f"""
QAbstractItemView {{
    background: #101826;
    color: {TEXT_PRIMARY};
    border: 1px solid {BORDER_GOLD_DIM};
    border-radius: 7px;
    padding: 4px;
    outline: none;
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 12px;
}}
QAbstractItemView::item {{
    padding: 4px 8px;
    border-radius: 4px;
}}
QAbstractItemView::item:selected, QAbstractItemView::item:hover {{
    background: rgba(200, 170, 110, 0.22);
    color: {GOLD_BRIGHT};
}}
{SCROLLBAR_QSS}
{TOOLTIP_QSS}
"""
