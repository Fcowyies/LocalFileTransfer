#!/usr/bin/env python3
"""安装/卸载资源管理器的右键菜单：「发送到手机（传文件）」。

用法：
    python menu_install.py install
    python menu_install.py uninstall

只写 HKEY_CURRENT_USER，不需要管理员权限。
"""

import os
import sys
import winreg

BASE = os.path.dirname(os.path.abspath(__file__))
KEY_ROOT = r"Software\Classes\*\shell\PhoneShare"
MENU_TEXT = "发送到手机（传文件）"
ICON = os.path.join(BASE, "fileshare.ico")
SEND_SCRIPT = os.path.join(BASE, "send_file.py")


def find_pythonw():
    """优先用和当前解释器同目录的 pythonw.exe。"""
    candidate = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if os.path.exists(candidate):
        return candidate
    return "pythonw.exe"


def install():
    pythonw = find_pythonw()
    command = f'"{pythonw}" "{SEND_SCRIPT}" "%1"'

    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER, KEY_ROOT, 0, winreg.KEY_WRITE
    ) as key:
        winreg.SetValueEx(key, "", 0, winreg.REG_SZ, MENU_TEXT)
        winreg.SetValueEx(key, "Icon", 0, winreg.REG_SZ, ICON)
        # 支持多选：Windows 会逐个文件调用一次
        winreg.SetValueEx(key, "MultiSelectModel", 0, winreg.REG_SZ, "Player")

    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER, KEY_ROOT + r"\command", 0, winreg.KEY_WRITE
    ) as key:
        winreg.SetValueEx(key, "", 0, winreg.REG_SZ, command)

    print("已安装右键菜单：", MENU_TEXT)
    print("  命令：", command)
    print("  提示：Windows 11 需在右键菜单里点「显示更多选项」才看得到。")


def uninstall():
    for path in (KEY_ROOT + r"\command", KEY_ROOT):
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, path)
            print("已删除：", path)
        except FileNotFoundError:
            print("不存在，跳过：", path)
        except OSError as exc:
            print("删除失败：", path, exc)
    print("已卸载右键菜单。")


if __name__ == "__main__":
    action = (sys.argv[1] if len(sys.argv) > 1 else "").lower()
    if action == "install":
        install()
    elif action == "uninstall":
        uninstall()
    else:
        print(__doc__)
        sys.exit(1)
