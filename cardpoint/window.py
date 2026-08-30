# -*- coding: utf-8 -*-
"""微信窗口操作模块（纯 Win32 API + ctypes，无 hook / 无注入）。

包含：
  - DPI 感知设置（保证 GetWindowRect / 截图的物理像素坐标一致）
  - 按进程名查找微信主窗口
  - 激活窗口（还原最小化 -> SetForegroundWindow -> 校验）
  - 屏幕截图（PIL ImageGrab）
  - 鼠标点击（SetCursorPos + mouse_event）
"""
import ctypes
import ctypes.wintypes as wt
import os
import time
from typing import List, Optional, Tuple

from PIL import Image, ImageGrab

from .util import LOG

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

# ---------------------------------------------------------------------------
# DPI 感知
# ---------------------------------------------------------------------------

_DPI_AWARE_SET = False


def set_dpi_aware() -> None:
    """进程级 DPI 感知（PER_MONITOR_AWARE_V2），必须在创建任何窗口前调用。"""
    global _DPI_AWARE_SET
    if _DPI_AWARE_SET:
        return
    try:
        # SetProcessDpiAwarenessContext(HWND, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
        except Exception:
            user32.SetProcessDPIAware()
    _DPI_AWARE_SET = True
    LOG.debug("DPI 感知已启用")


# ---------------------------------------------------------------------------
# 进程 / 窗口查找
# ---------------------------------------------------------------------------


def _process_name(pid: int) -> str:
    if pid <= 0:
        return ""
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    kernel32.OpenProcess.restype = ctypes.c_void_p  # 64 位句柄防截断
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wt.DWORD(1024)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value).lower()
    finally:
        kernel32.CloseHandle(h)
    return ""


def find_window_by_process(process_names: Tuple[str, ...] = ("wechat.exe", "weixin.exe")) -> Optional[int]:
    """枚举顶层窗口，按进程名匹配微信主窗口。

    返回窗口句柄；微信未运行时返回 None。匹配多个候选进程名
    （老版 WeChat.exe / 新版 Weixin.exe）。最小化窗口也纳入候选
    （排最后），由 activate_window 负责还原。
    """
    found: List[Tuple[int, int]] = []  # (hwnd, area)

    def _cb(hwnd: int, _lparam) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        name = _process_name(pid.value)
        if name in process_names:
            if user32.IsIconic(hwnd):
                found.append((hwnd, -1))  # 最小化窗口排最后
                return True
            rect = wt.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            area = (rect.right - rect.left) * (rect.bottom - rect.top)
            # 排除过小窗口（如无 UI 的托盘残留窗口）
            if area > 200 * 200:
                found.append((hwnd, area))
        return True

    user32.EnumWindows(ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)(_cb), 0)
    if not found:
        return None
    # 面积最大优先（最小化窗口 area=-1 自然靠后）
    found.sort(key=lambda x: x[1], reverse=True)
    return found[0][0]


def get_window_title(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, buf, 512)
    return buf.value


def get_window_info(hwnd: int) -> Tuple[str, str]:
    """返回 (窗口标题, 进程名小写)。"""
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return get_window_title(hwnd), _process_name(pid.value)


def find_window_by_title(title: str, process_names: Tuple[str, ...] = ("wechat.exe", "weixin.exe"),
                         exclude_hwnd: Optional[int] = None) -> Optional[int]:
    """按窗口标题（子串匹配）查找顶层窗口（微信 4.0 的独立聊天窗口）。

    标题如「文件传输助手」；主窗口标题固定为「微信」，可传 exclude_hwnd 排除。
    """
    found: List[Tuple[int, int]] = []

    def _cb(hwnd: int, _lparam) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        if exclude_hwnd is not None and hwnd == exclude_hwnd:
            return True
        pid = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if _process_name(pid.value) not in process_names:
            return True
        buf = ctypes.create_unicode_buffer(256)
        user32.GetWindowTextW(hwnd, buf, 256)
        if title in buf.value:
            rect = wt.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            area = (rect.right - rect.left) * (rect.bottom - rect.top)
            if area > 100 * 100:
                found.append((hwnd, area))
        return True

    user32.EnumWindows(ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)(_cb), 0)
    if not found:
        return None
    found.sort(key=lambda x: x[1], reverse=True)
    return found[0][0]


def get_window_rect(hwnd: int) -> Tuple[int, int, int, int]:
    rect = wt.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return rect.left, rect.top, rect.right, rect.bottom


def activate_window(hwnd: int, verify: bool = True) -> bool:
    """把窗口带到前台。返回是否成功。多轮重试 + Alt 解锁。"""
    keybd_event = user32.keybd_event
    for _ in range(4):
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            time.sleep(0.15)
        user32.SetForegroundWindow(hwnd)
        user32.BringWindowToTop(hwnd)
        time.sleep(0.1)
        if not verify:
            return True
        if user32.GetForegroundWindow() == hwnd:
            return True
        # Windows 限制前台切换：用「模拟 Alt 键」解锁后重试
        keybd_event(0x12, 0, 0, 0)  # ALT down
        keybd_event(0x12, 0, 2, 0)  # ALT up
        time.sleep(0.15)
    return user32.GetForegroundWindow() == hwnd


# ---------------------------------------------------------------------------
# 截图
# ---------------------------------------------------------------------------


def grab_region(bbox: Optional[Tuple[int, int, int, int]] = None) -> Tuple[Image.Image, float]:
    """截图指定屏幕区域 (left, top, right, bottom)，返回 (PIL 图, 截图时刻 perf)。

    截图时刻 = ImageGrab 返回后立即读取的 perf_counter（实际曝光时刻略早，
    对 OCR 时钟卡点模式足够，误差 < 数毫秒）。
    """
    img = ImageGrab.grab(bbox=bbox)
    return img, time.perf_counter()


def grab_window(hwnd: int) -> Tuple[Image.Image, float, Tuple[int, int, int, int]]:
    """截取窗口客户区所在屏幕区域，返回 (图, 截图时刻, 窗口屏幕矩形)。"""
    l, t, r, b = get_window_rect(hwnd)
    img, perf = grab_region((l, t, r, b))
    return img, perf, (l, t, r, b)


# ---------------------------------------------------------------------------
# 鼠标
# ---------------------------------------------------------------------------


def mouse_move(x: int, y: int) -> None:
    user32.SetCursorPos(int(x), int(y))


def mouse_click(x: int, y: int, dwell: float = 0.03) -> None:
    """移动到 (x,y) 并左键单击。"""
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.01)
    user32.mouse_event(0x0002, 0, 0, 0, 0)  # MOUSEEVENTF_LEFTDOWN
    time.sleep(max(dwell, 0.01))
    user32.mouse_event(0x0004, 0, 0, 0, 0)  # MOUSEEVENTF_LEFTUP


def mouse_double_click(x: int, y: int) -> None:
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.01)
    for _ in range(2):
        user32.mouse_event(0x0002, 0, 0, 0, 0)
        user32.mouse_event(0x0004, 0, 0, 0, 0)


# ---------------------------------------------------------------------------
# 屏幕对象（封装常用组合操作）
# ---------------------------------------------------------------------------


class Screen:
    def __init__(self) -> None:
        set_dpi_aware()

    def grab(self, bbox: Optional[Tuple[int, int, int, int]] = None):
        return grab_region(bbox)

    def click(self, x: float, y: float) -> None:
        mouse_click(int(x), int(y))

    def size(self) -> Tuple[int, int]:
        return ImageGrab.grab().size


def self_test() -> None:
    LOG.info("窗口模块自测：查找微信窗口…")
    hwnd = find_window_by_process()
    if hwnd is None:
        LOG.warning("未找到微信窗口（未运行？），跳过窗口自测")
        return
    l, t, r, b = get_window_rect(hwnd)
    LOG.info("微信窗口句柄=%d 矩形=(%d,%d)-(%d,%d) 尺寸=%dx%d", hwnd, l, t, r, b, r - l, b - t)
    ok = activate_window(hwnd)
    LOG.info("激活微信窗口: %s", "成功" if ok else "失败（前台被占用）")
    img, perf, rect = grab_window(hwnd)
    LOG.info("截图成功: %s 时刻 perf=%r", img.size, perf)
