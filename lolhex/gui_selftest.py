"""打包后的离线自检：在读配置、联网、启动工作线程之前，跑一遍 Qt 窗口、OpenCV 和文字识别。

安装包精简时删掉了一些用不到的库文件；这里实际调用一遍识别要用的功能，删多了就会失败，build.ps1 据此拒绝生成安装包。
"""
from __future__ import annotations

import json
import os
import traceback
import uuid
from pathlib import Path


def _vision_check() -> dict:
    """OpenCV 的图片处理和 RapidOCR 的检测、识别：画一行字，再认出来。"""
    import cv2
    import numpy as np

    img = np.full((96, 480, 3), 255, np.uint8)
    cv2.putText(img, "AramHex 2026", (12, 64), cv2.FONT_HERSHEY_SIMPLEX, 1.6, (0, 0, 0), 3)
    ok, buf = cv2.imencode(".png", img)
    img = cv2.imdecode(buf, cv2.IMREAD_COLOR)
    img = cv2.resize(img, None, fx=1.0, fy=1.0, interpolation=cv2.INTER_AREA)
    from .vision.ocr import OCR
    ocr = OCR.get()
    text, score = ocr.recognize(img)
    lines = ocr.detect(img)
    return {"ocr_text": text, "ocr_score": round(score, 3), "ocr_lines": [ln.text for ln in lines],
            "ocr_ok": bool(ok) and "2026" in text and any("2026" in ln.text for ln in lines)}


def _deps_check() -> dict:
    """检查核心离线依赖（rapidfuzz、mss）可正常导入并调用。"""
    import mss
    from rapidfuzz import fuzz

    ratio = float(fuzz.ratio("虚幻武器", "虚幻武器"))
    return {"rapidfuzz_ratio": ratio, "mss_ok": hasattr(mss, "mss"),
            "deps_ok": ratio == 100.0 and hasattr(mss, "mss")}


def run(report_path: str) -> int:
    report = {"success": False}
    try:
        from PySide6.QtCore import qVersion
        from PySide6.QtGui import QPixmap
        from PySide6.QtNetwork import QLocalServer, QNetworkAccessManager
        from PySide6.QtWidgets import QApplication, QWidget
        from . import __version__
        from .ui.badgepos import BadgePosPreview
        from .ui.mainwindow import app_icon
        from .ui.theme import HextechComboBox, hextech_style

        existing_app = QApplication.instance()
        app = existing_app or QApplication([])

        widget = QWidget()
        widget.resize(32, 32)
        widget.ensurePolished()
        pixmap = QPixmap(widget.size())
        widget.render(pixmap)

        icon = app_icon()
        icon_pm = icon.pixmap(32, 32)
        icon_ok = not icon.isNull() and not icon_pm.isNull()

        style = hextech_style()
        preview = BadgePosPreview("bottom")
        preview.ensurePolished()
        preview_pm = QPixmap(preview.size())
        preview.render(preview_pm)

        combo = HextechComboBox()
        combo.setStyle(style)
        combo.addItem("测试项", "test")
        combo.resize(120, 28)
        combo.ensurePolished()
        combo_pm = QPixmap(combo.size())
        combo.render(combo_pm)
        theme_ok = (not preview_pm.isNull()) and (not combo_pm.isNull())

        srv_name = f"aramhex-selftest-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        QLocalServer.removeServer(srv_name)
        server = QLocalServer()
        ipc_ok = bool(server.listen(srv_name))
        server.close()
        QLocalServer.removeServer(srv_name)

        network = QNetworkAccessManager()
        app.processEvents()
        gui_ok = (not pixmap.isNull()) and icon_ok and theme_ok and ipc_ok
        report.update(
            version=__version__,
            qt=qVersion(),
            platform=app.platformName(),
            network_class=network.metaObject().className(),
            gui_ok=gui_ok,
            icon_ok=icon_ok,
            theme_ok=theme_ok,
            ipc_ok=ipc_ok,
        )
        widget.close()
        preview.close()
        combo.close()
        report.update(_deps_check())
        report.update(_vision_check())
        report["success"] = bool(report["gui_ok"] and report["deps_ok"] and report["ocr_ok"])
        if existing_app is None:
            app.quit()
    except Exception:
        report["error"] = traceback.format_exc()
    Path(report_path).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if report["success"] else 1
