"""打包后的离线自检：在读配置、联网、启动工作线程之前，跑一遍 Qt 窗口、OpenCV、文字识别、IPC 与离线数据加载。

安装包精简时删掉了一些用不到的库文件；这里实际调用一遍识别与运行要用的功能，删多了就会失败，build.ps1 据此拒绝生成安装包。
"""
from __future__ import annotations

import json
import os
import ssl
import tempfile
import traceback
import uuid
from pathlib import Path


def _vision_check() -> dict:
    """OpenCV 的 PNG/JPG 编解码、缩图和 RapidOCR 的检测、识别：画一行字，再认出来。"""
    import cv2
    import numpy as np

    img = np.full((96, 480, 3), 255, np.uint8)
    cv2.putText(img, "AramHex 2026", (12, 64), cv2.FONT_HERSHEY_SIMPLEX, 1.6, (0, 0, 0), 3)
    ok_png, buf_png = cv2.imencode(".png", img)
    ok_jpg, buf_jpg = cv2.imencode(".jpg", img)
    jpg_img = cv2.imdecode(buf_jpg, cv2.IMREAD_COLOR) if ok_jpg else None
    jpg_ok = bool(ok_jpg) and jpg_img is not None and jpg_img.shape == img.shape
    img = cv2.imdecode(buf_png, cv2.IMREAD_COLOR)
    img = cv2.resize(img, None, fx=1.0, fy=1.0, interpolation=cv2.INTER_AREA)
    from .vision.ocr import OCR
    ocr = OCR.get()
    text, score = ocr.recognize(img)
    lines = ocr.detect(img)
    return {"ocr_text": text, "ocr_score": round(score, 3), "ocr_lines": [ln.text for ln in lines],
            "jpg_ok": jpg_ok,
            "ocr_ok": bool(ok_png) and jpg_ok and "2026" in text and any("2026" in ln.text for ln in lines)}


def _theme_check(app) -> bool:
    """界面样式能用上，小图标都打进包了。"""
    from PySide6.QtGui import QPixmap
    from .ui import theme
    theme.apply(app)
    return all(not QPixmap(theme.asset(f"{n}{x}.png")).isNull() for n in ("check", "chevron") for x in ("", "@2x", "@3x"))


def _ipc_check(app) -> bool:
    """验证单实例本地 IPC：QLocalSocket 连 QLocalServer 实发 "show" 并收到服务端回包。"""
    from PySide6.QtNetwork import QLocalServer, QLocalSocket

    srv_name = f"aramhex-selftest-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    QLocalServer.removeServer(srv_name)
    server = QLocalServer()
    client = QLocalSocket()
    conn = None
    try:
        if not server.listen(srv_name):
            return False
        client.connectToServer(srv_name)
        if client.state() != QLocalSocket.ConnectedState and not client.waitForConnected(2000):
            return False
        if not server.hasPendingConnections() and not server.waitForNewConnection(2000):
            return False
        conn = server.nextPendingConnection()
        if conn is None:
            return False
        client.write(b"show")
        client.flush()
        if client.bytesToWrite() > 0 and not client.waitForBytesWritten(2000):
            return False
        if conn.bytesAvailable() == 0 and not conn.waitForReadyRead(2000):
            return False
        if bytes(conn.readAll()) != b"show":
            return False
        conn.write(b"ok")
        conn.flush()
        if conn.bytesToWrite() > 0 and not conn.waitForBytesWritten(2000):
            return False
        if client.bytesAvailable() == 0 and not client.waitForReadyRead(2000):
            return False
        reply = bytes(client.readAll())
        app.processEvents()
        return reply == b"ok"
    finally:
        if conn is not None:
            conn.close()
        client.close()
        server.close()
        QLocalServer.removeServer(srv_name)


def _data_check() -> dict:
    """检查离线 PublicStore(managed_official=True)、i18n 与内置根证书 cacert.pem 加载正常。"""
    from . import i18n
    from .data.public import PublicStore

    with tempfile.TemporaryDirectory(prefix="aramhex-selftest-") as td:
        store = PublicStore(Path(td), check_updates=False, base_url=[], managed_official=True)
        store_ok = bool(
            store.official is not None
            and len(store.heroes) > 0
            and len(store.augments) > 0
            and store.dataset is not None
        )
    i18n_ok = bool(i18n.augment_names("en_US") and i18n.hero_names("en_US"))
    cacert = Path(__file__).with_name("data") / "cacert.pem"
    cacert_ok = False
    if cacert.is_file():
        text = cacert.read_text(encoding="utf-8", errors="ignore")
        if "-----BEGIN CERTIFICATE-----" in text:
            ctx = ssl.create_default_context(cafile=str(cacert))
            cacert_ok = bool(ctx.cert_store_stats().get("x509", 0) > 0)
    return {"data_ok": store_ok, "i18n_ok": i18n_ok, "cacert_ok": cacert_ok}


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
        from PySide6.QtNetwork import QNetworkAccessManager
        from PySide6.QtWidgets import QApplication, QWidget
        from . import __version__, official
        from .ui.mainwindow import app_icon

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

        ipc_ok = _ipc_check(app)

        network = QNetworkAccessManager()
        app.processEvents()
        report.update(
            version=__version__,
            official=official.available(),
            qt=qVersion(),
            platform=app.platformName(),
            network_class=network.metaObject().className(),
            gui_ok=not pixmap.isNull(),
            icon_ok=icon_ok,
            ipc_ok=ipc_ok,
        )
        widget.close()
        report.update(_deps_check())
        report.update(_data_check())
        report.update(_vision_check())
        report["theme_ok"] = _theme_check(app)
        report["success"] = bool(
            report["gui_ok"]
            and report["icon_ok"]
            and report["ipc_ok"]
            and report["theme_ok"]
            and report["deps_ok"]
            and report["data_ok"]
            and report["i18n_ok"]
            and report["cacert_ok"]
            and report["jpg_ok"]
            and report["ocr_ok"]
        )
        if existing_app is None:
            app.quit()
    except Exception:
        report["error"] = traceback.format_exc()
    out = Path(report_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if report["success"] else 1
