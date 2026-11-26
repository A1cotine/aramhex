"""设置里「三选一标签位置」旁边的示意图：一张海克斯卡，标签画在选中的位置。"""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPen, QRadialGradient
from PySide6.QtWidgets import QWidget

POSITIONS = [("top", "卡片上方（默认，压在图标下半）"), ("bottom", "卡片下方（描述下面的空白处）")]


class BadgePosPreview(QWidget):
    def __init__(self, position: str = "top", parent=None):
        super().__init__(parent)
        self.position = position
        self.setFixedSize(112, 150)

    def set_position(self, position: str) -> None:
        self.position = position
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        card = QRectF(6, 4, 100, 142)

        # 海克斯暗青深底渐变卡片
        card_grad = QLinearGradient(card.topLeft(), card.bottomLeft())
        card_grad.setColorAt(0.0, QColor("#182735"))
        card_grad.setColorAt(0.45, QColor("#101b27"))
        card_grad.setColorAt(1.0, QColor("#0b121c"))
        p.setPen(Qt.NoPen)
        p.setBrush(card_grad)
        p.drawRoundedRect(card, 9, 9)

        # 海克斯金属鎏金外描边 + 极细内框
        border_grad = QLinearGradient(card.topLeft(), card.bottomRight())
        border_grad.setColorAt(0.0, QColor("#f0d68a"))
        border_grad.setColorAt(0.5, QColor("#b3914f"))
        border_grad.setColorAt(1.0, QColor("#735b30"))
        p.setPen(QPen(border_grad, 2.2))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(card.adjusted(0.5, 0.5, -0.5, -0.5), 9, 9)
        p.setPen(QPen(QColor(240, 214, 138, 45), 1.0))
        p.drawRoundedRect(card.adjusted(4, 4, -4, -4), 6, 6)

        # 顶部海克斯符文图标（带径向青金微光）
        cx, cy = 56.0, 37.0
        glow = QRadialGradient(QPointF(cx, cy), 26.0)
        glow.setColorAt(0.0, QColor(10, 200, 185, 72))
        glow.setColorAt(0.65, QColor(200, 170, 110, 28))
        glow.setColorAt(1.0, QColor(10, 200, 185, 0))
        p.setPen(Qt.NoPen)
        p.setBrush(glow)
        p.drawEllipse(QPointF(cx, cy), 26.0, 26.0)
        p.setPen(QPen(QColor("#c8aa6e"), 1.6))
        p.setBrush(QColor(16, 28, 40, 210))
        p.drawEllipse(QRectF(37, 18, 38, 38))
        p.setPen(QPen(QColor(10, 200, 185, 190), 1.2))
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(QRectF(42, 23, 28, 28))

        # 模拟卡片标题与描述行
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#f3ebd8"))
        p.drawRoundedRect(QRectF(29, 65, 54, 6), 3, 3)
        p.setBrush(QColor(120, 138, 162, 175))
        for i, w in enumerate((74, 68, 52)):
            p.drawRoundedRect(QRectF(56 - w / 2, 79 + 8 * i, w, 3.2), 1.6, 1.6)

        # 同款游戏内海克斯悬浮标签胶囊
        box = QRectF(10, 39, 92, 23) if self.position != "bottom" else QRectF(10, 110, 92, 23)
        badge_grad = QLinearGradient(box.topLeft(), box.bottomLeft())
        badge_grad.setColorAt(0.0, QColor(18, 36, 34, 240))
        badge_grad.setColorAt(1.0, QColor(10, 14, 22, 240))
        p.setBrush(badge_grad)
        p.setPen(QPen(QColor(95, 211, 141), 1.4))
        p.drawRoundedRect(box, 5, 5)
        # 顶部翡翠光带
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(95, 211, 141))
        p.drawRoundedRect(QRectF(box.left() + 8, box.top() + 0.8, box.width() - 16, 2.0), 1, 1)

        f = QFont("Microsoft YaHei UI")
        f.setPixelSize(11)
        f.setBold(True)
        p.setFont(f)
        p.setPen(QColor(95, 211, 141))
        p.drawText(box.adjusted(0, 1, 0, 0), Qt.AlignCenter, "首选 +2.0")
        p.end()
