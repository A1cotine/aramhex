# PyInstaller 配置：海克斯大乱斗助手（onedir，无控制台窗口）。
# 用法：pyinstaller packaging/lolhex.spec --noconfirm --distpath build/dist --workpath build/work
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, copy_metadata
from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo,
    StringFileInfo,
    StringStruct,
    StringTable,
    VarFileInfo,
    VarStruct,
    VSVersionInfo,
)
import os
import re
import sys
from pathlib import Path

_SPEC_DIR = Path(SPEC).parent
_ROOT_DIR = _SPEC_DIR.parent
sys.path.insert(0, str(_SPEC_DIR))
if str(_ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(_ROOT_DIR))
from binary_provenance import check_binary_sources
from lolhex import __version__ as APP_VERSION


def _version_tuple(version_str: str) -> tuple[int, int, int, int]:
    m = re.match(r"^(\d+)\.(\d+)\.(\d+)(?:-test\.(\d+))?", version_str)
    if not m:
        return (0, 0, 0, 0)
    return tuple(int(g or 0) for g in m.groups())


_VER_TUPLE = _version_tuple(APP_VERSION)
version_info = VSVersionInfo(
    ffi=FixedFileInfo(
        filevers=_VER_TUPLE,
        prodvers=_VER_TUPLE,
        mask=0x3F,
        flags=0x0,
        OS=0x40004,
        fileType=0x1,
        subtype=0x0,
        date=(0, 0),
    ),
    kids=[
        StringFileInfo([
            StringTable(
                "080404B0",
                [
                    StringStruct("CompanyName", "czgreat"),
                    StringStruct("FileDescription", "AramHex 海克斯大乱斗助手"),
                    StringStruct("FileVersion", APP_VERSION),
                    StringStruct("InternalName", "AramHex"),
                    StringStruct("OriginalFilename", "AramHex.exe"),
                    StringStruct("ProductName", "AramHex 海克斯大乱斗助手"),
                    StringStruct("ProductVersion", APP_VERSION),
                ],
            )
        ]),
        VarFileInfo([VarStruct("Translation", [2052, 1200])]),
    ],
)

datas = collect_data_files("rapidocr")  # OCR 模型（.onnx）与配置（.yaml）
datas += copy_metadata("rapidocr") + copy_metadata("onnxruntime")  # 运行诊断日志打印实际版本号
datas += [("../lolhex/ui/icon.png", "lolhex/ui")]
datas += [("../lolhex/data/hero_aliases.json", "lolhex/data")]  # 英雄别名（来源 Hexdata）
datas += [("../lolhex/data/bundled", "lolhex/data/bundled")]  # 内置统计数据（scripts/update_data.py）
datas += [("../lolhex/data/hero_nicknames.json", "lolhex/data")]  # 英雄外号（网上常见叫法）
datas += [("../lolhex/data/augment_aliases.json", "lolhex/data")]  # 三选一 OCR 常读错的海克斯名
datas += [("../lolhex/data/i18n.json", "lolhex/data")]  # 外服名字表（scripts/update_i18n.py）
datas += [("../lolhex/data/client_icons.json", "lolhex/data")]  # 拳头客户端英雄头像（scripts/update_client_icons.py）
datas += [("../lolhex/data/hero_icons.json", "lolhex/data")]  # 腾讯英雄头像（scripts/update_hero_icons.py）
datas += [("../lolhex/data/static_bundled.json", "lolhex/data")]  # 腾讯官方资料兜底（scripts/update_static.py）
datas += [("../lolhex/data/hero_bundled.json", "lolhex/data")]  # 单英雄官方出装、加点兜底（同上）
datas += [("../lolhex/data/item_icons.json", "lolhex/data")]  # 装备、召唤师技能图标兜底（同上）
datas += [("../lolhex/data/cacert.pem", "lolhex/data")]  # 根证书（去掉 eMudhra，scripts/make_cacert.py）
binaries = collect_dynamic_libs("onnxruntime")

a = Analysis(
    ["launcher.py"],
    pathex=[".."],
    binaries=binaries,
    datas=datas,
    hiddenimports=["lolhex.ui.overlay", "lolhex.vision.detector", "lolhex.vision.capture", "lolhex.vision.ocr",
                   "lolhex.ui.mainwindow", "lolhex.ui.autostart",
                   "PySide6.QtNetwork"],
    excludes=["tkinter", "matplotlib", "IPython", "pytest"],
    noarchive=False,
)
check_binary_sources(a.binaries, [sys.prefix, sys.base_prefix, os.environ["SystemRoot"], Path(SPEC).parent.parent])

# 精简：去掉用不到的大文件和零引用插件（保留 qico.dll、QtNetwork、PIL/_imagingft 与 OCR 模型）。
# 打包后的自检会跑一遍 Qt、图标解码、本地 IPC、OpenCV 和文字识别，确认没删到要用的。
DROP_BINARIES = (
    "opencv_videoio_ffmpeg",
    "opengl32sw.dll",
    "PIL/_avif.",
    "platforms/qdirect2d.dll",
    "Qt6Svg.dll",
    "iconengines/qsvgicon.dll",
    "imageformats/qsvg.dll",
    "imageformats/qjpeg.dll",
    "imageformats/qwebp.dll",
    "imageformats/qtiff.dll",
    "imageformats/qicns.dll",
    "imageformats/qgif.dll",
    "imageformats/qtga.dll",
    "imageformats/qwbmp.dll",
    "plugins/tls/",
    "plugins/networkinformation/",
    "platforms/qoffscreen.dll",
    "platforms/qminimal.dll",
    "generic/qtuiotouchplugin.dll",
    "PIL/_webp.",
    "PIL/_imagingcms.",
    "PIL/_imagingtk.",
)
_DROP_LOWER = tuple(k.lower() for k in DROP_BINARIES)


def _keep(entry):
    name = entry[0].replace("\\", "/")
    name_low = name.lower()
    return not any(k in name_low for k in _DROP_LOWER) and not name.startswith("PySide6/translations/")


a.binaries = [b for b in a.binaries if _keep(b)]
a.datas = [d for d in a.datas if _keep(d)]
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="AramHex",
    console=False,
    icon="lolhex.ico",
    version=version_info,
)
coll = COLLECT(exe, a.binaries, a.datas, name="AramHex")
