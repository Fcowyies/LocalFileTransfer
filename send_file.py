#!/usr/bin/env python3
"""资源管理器右键「发送到手机（传文件）」的入口脚本。

由注册表命令调用：pythonw.exe send_file.py "%1"
行为：
  1. 服务没在跑就顺带把它拉起来；
  2. 把选中的文件挂进共享目录（同盘走硬链接，秒完成、不占空间）；
  3. 打开电脑端页面 —— 手机上刷新或扫码即可下载。

pythonw 下没有控制台，所以出错时用系统弹窗提示。
"""

import ctypes
import json
import os
import subprocess
import sys
import time
import urllib.request
import webbrowser

BASE = os.path.dirname(os.path.abspath(__file__))
PORT_FILE = os.path.join(BASE, ".port")
MARKER = os.path.join(BASE, ".last_send")
LAUNCHER = os.path.join(BASE, "启动托盘.vbs")
PORTS = range(8000, 8020)
OPEN_DEDUP_SECONDS = 4  # 多选时只在第一个文件上打开页面


def alert(text, title="传文件"):
    try:
        ctypes.windll.user32.MessageBoxW(0, text, title, 0x30)
    except Exception:
        pass


def read_port():
    try:
        with open(PORT_FILE, encoding="utf-8") as fh:
            return int(fh.read().strip())
    except (OSError, ValueError):
        return None


def alive(port):
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/settings", timeout=0.4
        ) as resp:
            return resp.status == 200
    except Exception:
        return False


def ensure_service():
    port = read_port()
    if port and alive(port):
        return port
    for candidate in PORTS:  # 端口文件丢了就快速试前几个常见端口
        if alive(candidate):
            return candidate
    # 没在跑：拉起托盘版服务，再等它就绪
    try:
        subprocess.Popen(
            ["wscript.exe", LAUNCHER],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError as exc:
        alert(f"启动传文件服务失败：{exc}")
        return None
    for _ in range(40):  # 最多等 20 秒
        time.sleep(0.5)
        port = read_port()
        if port and alive(port):
            return port
        for candidate in PORTS[:3]:
            if alive(candidate):
                return candidate
    return None


def hand_over(port, src):
    body = json.dumps({"path": src}).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/send",
        data=body,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.loads(resp.read())


def open_page(port):
    now = time.time()
    try:
        if os.path.exists(MARKER) and now - os.path.getmtime(MARKER) < OPEN_DEDUP_SECONDS:
            os.utime(MARKER, None)
            return
    except OSError:
        pass
    try:
        with open(MARKER, "w", encoding="utf-8") as fh:
            fh.write(str(now))
    except OSError:
        pass
    webbrowser.open(f"http://127.0.0.1:{port}/?view=desktop")


def main():
    if len(sys.argv) < 2:
        alert("没有收到文件。请右键单个文件后重试。")
        return
    src = os.path.abspath(sys.argv[1])
    if not os.path.isfile(src):
        alert(f"文件不存在或不是文件：\n{src}")
        return

    port = ensure_service()
    if not port:
        alert("传文件服务没能启动。\n请先双击桌面的「手机传文件」，再右键发送。")
        return

    try:
        result = hand_over(port, src)
    except Exception as exc:
        alert(f"发送失败：{exc}")
        return

    if not result.get("ok"):
        alert(f"发送失败：{result.get('error') or '未知错误'}")
        return

    open_page(port)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        import traceback

        alert(traceback.format_exc()[-700:])
