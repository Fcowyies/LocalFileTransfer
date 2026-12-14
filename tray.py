#!/usr/bin/env python3
"""托盘常驻版传文件服务（无命令行窗口）。

双击快捷方式后常驻通知区：
  · 左键单击 → 打开网页（带二维码的电脑端页面）
  · 右键     → 菜单：打开网页 / 复制地址 / 打开存储目录 / 查看日志 / 退出
"""

import os
import sys
import time
import traceback

BASE = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(BASE, "tray.log")

# pythonw 下 sys.stdout 是 None，任何 print 都会抛异常，先接管日志
try:
    _log = open(LOG_PATH, "w", encoding="utf-8", buffering=1)
except OSError:
    _log = open(os.devnull, "w", encoding="utf-8")


class _Timestamped:
    """给日志每行加时间戳，排查“启动后什么时候退的”很直观。"""

    def __init__(self, fh):
        self._fh = fh
        self._at_line_start = True

    def write(self, text):
        for part in text.splitlines(keepends=True):
            if self._at_line_start and part.strip():
                self._fh.write(time.strftime("[%H:%M:%S] "))
            self._fh.write(part)
            self._at_line_start = part.endswith(("\n", "\r"))

    def flush(self):
        self._fh.flush()

    def isatty(self):
        return False


sys.stdout = _Timestamped(_log)
sys.stderr = sys.stdout
sys.path.insert(0, BASE)

import ctypes  # noqa: E402
import subprocess  # noqa: E402
import threading  # noqa: E402
import urllib.request  # noqa: E402
import webbrowser  # noqa: E402

import pystray  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402

import fileshare as fs  # noqa: E402

PORTS = range(8000, 8020)
ICON_PATH = os.path.join(BASE, "fileshare.ico")
PORT_FILE = os.path.join(BASE, ".port")
MUTEX_NAME = "Local\\DSH_FileShare_Tray"
SELFTEST = "--selftest" in sys.argv

_mutex = None


_MASTER = None


def _draw_master(side=256):
    """蓝色圆角底 + 白色纸飞机；在固定 256 画布上画，缩放不失真。"""
    img = Image.new("RGBA", (side, side), (0, 0, 0, 0))

    # 竖向渐变底（浅蓝 -> 品牌蓝），比纯色更有质感
    grad = Image.new("RGBA", (1, side))
    top, bottom = (77, 148, 250), (41, 98, 214)
    for y in range(side):
        t = y / max(1, side - 1)
        grad.putpixel(
            (0, y),
            tuple(int(top[i] + (bottom[i] - top[i]) * t) for i in range(3)) + (255,),
        )
    grad = grad.resize((side, side))

    mask = Image.new("L", (side, side), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (0, 0, side - 1, side - 1), radius=int(side * 0.23), fill=255
    )
    img.paste(grad, (0, 0), mask)

    d = ImageDraw.Draw(img)
    s = side / 256.0

    def p(x, y):
        return (x * s, y * s)

    # 纸飞机：机头在右上，左翼展开，右下是尾翼
    nose = p(232, 34)
    left = p(26, 120)
    notch = p(110, 152)
    tail = p(130, 226)

    white = (255, 255, 255, 255)
    soft = (255, 255, 255, 190)

    d.polygon([nose, left, notch], fill=white)      # 上翼
    d.polygon([notch, nose, tail], fill=soft)       # 下翼，半透明做出折面
    # 折线：机头到缺口，让两个面有分界
    d.line([nose, notch], fill=(41, 98, 214, 120), width=max(1, int(3 * s)))
    return img


def make_image(size=64):
    global _MASTER
    if _MASTER is None:
        _MASTER = _draw_master(256)
    if size == 256:
        return _MASTER
    return _MASTER.resize((size, size), Image.LANCZOS)


def ensure_icon_file():
    """生成 .ico 供快捷方式使用，已存在就不重建。"""
    if os.path.exists(ICON_PATH):
        return
    try:
        img = make_image(256)
        img.save(ICON_PATH, sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (256, 256)])
    except Exception:
        traceback.print_exc()


def copy_to_clipboard(text: str) -> bool:
    """用 Win32 API 写剪贴板，进程退出后内容依然保留。"""
    try:
        import ctypes

        CF_UNICODETEXT = 13
        GMEM_MOVEABLE = 0x0002
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        if not user32.OpenClipboard(None):
            return False
        try:
            user32.EmptyClipboard()
            payload = text.encode("utf-16-le") + b"\x00\x00"
            handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(payload))
            if not handle:
                return False
            ptr = kernel32.GlobalLock(handle)
            ctypes.memmove(ptr, payload, len(payload))
            kernel32.GlobalUnlock(handle)
            user32.SetClipboardData(CF_UNICODETEXT, handle)
            return True
        finally:
            user32.CloseClipboard()
    except Exception:
        traceback.print_exc()
        return False


def ask_yes_no(message, title="传文件", auto_close_ms=None):
    """弹一个真正会显示到最前面的确认框，返回 True/False；弹不出来返回 None。

    不用 MessageBoxW / tkinter.messagebox：
      · MessageBoxW 从托盘回调线程调用时没有窗口所有者，实测会卡住且不显示
        （就是「点退出毫无反应」的元凶）；
      · messagebox 在无父窗口时也可能被其它窗口盖住。
    这里自绘一个置顶、居中、抢焦点的窗口，行为完全可控。
    """
    try:
        import tkinter as tk

        result = {"ok": None}
        root = tk.Tk()
        root.title(title)
        root.attributes("-topmost", True)
        root.resizable(False, False)
        root.configure(bg="#fafbfc")

        wrap = tk.Frame(root, bg="#fafbfc", padx=22, pady=18)
        wrap.pack(fill="both", expand=True)
        tk.Label(wrap, text=message, bg="#fafbfc", fg="#1f2328", justify="left",
                 font=("Microsoft YaHei UI", 10)).pack(anchor="w")

        btns = tk.Frame(wrap, bg="#fafbfc")
        btns.pack(fill="x", pady=(16, 0))

        def choose(value):
            result["ok"] = value
            root.destroy()

        no_btn = tk.Button(btns, text="否，继续运行", width=12, command=lambda: choose(False))
        no_btn.pack(side="right", padx=(8, 0))
        yes_btn = tk.Button(btns, text="是，退出", width=10, command=lambda: choose(True),
                            default="active")
        yes_btn.pack(side="right")

        root.bind("<Escape>", lambda _e: choose(False))
        root.bind("<Return>", lambda _e: choose(True))
        root.protocol("WM_DELETE_WINDOW", lambda: choose(False))

        root.update_idletasks()
        w, h = root.winfo_width(), root.winfo_height()
        x = max(0, (root.winfo_screenwidth() - w) // 2)
        y = max(0, (root.winfo_screenheight() - h) // 3)
        root.geometry(f"+{x}+{y}")
        root.lift()
        root.focus_force()
        no_btn.focus_set()

        if auto_close_ms:  # 自检用：到点自动选「否」，不会误关服务
            root.after(auto_close_ms, lambda: choose(False))

        root.mainloop()
        try:
            root.destroy()
        except Exception:
            pass
        return result["ok"]
    except Exception:
        traceback.print_exc()
        return None


def _shutdown_and_exit(icon_obj, state):
    """关闭服务并让进程真正结束。任何一步失败都不影响退出。"""
    print("收到退出请求，开始关闭服务")
    try:
        server = state.get("server")
        if server is not None:
            threading.Thread(target=server.shutdown, daemon=True).start()
            # 给在途请求一点收尾时间，但绝不无限等
            is_down = getattr(server, "_BaseServer__is_shut_down", None)
            for _ in range(30):
                if is_down is not None and is_down.is_set():
                    break
                time.sleep(0.05)
            try:
                server.server_close()
            except Exception:
                traceback.print_exc()
    except Exception:
        traceback.print_exc()

    clear_port_file()
    try:
        icon_obj.stop()
    except Exception:
        traceback.print_exc()

    # 看门狗：如果消息循环没能正常退出，4 秒后强制结束进程，保证「退出」一定生效
    def force_exit():
        time.sleep(4)
        print("消息循环未退出，强制结束进程")
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.flush()
            except Exception:
                pass
        os._exit(0)

    threading.Thread(target=force_exit, daemon=True).start()
    print("已请求退出")


def _confirm_and_quit(icon_obj, icon, state):
    """在工作线程里确认再退出，避免阻塞托盘的 Win32 消息循环。"""
    answer = ask_yes_no(
        "确定要停止传文件服务吗？\n\n停止后手机将无法再访问，"
        "需要重新双击桌面「手机传文件」才能恢复。",
        "传文件",
    )
    if answer is False:
        print("用户取消退出")
        return
    if answer is None:
        # 确认框弹不出来时不要把人困住：记日志后照常退出
        print("确认框无法显示，直接退出")
    _shutdown_and_exit(icon_obj, state)


def acquire_instance():
    """用命名互斥体判单实例，比逐个端口探测快得多（Windows 探测空端口要等超时）。"""
    global _mutex
    try:
        kernel32 = ctypes.windll.kernel32
        _mutex = kernel32.CreateMutexW(None, True, MUTEX_NAME)
        return kernel32.GetLastError() != 183  # ERROR_ALREADY_EXISTS
    except Exception:
        traceback.print_exc()
        return True


def read_port_file():
    try:
        with open(PORT_FILE, encoding="utf-8") as fh:
            return int(fh.read().strip())
    except (OSError, ValueError):
        return None


def write_port_file(port):
    try:
        with open(PORT_FILE, "w", encoding="utf-8") as fh:
            fh.write(str(port))
    except OSError:
        traceback.print_exc()


def clear_port_file():
    try:
        os.remove(PORT_FILE)
    except OSError:
        pass


def probe_port(port) -> bool:
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/settings", timeout=0.4
        ) as resp:
            return resp.status == 200
    except Exception:
        return False


def find_running():
    """已有实例在跑就返回端口，供第二次双击时直接打开页面。

    端口文件丢失时才小幅兜底探测：探测空端口在 Windows 上要等满超时，
    所以这里只试最前面几个，不做全范围扫描。
    """
    port = read_port_file()
    if port and probe_port(port):
        return port
    for candidate in list(PORTS)[:3]:
        if probe_port(candidate):
            return candidate
    return None


def start_server():
    server = None
    port = None
    for candidate in PORTS:
        if not fs.port_free(candidate):
            continue
        try:
            server = fs.ThreadingHTTPServer(("0.0.0.0", candidate), fs.Handler)
            port = candidate
            break
        except OSError:
            continue
    if server is None:
        raise RuntimeError("8000-8019 端口都被占用了")

    fs.bootstrap_server(server, port, addrs=fs.detect_addresses(port))

    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=fs.sweeper, args=(server,), daemon=True).start()
    return server, port


def autostart_link():
    appdata = os.environ.get("APPDATA") or ""
    return os.path.join(
        appdata, r"Microsoft\Windows\Start Menu\Programs\Startup", "手机传文件.lnk"
    )


def autostart_enabled():
    try:
        return os.path.exists(autostart_link())
    except OSError:
        return False


def set_autostart(enable):
    """开机自启：往「启动」文件夹放/删一个快捷方式（无需管理员权限）。"""
    link = autostart_link()
    try:
        if not enable:
            if os.path.exists(link):
                os.remove(link)
            return True, "已关闭开机自启"
        os.makedirs(os.path.dirname(link), exist_ok=True)
        launcher = os.path.join(BASE, "启动托盘.vbs")
        ps = (
            "$w=New-Object -ComObject WScript.Shell;"
            f"$s=$w.CreateShortcut('{link}');"
            "$s.TargetPath='wscript.exe';"
            f"$s.Arguments='\"{launcher}\"';"
            f"$s.WorkingDirectory='{BASE}';"
            f"$s.IconLocation='{ICON_PATH},0';"
            "$s.Description='传文件服务（开机自启）';"
            "$s.Save()"
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
            capture_output=True,
            timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0:
            return False, proc.stderr.decode("utf-8", "replace")[:120]
        return True, "已开启开机自启"
    except Exception as exc:
        return False, str(exc)


def main():
    if not acquire_instance():
        port = find_running() or read_port_file() or PORTS[0]
        print(f"已有实例在运行（端口 {port}），直接打开页面")
        webbrowser.open(f"http://127.0.0.1:{port}/?view=desktop")
        return

    ensure_icon_file()
    server, port = start_server()
    write_port_file(port)

    state = {"server": server, "port": port}
    state["url"] = f"http://127.0.0.1:{port}/?view=desktop"
    print(f"服务已启动：{state['url']}")

    ip = (server.addrs[0]["ip"] if server.addrs else "未检测到网卡")
    icon = pystray.Icon("fileshare", make_image(), f"传文件 · {ip}:{port}")

    def do_open(_icon, _item):
        webbrowser.open(state["url"])

    def do_copy(_icon, _item):
        ok = copy_to_clipboard(f"http://{ip}:{state['port']}/")
        icon.notify("地址已复制" if ok else "复制失败", "传文件")

    def do_folder(_icon, _item):
        try:
            os.startfile(state["server"].root)
        except Exception:
            traceback.print_exc()

    def do_log(_icon, _item):
        try:
            os.startfile(LOG_PATH)
        except Exception:
            traceback.print_exc()

    def toggle_autostart(icon_obj, _item):
        ok, msg = set_autostart(not autostart_enabled())
        print(f"开机自启：{msg}")
        icon_obj.notify(msg, "传文件")

    def do_quit(icon_obj, _item):
        """确认后退出。

        确认框和关闭服务都放到工作线程：托盘回调运行在 Win32 消息循环线程上，
        在这里弹模态框会把整个消息循环卡死（表现为点了「退出」毫无反应）。
        """
        print("点击了「退出」")
        threading.Thread(
            target=_confirm_and_quit, args=(icon_obj, icon, state), daemon=True
        ).start()

    def do_force_quit(icon_obj, _item):
        """不弹确认，直接退。确认框万一出问题时的逃生通道。"""
        print("点击了「强制退出」")
        threading.Thread(
            target=_shutdown_and_exit, args=(icon_obj, state), daemon=True
        ).start()

    icon.menu = pystray.Menu(
        pystray.MenuItem("打开网页", do_open, default=True),
        pystray.MenuItem("复制访问地址", do_copy),
        pystray.MenuItem("打开存储目录", do_folder),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(
            "开机自启",
            toggle_autostart,
            checked=lambda _item: autostart_enabled(),
        ),
        pystray.MenuItem("查看日志", do_log),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("退出（会停止服务）", do_quit),
        pystray.MenuItem("强制退出（不确认）", do_force_quit),
    )

    if SELFTEST:  # 自检模式：跑几秒自动退，用于自动化验证
        threading.Timer(6, icon.stop).start()
    else:
        webbrowser.open(state["url"])

    icon.run()
    print("已退出")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
        if not SELFTEST:
            try:
                import ctypes

                ctypes.windll.user32.MessageBoxW(
                    0,
                    traceback.format_exc()[-900:],
                    "传文件服务启动失败",
                    0x10,
                )
            except Exception:
                pass
