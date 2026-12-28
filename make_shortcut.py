# -*- coding: utf-8 -*-
"""在桌面创建「Codex 自动触发」快捷方式（带图标，双击直接以软件窗口启动）。

用纯 ctypes 调用系统 COM（IShellLinkW + IPersistFile），不依赖 pywin32。
把整个文件夹搬到别处后，重新运行一次本脚本即可在新位置重建快捷方式：
    python make_shortcut.py
"""
import ctypes
import sys
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SHORTCUT_NAME = "Codex 自动触发.lnk"

# ---------------- COM 基础
ole32 = ctypes.windll.ole32
ole32.CoCreateInstance.restype = ctypes.c_long
ole32.CoCreateInstance.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong,
                                   ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]


class GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_ulong),
                ("Data2", ctypes.c_ushort),
                ("Data3", ctypes.c_ushort),
                ("Data4", ctypes.c_ubyte * 8)]


def _guid(s):
    p = s.strip("{}").split("-")
    g = GUID()
    g.Data1 = int(p[0], 16)
    g.Data2 = int(p[1], 16)
    g.Data3 = int(p[2], 16)
    tail = bytes.fromhex(p[3] + p[4])
    for i, b in enumerate(tail):
        g.Data4[i] = b
    return g


CLSID_ShellLink = _guid("00021401-0000-0000-C000-000000000046")
IID_IShellLinkW = _guid("000214F9-0000-0000-C000-000000000046")
IID_IPersistFile = _guid("0000010b-0000-0000-C000-000000000046")


def _call(ptr, index, restype, argtypes, *args):
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return proto(vtbl[index])(ptr, *args)


def _desktop_dir():
    buf = ctypes.create_unicode_buffer(260)
    # CSIDL_DESKTOPDIRECTORY = 0x10
    ctypes.windll.shell32.SHGetFolderPathW(None, 0x10, None, 0, buf)
    if buf.value:
        return Path(buf.value)
    return Path.home() / "Desktop"


def _startup_dir():
    """开机自启：当前用户「启动」文件夹（登录后自动拉起面板，自动接管未完成的任务）。"""
    buf = ctypes.create_unicode_buffer(260)
    # CSIDL_STARTUP = 0x07
    ctypes.windll.shell32.SHGetFolderPathW(None, 0x07, None, 0, buf)
    if buf.value:
        return Path(buf.value)
    return Path.home() / "AppData/Roaming/Microsoft/Windows/Start Menu/Programs/Startup"


def _pythonw():
    exe = Path(sys.executable)
    pw = exe.with_name("pythonw.exe")
    return str(pw if pw.exists() else exe)


def create_shortcut(lnk_path, target, arguments, workdir, icon, desc):
    hr = ole32.CoInitialize(None)
    link = ctypes.c_void_p()
    r = ole32.CoCreateInstance(ctypes.byref(CLSID_ShellLink), None, 1,
                               ctypes.byref(IID_IShellLinkW), ctypes.byref(link))
    if r != 0 or not link:
        raise RuntimeError("CoCreateInstance failed: 0x%08X" % (r & 0xFFFFFFFF))
    try:
        _call(link, 20, ctypes.c_long, [ctypes.c_wchar_p], target)        # SetPath
        _call(link, 11, ctypes.c_long, [ctypes.c_wchar_p], arguments)     # SetArguments
        _call(link, 9, ctypes.c_long, [ctypes.c_wchar_p], workdir)        # SetWorkingDirectory
        _call(link, 7, ctypes.c_long, [ctypes.c_wchar_p], desc)           # SetDescription
        _call(link, 17, ctypes.c_long, [ctypes.c_wchar_p, ctypes.c_int], icon, 0)  # SetIconLocation
        pf = ctypes.c_void_p()
        hr = _call(link, 0, ctypes.c_long, [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
                   ctypes.byref(IID_IPersistFile), ctypes.byref(pf))     # QueryInterface
        if hr != 0:
            raise RuntimeError("QueryInterface(IPersistFile) failed: 0x%08X" % (hr & 0xFFFFFFFF))
        try:
            hr = _call(pf, 6, ctypes.c_long, [ctypes.c_wchar_p, wintypes.BOOL],
                       str(lnk_path), True)                               # IPersistFile::Save
            if hr != 0:
                raise RuntimeError("IPersistFile::Save failed: 0x%08X" % (hr & 0xFFFFFFFF))
        finally:
            _call(pf, 2, ctypes.c_ulong, [])                              # Release
    finally:
        _call(link, 2, ctypes.c_ulong, [])                                # Release
        try:
            ole32.CoUninitialize()
        except Exception:
            pass


def main():
    target = _pythonw()
    arguments = '"%s"' % (ROOT / "desktop.py")
    icon = str(ROOT / "icon.ico")
    desc = "Codex 自动触发：预选对话，额度重置后立即自动发送"
    places = [("桌面", _desktop_dir()), ("程序目录", ROOT), ("开机启动", _startup_dir())]
    for label, p in places:
        lnk = p / SHORTCUT_NAME
        create_shortcut(lnk, target, arguments, str(ROOT), icon, desc)
        print("已创建快捷方式（%s）：" % label, lnk)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
