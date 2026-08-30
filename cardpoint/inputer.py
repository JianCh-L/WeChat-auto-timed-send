# -*- coding: utf-8 -*-
"""消息输入模块：剪贴板 + SendInput 键盘事件（无 hook、无进程注入）。

说明：
  - 用 SendInput 注入系统级键盘事件，与真实按键等效，微信无法区分，
    是「UI 级自动化」而非「注入」，封号风险远低于 hook/DLL 注入方案。
  - 文本通过剪贴板一次性粘贴（Ctrl+V），避免逐字输入带来的时间不确定。
  - 所有函数返回 perf_counter 时间戳，供卡点链路记录。
"""
import ctypes
import ctypes.wintypes as wt
import time
from typing import Tuple

from .util import LOG

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

# 常量
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
GMEM_ZEROINIT = 0x0040
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
VK_CONTROL = 0x11
VK_RETURN = 0x0D
VK_A = 0x41

# 统一声明 Win32 函数签名（64 位下句柄必须 c_void_p，否则截断/溢出）
kernel32.GlobalAlloc.restype = ctypes.c_void_p
kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
user32.SetClipboardData.restype = ctypes.c_void_p
user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
user32.GetClipboardData.restype = ctypes.c_void_p
user32.GetClipboardData.argtypes = [ctypes.c_uint]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wt.WORD),
        ("wScan", wt.WORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.POINTER(wt.ULONG)),
    ]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD),
        ("dwFlags", wt.DWORD), ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.POINTER(wt.ULONG)),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wt.DWORD), ("wParamL", wt.WORD), ("wParamH", wt.WORD)]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wt.DWORD), ("u", _INPUT_UNION)]


user32.SendInput.argtypes = [ctypes.c_uint, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = ctypes.c_uint


def _send_keyboard(vk: int, scan: int = 0, flags: int = 0) -> None:
    inp = INPUT()
    inp.type = INPUT_KEYBOARD
    inp.ki.wVk = vk
    inp.ki.wScan = scan
    inp.ki.dwFlags = flags
    inp.ki.time = 0
    inp.ki.dwExtraInfo = None
    sent = user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
    if sent != 1:
        LOG.warning("SendInput 失败（返回 %d），vk=%d flags=%d", sent, vk, flags)


def press_key(vk: int, hold: float = 0.02) -> Tuple[float, float]:
    """按下并释放一个虚拟键，返回 (按下时刻, 释放时刻) perf。"""
    t_down = time.perf_counter()
    _send_keyboard(vk, 0, 0)
    t_after_down = time.perf_counter()
    time.sleep(hold)
    _send_keyboard(vk, 0, KEYEVENTF_KEYUP)
    t_up = time.perf_counter()
    return t_down, t_up


def press_enter() -> Tuple[float, float]:
    return press_key(VK_RETURN)


def ctrl_v() -> Tuple[float, float]:
    """Ctrl+V 粘贴。返回 (按下 Ctrl 时刻, 释放 V 时刻)。"""
    t0 = time.perf_counter()
    _send_keyboard(VK_CONTROL, 0, 0)
    _send_keyboard(ord("V"), 0, 0)
    _send_keyboard(ord("V"), 0, KEYEVENTF_KEYUP)
    _send_keyboard(VK_CONTROL, 0, KEYEVENTF_KEYUP)
    t1 = time.perf_counter()
    return t0, t1


def hotkey(modifier: int, key: int) -> None:
    """按下组合键（modifier+key），如 hotkey(VK_CONTROL, ord('F'))。"""
    _send_keyboard(modifier, 0, 0)
    _send_keyboard(key, 0, 0)
    _send_keyboard(key, 0, KEYEVENTF_KEYUP)
    _send_keyboard(modifier, 0, KEYEVENTF_KEYUP)


def type_text(text: str, interval: float = 0.05) -> None:
    """逐字输入文本（KEYEVENTF_UNICODE，绕过输入法，中文/英文通用）。

    与旧项目 SendKeys(name, interval) 等效：微信搜索框按字符实时出结果。
    """
    for ch in text:
        code = ord(ch)
        inp = INPUT()
        inp.type = INPUT_KEYBOARD
        inp.ki.wVk = 0
        inp.ki.wScan = code & 0xFFFF
        inp.ki.dwFlags = KEYEVENTF_UNICODE
        inp.ki.time = 0
        inp.ki.dwExtraInfo = None
        user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
        inp.ki.dwFlags = KEYEVENTF_UNICODE | KEYEVENTF_KEYUP
        user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
        time.sleep(interval)


# ---------------------------------------------------------------------------
# 剪贴板
# ---------------------------------------------------------------------------


def set_clipboard(text: str) -> None:
    """把文本写入系统剪贴板（Unicode）。失败抛 RuntimeError。"""
    data = (text + "\x00").encode("utf-16-le")
    h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE | GMEM_ZEROINIT, len(data))
    if not h_mem:
        raise RuntimeError("GlobalAlloc 失败")
    try:
        p = kernel32.GlobalLock(h_mem)
        if not p:
            raise RuntimeError("GlobalLock 失败")
        try:
            ctypes.memmove(p, data, len(data))
        finally:
            kernel32.GlobalUnlock(h_mem)
        if not user32.OpenClipboard(None):
            raise RuntimeError("OpenClipboard 失败（剪贴板被占用？）")
        try:
            user32.EmptyClipboard()
            if not user32.SetClipboardData(CF_UNICODETEXT, h_mem):
                raise RuntimeError("SetClipboardData 失败")
            # 成功：所有权移交系统，h_mem 不能再释放
            h_mem = None
        finally:
            user32.CloseClipboard()
    finally:
        if h_mem:
            kernel32.GlobalFree(h_mem)


def get_clipboard() -> str:
    """读取剪贴板文本（用于自测）。"""
    if not user32.OpenClipboard(None):
        return ""
    try:
        h = user32.GetClipboardData(CF_UNICODETEXT)
        if not h:
            return ""
        p = kernel32.GlobalLock(h)
        if not p:
            return ""
        try:
            return ctypes.wstring_at(p).rstrip("\x00")
        finally:
            kernel32.GlobalUnlock(h)
    finally:
        user32.CloseClipboard()


# ---------------------------------------------------------------------------
# 组合动作
# ---------------------------------------------------------------------------


def paste_text(text: str) -> Tuple[float, float]:
    """写入剪贴板并 Ctrl+V。返回 (开始时刻, 粘贴完成时刻) perf。"""
    t0 = time.perf_counter()
    set_clipboard(text)
    t1 = time.perf_counter()
    time.sleep(0.01)  # 给系统剪贴板广播留一点点时间
    ctrl_v()
    t2 = time.perf_counter()
    return t0, t2


def press_enter_at(target_perf: float) -> float:
    """在指定 perf 时刻按下回车（热路径核心）。

    内部自旋直到 target_perf 再发 SendInput，使「按下时刻」与目标的偏差
    收敛到亚毫秒~1ms。返回 SendInput 调用完成时刻。
    """
    while True:
        p = time.perf_counter()
        if p >= target_perf:
            break
        # 距目标较远时让出 CPU；<2ms 时自旋
        if target_perf - p > 0.002:
            time.sleep(0.0005)
    _send_keyboard(VK_RETURN, 0, 0)
    _send_keyboard(VK_RETURN, 0, KEYEVENTF_KEYUP)
    return time.perf_counter()


def press_ctrl_enter_at(target_perf: float) -> float:
    """在指定 perf 时刻按下 Ctrl+Enter（微信「Ctrl+Enter 发送」模式）。"""
    while True:
        p = time.perf_counter()
        if p >= target_perf:
            break
        if target_perf - p > 0.002:
            time.sleep(0.0005)
    _send_keyboard(VK_CONTROL, 0, 0)
    _send_keyboard(VK_RETURN, 0, 0)
    _send_keyboard(VK_RETURN, 0, KEYEVENTF_KEYUP)
    _send_keyboard(VK_CONTROL, 0, KEYEVENTF_KEYUP)
    return time.perf_counter()


def press_enter_at_epoch(target_epoch: float, clock) -> float:
    """按 epoch 目标按回车（内部换算 perf 后调用 press_enter_at）。"""
    target_perf = clock.perf_at_epoch(target_epoch)
    return press_enter_at(target_perf)


def self_test() -> None:
    """自测剪贴板读写（不发送任何按键，安全）。"""
    marker = "cardpoint-clipboard-自测"
    set_clipboard(marker)
    got = get_clipboard()
    LOG.info("剪贴板自测: 写入=%r 读出=%r -> %s", marker, got, "OK" if got == marker else "FAIL")
