# PyInstaller 配置：海克斯大乱斗助手（onedir，无控制台窗口）。
# 用法：pyinstaller packaging/lolhex.spec --noconfirm --distpath build/dist --workpath build/work
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(SPEC).parent))
from binary_provenance import check_binary_sources
from version_resource import version_resource

datas = collect_data_files("rapidocr")  # OCR 模型（.onnx）与配置（.yaml）
datas += [("../lolhex/ui/*.png", "lolhex/ui")]  # 程序图标、界面样式用的小图标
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

# 官方模块（不公开）：有就收进 _internal/lolhex/，没有就打普通包
official = ["lolhex._official"] if list(Path(SPEC).parent.parent.glob("lolhex/_official*.pyd")) else []

a = Analysis(
    ["launcher.py"],
    pathex=[".."],
    binaries=binaries,
    datas=datas,
    hiddenimports=["lolhex.ui.overlay", "lolhex.vision.detector", "lolhex.vision.capture", "lolhex.vision.ocr",
                   "lolhex.ui.mainwindow", "lolhex.ui.autostart",
                   "PySide6.QtNetwork"] + official,
    excludes=["tkinter", "matplotlib", "IPython", "pytest"],
    noarchive=False,
)
check_binary_sources(a.binaries, [sys.prefix, sys.base_prefix, os.environ["SystemRoot"], Path(SPEC).parent.parent])

# 精简：去掉用不到的大文件和零引用插件（保留 NOTICE.md、Qt6Network、platforms/qwindows.dll、.onnx 与全部 UI PNG）。
# 打包后的自检会跑一遍 Qt、主题、图标解码、本地 IPC、OpenCV、文字识别与离线数据加载，确认没删到要用的。
DROP_BINARIES = (
    "opencv_videoio_ffmpeg",
    "opengl32sw.dll",
    "PIL/_avif.",
    "platforms/qdirect2d.dll",
    "Qt6Svg.dll",
    "iconengines/qsvgicon.dll",
    "imageformats/qsvg.dll",
    "imageformats/qico.dll",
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
    "PIL/_imagingft.",
    "_multiarray_tests",
    "rapidocr/inference_engine/pytorch/",
    ".dist-info/licenses/",
)
_DROP_LOWER = tuple(k.lower() for k in DROP_BINARIES)


def _keep(entry):
    name = entry[0].replace("\\", "/")
    name_low = name.lower()
    if name_low.endswith("/qico.dll") or name_low == "qico.dll":
        return False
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
    version=version_resource(Path(SPEC).parent.parent),  # 右键属性里的版本；官方包的构建也会检查有没有
)
coll = COLLECT(exe, a.binaries, a.datas, name="AramHex")
