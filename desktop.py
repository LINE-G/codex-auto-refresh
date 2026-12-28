# -*- coding: utf-8 -*-
"""Codex 自动触发 —— 桌面软件外壳（独立窗口、无地址栏、无黑框）。

用法：
    pythonw desktop.py            # 正常启动（桌面快捷方式就是它）
    python  desktop.py --check    # 自检：确认/启动本地服务与图标路由后退出，不开窗口
    python  desktop.py --port 8765

说明：
  * 本文件只是“外壳”，不包含业务逻辑。真正的界面和逻辑都在同目录：
      ui.html              界面（改样式、文案、交互）
      codex_auto_trigger.py 核心（额度查询、调度、发送、HTTP 接口）
  改完任何文件保存后，关闭窗口重新双击图标即可生效。
  * 关闭窗口只会退出面板服务；已经启动的后台触发引擎（独立进程）继续运行，
    任务状态保存在 jobs/ 里，下次打开自动接管。
"""
import ctypes
import ctypes.wintypes as wt
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LOGS_DIR = ROOT / "logs"
PROFILE_DIR = ROOT / "app_profile"
MUTEX_NAME = "Local\\CodexAutoTriggerDesktop"
WINDOW_TITLE_KEY = "Codex 自动触发"
DEFAULT_PORT = 8765


# ------------------------------------------------------------ 日志（pythonw 无控制台）
def log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S") + "  " + str(msg)
    try:
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOGS_DIR / "desktop.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    try:
        if sys.stdout is not None:
            print(line, flush=True)
    except Exception:
        pass


# ------------------------------------------------------------ 单实例
def acquire_single_instance():
    """返回互斥体句柄；已有实例时返回 None。"""
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.restype = ctypes.c_void_p
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        h = k32.CreateMutexW(None, False, MUTEX_NAME)
        err = ctypes.get_last_error()
        if not h:
            log("创建互斥体失败（继续启动）：err=%s" % err)
            return -1
        if err == 183:  # ERROR_ALREADY_EXISTS
            k32.CloseHandle(h)
            return None
        return h
    except Exception as e:
        log("单实例检查失败（继续启动）：%r" % (e,))
        return -1


def focus_existing_window():
    """把已经打开的应用窗口提到前台。"""
    try:
        user32 = ctypes.windll.user32
        EnumWindowsProc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        found = []

        def _cb(hwnd, lparam):
            try:
                if not user32.IsWindowVisible(hwnd):
                    return True
                n = user32.GetWindowTextLengthW(hwnd)
                if n <= 0:
                    return True
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                if WINDOW_TITLE_KEY in buf.value:
                    found.append(hwnd)
                    return False
            except Exception:
                pass
            return True

        user32.EnumWindows(EnumWindowsProc(_cb), 0)
        if not found:
            return False
        hwnd = found[0]
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)   # SW_RESTORE
        else:
            user32.ShowWindow(hwnd, 5)   # SW_SHOW
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception as e:
        log("激活已有窗口失败：%r" % (e,))
        return False


# ------------------------------------------------------------ 浏览器窗口
def find_browser():
    cands = []
    for env in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(env)
        if not base:
            continue
        cands.append(Path(base) / "Google/Chrome/Application/chrome.exe")
        cands.append(Path(base) / "Microsoft/Edge/Application/msedge.exe")
    # Chromium 内核第三方浏览器兜底
    for base in (os.environ.get("LOCALAPPDATA") or "",):
        if base:
            cands.append(Path(base) / "Chromium/Application/chrome.exe")
    for p in cands:
        try:
            if p.exists():
                return str(p)
        except Exception:
            pass
    return None


def profile_in_use(profile_dir):
    """是否有 chrome/msedge 进程仍在使用这个独立 profile（用于识别“窗口被已有实例接管”）。"""
    key = Path(profile_dir).name
    ps = (
        "$p = Get-CimInstance Win32_Process -Filter \"Name='chrome.exe' OR Name='msedge.exe'\" | "
        "Where-Object { $_.CommandLine -like '*%s*' }; "
        "if ($p) { 'YES' } else { 'NO' }" % key
    )
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, text=True, timeout=20,
            creationflags=0x08000000,  # CREATE_NO_WINDOW
        )
        return "YES" in (out.stdout or "")
    except Exception:
        return False


def launch_window(exe, url, profile_dir):
    args = [
        exe,
        "--app=" + url,
        "--user-data-dir=" + str(profile_dir),
        "--window-size=1460,980",
        "--window-position=160,70",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-mode",
        "--disable-sync",
        "--disable-extensions",
        "--no-service-autorun",
    ]
    return subprocess.Popen(
        args, cwd=str(ROOT),
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


# ------------------------------------------------------------ 服务
def find_existing_server(port):
    import codex_auto_trigger as cat
    for p in range(port, port + 8):
        if cat.is_our_server(p):
            return p
    return None


def _engine_watchdog():
    """每 45 秒检查一次：有任何“状态 active 但引擎已不在”的任务就自动拉起引擎（进程崩溃自愈）。"""
    import codex_auto_trigger as cat
    while True:
        time.sleep(45)
        try:
            resumed = cat.auto_resume_orphans()
            if resumed:
                log("看门狗：自动恢复引擎 %s" % ", ".join(resumed))
        except Exception as e:
            log("看门狗异常：%r" % (e,))


def start_server(port):
    """没有服务在跑时，在本进程里起一个（后台线程）。返回 (httpd, thread, bound_port, resumed)。"""
    import codex_auto_trigger as cat
    httpd = None
    bound = None
    for p in range(port, port + 10):
        try:
            httpd = cat.FastThreadingHTTPServer(("127.0.0.1", p), cat.Handler)
            httpd.daemon_threads = True
            bound = p
            break
        except OSError:
            continue
    if httpd is None:
        return None, None, None, []
    resumed = cat.auto_resume_orphans()
    threading.Thread(target=_engine_watchdog, daemon=True).start()
    t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.3}, daemon=True)
    t.start()
    return httpd, t, bound, resumed


def main():
    args = sys.argv[1:]
    check = "--check" in args
    port = DEFAULT_PORT
    if "--port" in args:
        try:
            port = int(args[args.index("--port") + 1])
        except Exception:
            pass

    if not check:
        mutex = acquire_single_instance()
        if mutex is None:
            # 已有实例：先尝试把窗口提到前台；找不到窗口就对着已有服务再开一个窗口
            log("检测到已有实例，尝试激活窗口")
            if not focus_existing_window():
                p = find_existing_server(port) or port
                url = "http://127.0.0.1:%d/" % p
                deadline = time.time() + 10
                while not find_existing_server(port) and time.time() < deadline:
                    time.sleep(0.4)
                p = find_existing_server(port)
                if p:
                    url = "http://127.0.0.1:%d/" % p
                    exe = find_browser()
                    if exe:
                        launch_window(exe, url, PROFILE_DIR)
                    else:
                        webbrowser.open(url)
                else:
                    log("已有实例但服务尚未就绪，稍后再试")
            return 0
    else:
        mutex = None

    import codex_auto_trigger as cat

    existing = find_existing_server(port)
    own_server = False
    httpd = None
    server_thread = None
    resumed = []
    if existing:
        bound = existing
        log("复用已在运行的面板服务：端口 %d" % bound)
    else:
        httpd, server_thread, bound, resumed = start_server(port)
        if httpd is None:
            log("没有可用端口（%d-%d），启动失败" % (port, port + 9))
            return 1
        own_server = True
        log("面板服务已启动：端口 %d（pid %d）%s" % (
            bound, os.getpid(), ("，自动恢复 %d 个后台引擎：%s" % (len(resumed), ", ".join(resumed))) if resumed else ""))
    url = "http://127.0.0.1:%d/" % bound

    if check:
        # 自检：验证 ping / 首页 / 图标 / 线程接口都在线
        ok_all = True
        for path, must in (("/api/ping", b"codex-auto-trigger"), ("/", b"Codex"), ("/favicon.ico", b"\x00\x00\x01\x00"),
                           ("/icon.png", b"\x89PNG"), ("/api/threads?limit=1", b"ok")):
            try:
                with urllib.request.urlopen(url.rstrip("/") + path, timeout=6) as r:
                    body = r.read()
                    good = (r.status == 200) and (must in body or path == "/api/threads?limit=1")
                    ok_all = ok_all and good
                    print("  %-24s %s %d bytes" % (path, "OK" if good else "BAD", len(body)))
            except Exception as e:
                ok_all = False
                print("  %-24s FAIL %r" % (path, e))
        print("CHECK_%s url=%s own_server=%s" % ("OK" if ok_all else "FAILED", url, own_server))
        if own_server:
            try:
                httpd.shutdown()
                httpd.server_close()
            except Exception:
                pass
        return 0 if ok_all else 2

    exe = find_browser()
    if exe:
        log("打开应用窗口：%s" % exe)
        proc = launch_window(exe, url, PROFILE_DIR)
        t0 = time.time()
        closed_by_page = False
        while True:
            rc = proc.poll()
            if rc is None:
                # 页面里点了“退出面板服务”：服务线程结束 → 把窗口也关掉
                if own_server and server_thread is not None and not server_thread.is_alive():
                    log("面板服务已在页面中退出，关闭窗口")
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                    closed_by_page = True
                    break
                time.sleep(0.4)
                continue
            # 浏览器进程退出
            fast = (time.time() - t0) < 4.0
            if fast and profile_in_use(PROFILE_DIR):
                log("窗口由已有浏览器实例接管，等待其关闭")
                while profile_in_use(PROFILE_DIR):
                    time.sleep(2.0)
                log("窗口已关闭")
            elif fast and rc == 0:
                # 启动后立刻退出又没有浏览器接管：可能被策略限制，退回默认浏览器
                log("应用窗口未能保持（rc=0 且无浏览器占用 profile），改用默认浏览器打开")
                webbrowser.open(url)
                while True:
                    if own_server and server_thread is not None and not server_thread.is_alive():
                        break
                    time.sleep(1.0)
            else:
                log("窗口已关闭（rc=%s，窗口时长 %.0f 秒）" % (rc, time.time() - t0))
            break
        if not closed_by_page and own_server:
            pass
    else:
        log("未找到 Chrome/Edge，用默认浏览器打开；面板服务将保持后台运行，点页面“退出面板服务”退出")
        webbrowser.open(url)
        while True:
            if own_server and server_thread is not None and not server_thread.is_alive():
                break
            time.sleep(1.0)

    if own_server and httpd is not None:
        try:
            httpd.shutdown()
            httpd.server_close()
        except Exception:
            pass
    log("桌面外壳退出")
    return 0


if __name__ == "__main__":
    sys.exit(main())
