"""开机自启：写入 HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run（当前用户，不需要管理员）。"""

from __future__ import annotations

import os
from pathlib import Path
import sys

KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
NAME = "AramHex"


def _target_exe() -> Path:
    exe = Path(sys.executable)
    if getattr(sys, "frozen", False):
        return exe
    if exe.name.lower() == "python.exe":
        return exe.with_name("pythonw.exe")
    return exe


def _command() -> str:
    exe = _target_exe()
    if getattr(sys, "frozen", False):
        return f'"{exe}" --minimized'
    return f'"{exe}" -m lolhex --minimized'


def _extract_exe(command: str) -> str:
    text = command.strip()
    if not text:
        return ""
    if text.startswith('"'):
        end = text.find('"', 1)
        return text[1:end] if end > 1 else text[1:]
    return text.split(None, 1)[0]


def _same_path(left: str, right: str) -> bool:
    if not left or not right:
        return False
    return os.path.normcase(os.path.normpath(left)) == os.path.normcase(os.path.normpath(right))


def is_enabled() -> bool:
    if sys.platform != "win32":
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY) as k:
            val, _ = winreg.QueryValueEx(k, NAME)
    except OSError:
        return False
    if not isinstance(val, str):
        return False
    reg_exe = _extract_exe(val)
    if _same_path(reg_exe, str(_target_exe())):
        return True
    if not getattr(sys, "frozen", False) and _same_path(reg_exe, sys.executable):
        return True
    return False


def set_enabled(on: bool) -> None:
    if sys.platform != "win32":
        return
    import winreg
    if on:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, KEY, 0, winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, NAME, 0, winreg.REG_SZ, _command())
    else:
        try:
            k = winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY, 0, winreg.KEY_SET_VALUE)
        except FileNotFoundError:
            return  # 全新账号连 Run 键都没有：本来就没开自启，无需创建或报错
        with k:
            try:
                winreg.DeleteValue(k, NAME)
            except FileNotFoundError:
                pass
