# -*- coding: utf-8 -*-
"""点击穿透的置顶时钟浮层（OCR 卡点模式的时钟源）。

- 置顶、无边框、鼠标穿透（WS_EX_TRANSPARENT），完全不挡微信操作；
- 大号数字显示「HH:MM:SS.mmm」，黑底高对比，专为 OCR 识别优化；
- 同时显示距离目标时刻的剩余时间；
- 预览模式（click_through=False）可拖动，控制台实时打印窗口矩形，
  便于把坐标抄进配置。

时间来源为 Clock（NTP 校正后的真实时间）。
"""
import ctypes
import ctypes.wintypes as wt
import threading
import time
from typing import Optional

from .util import LOG
from .window import set_dpi_aware

user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32
kernel32 = ctypes.windll.kernel32

WS_POPUP = 0x80000000
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_NOACTIVATE = 0x08000000
WS_EX_APPWINDOW = 0x00040000
WM_PAINT = 0x000F
WM_ERASEBKGND = 0x0014
WM_NCHITTEST = 0x0084
WM_CLOSE = 0x0010
WM_DESTROY = 0x0002
WM_TIMER = 0x0113
HTCAPTION = 0x0002
HTCLIENT = 0x0001
LWA_ALPHA = 0x00000002
FW_BOLD = 700
CLEARTYPE_QUALITY = 5
DEFAULT_CHARSET = 1
OUT_DEFAULT_PRECIS = 0
CLIP_DEFAULT_PRECIS = 0
DEFAULT_PITCH = 0
FF_MODERN = 48
WHITE_BRUSH = 0
BLACK_BRUSH = 4


def _create_font(height: int, family: str = "Consolas"):
    for fam in (family, "Segoe UI", "Arial"):
        h = gdi32.CreateFontW(
            -int(height), 0, 0, 0, FW_BOLD, 0, 0, 0, DEFAULT_CHARSET,
            OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS, CLEARTYPE_QUALITY,
            DEFAULT_PITCH | FF_MODERN, fam,
        )
        if h:
            return h
    return gdi32.GetStockObject(WHITE_BRUSH)  # 极端兜底（不该发生）


# 64 位正确的窗口过程签名类型（wintypes 未提供 LRESULT/WPARAM/LPARAM）
LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, WPARAM, LPARAM)


class WNDCLASS(ctypes.Structure):
    _fields_ = [
        ("style", wt.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", ctypes.c_void_p),
        ("hIcon", ctypes.c_void_p),
        ("hCursor", ctypes.c_void_p),
        ("hbrBackground", ctypes.c_void_p),
        ("lpszMenuName", wt.LPCWSTR),
        ("lpszClassName", wt.LPCWSTR),
    ]


class PAINTSTRUCT(ctypes.Structure):
    _fields_ = [
        ("hdc", ctypes.c_void_p),
        ("fErase", ctypes.c_int),
        ("rcPaint", wt.RECT),
        ("fRestore", ctypes.c_int),
        ("fIncUpdate", ctypes.c_int),
        ("rgbReserved", ctypes.c_ubyte * 32),
    ]


# Win32 函数签名（64 位句柄防截断）
user32.CreateWindowExW.restype = ctypes.c_void_p
user32.CreateWindowExW.argtypes = [
    wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
]
user32.LoadCursorW.restype = ctypes.c_void_p
user32.DefWindowProcW.restype = LRESULT
user32.DefWindowProcW.argtypes = [ctypes.c_void_p, wt.UINT, WPARAM, LPARAM]
user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASS)]


class ClockWindow:
    def __init__(
        self,
        clock,
        x: int = 100, y: int = 100, width: int = 720, height: int = 260,
        font_size: int = 96,
        target_epoch: Optional[float] = None,
        click_through: bool = True,
        opacity: int = 255,
        bg_color: int = 0x000000,
        fg_color: int = 0x00FF66,
    ) -> None:
        set_dpi_aware()
        self.clock = clock
        self.target_epoch = target_epoch
        self.click_through = click_through
        self.opacity = opacity
        self.bg = bg_color
        self.fg = fg_color
        self.font_size = font_size
        self._hwnd = None
        self._running = False
        self._text = ""
        self._rect = (x, y, x + width, y + height)
        self._font = None
        self._wndproc = None
        self._last_redraw = 0.0
        self._redraw_interval = 0.02  # 50fps，显示延迟 ≈ 0~20ms

    # ---------------- Win32 窗口 ----------------
    def _register_class(self):
        self._wndproc = WNDPROC(self._wnd_proc)
        wc = WNDCLASS()
        kernel32.GetModuleHandleW.restype = ctypes.c_void_p  # 64 位句柄防截断
        wc.lpfnWndProc = self._wndproc
        wc.hInstance = kernel32.GetModuleHandleW(None)
        wc.lpszClassName = "CardPointClockWnd"
        wc.hCursor = user32.LoadCursorW(None, 32512)  # IDC_ARROW
        wc.hbrBackground = gdi32.GetStockObject(BLACK_BRUSH)
        wc.style = 0
        if not user32.RegisterClassW(ctypes.byref(wc)):
            # 已注册则忽略（GetLastError==ERROR_CLASS_ALREADY_EXISTS）
            pass

    def _wnd_proc(self, hwnd, msg, wparam, lparam):
        if msg == WM_NCHITTEST:
            if not self.click_through:
                return HTCAPTION  # 预览模式：整个窗口可拖动
            return HTCLIENT
        if msg == WM_ERASEBKGND:
            return 1
        if msg == WM_PAINT:
            self._on_paint(hwnd)
            return 0
        if msg == WM_CLOSE:
            user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _on_paint(self, hwnd):
        ps = PAINTSTRUCT()
        hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
        try:
            r = wt.RECT()
            user32.GetClientRect(hwnd, ctypes.byref(r))
            # 背景
            brush = gdi32.CreateSolidBrush(self.bg)
            user32.FillRect(hdc, ctypes.byref(r), brush)
            gdi32.DeleteObject(brush)
            # 文本
            if self._font:
                gdi32.SelectObject(hdc, self._font)
            gdi32.SetTextColor(hdc, self.fg)
            gdi32.SetBkMode(hdc, 1)  # TRANSPARENT
            user32.DrawTextW(
                hdc, self._text, -1, ctypes.byref(r),
                0x0124,  # DT_CENTER | DT_VCENTER | DT_NOCLIP
            )
        finally:
            user32.EndPaint(hwnd, ctypes.byref(ps))

    def _update_text(self):
        t = self.clock.epoch()
        wall = time.strftime("%H:%M:%S", time.localtime(t))
        ms = int((t % 1.0) * 1000)
        text = f"{wall}.{ms:03d}"
        if self.target_epoch is not None:
            rem = self.target_epoch - t
            if rem >= 0:
                rs = int(rem)
                rms = int((rem % 1.0) * 1000)
                text += f"\n剩余 {rs // 60:02d}:{rs % 60:02d}.{rms:03d}"
            else:
                text += "\n已到点"
        self._text = text

    # ---------------- 生命周期 ----------------
    def show(self) -> None:
        self._register_class()
        x, y, w2, h2 = self._rect
        style = WS_POPUP
        ex = WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_LAYERED | WS_EX_NOACTIVATE
        if self.click_through:
            ex |= WS_EX_TRANSPARENT
        hwnd = user32.CreateWindowExW(
            ex, "CardPointClockWnd", "CardPointClock",
            style, x, y, w2 - x, h2 - y, None, None,
            kernel32.GetModuleHandleW(None), None,
        )
        if not hwnd:
            raise RuntimeError("创建时钟浮层窗口失败")
        self._hwnd = hwnd
        user32.SetLayeredWindowAttributes(hwnd, 0, self.opacity, LWA_ALPHA)
        self._font = _create_font(self.font_size)
        user32.ShowWindow(hwnd, 5)  # SW_SHOW
        self._running = True
        LOG.info("时钟浮层已显示: rect=(%d,%d,%d,%d) 穿透=%s", x, y, w2, h2, self.click_through)

    def hide(self) -> None:
        self._running = False
        if self._hwnd:
            user32.DestroyWindow(self._hwnd)
            self._hwnd = None

    def run(self, duration: Optional[float] = None) -> None:
        """消息循环 + 定时重绘。duration=None 时运行直到 stop()/窗口关闭。"""
        if self._hwnd is None:
            self.show()
        t_end = time.monotonic() + duration if duration else None
        last_report = 0.0
        while self._running and self._hwnd:
            # 处理消息队列
            msg = wt.MSG()
            while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):  # PM_REMOVE
                if msg.message == 0x0012:  # WM_QUIT
                    self._running = False
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
            if not self._running:
                break
            # 更新文本并重绘（按帧率节流）
            now = time.monotonic()
            if now - self._last_redraw >= self._redraw_interval:
                self._update_text()
                user32.InvalidateRect(self._hwnd, None, False)
                self._last_redraw = now
            # 预览模式：定期打印当前矩形
            if not self.click_through and now - last_report > 2.0:
                r = wt.RECT()
                user32.GetWindowRect(self._hwnd, ctypes.byref(r))
                LOG.info("时钟窗口当前位置（写入配置）: [%d, %d, %d, %d] 尺寸 %dx%d",
                         r.left, r.top, r.right, r.bottom, r.right - r.left, r.bottom - r.top)
                last_report = now
            if t_end and now >= t_end:
                break
            time.sleep(0.001)
        self.hide()

    @property
    def rect(self):
        if self._hwnd:
            r = wt.RECT()
            user32.GetWindowRect(self._hwnd, ctypes.byref(r))
            return (r.left, r.top, r.right, r.bottom)
        return self._rect


def self_test(clock) -> None:
    """显示 3 秒时钟浮层，验证可创建、可截图、OCR 可读。"""
    LOG.info("时钟浮层自测：显示 3 秒…")
    w = ClockWindow(clock, x=200, y=200, width=640, height=220, font_size=80)
    w.show()
    import threading

    def _close():
        time.sleep(3.0)
        w.hide()

    threading.Thread(target=_close, daemon=True).start()
    w.run()
    LOG.info("时钟浮层自测结束")
