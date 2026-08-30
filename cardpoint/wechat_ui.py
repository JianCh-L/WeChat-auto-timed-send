# -*- coding: utf-8 -*-
"""微信 UI 交互 —— 纯键盘流程（对照成熟方案 ChatAI-流萤，零鼠标点击）。

发送链路：激活微信 -> Ctrl+F 搜索 -> 逐字输入名字 -> Enter 进聊天
          -> 剪贴板粘贴 -> Enter 发送（卡点时刻）。

所有操作均为系统级键盘事件（SendInput），无 hook、无注入、
无鼠标点击（避免点错/冲突）。
"""
import time
from typing import List, Optional, Tuple

from . import ocr as ocr_mod
from . import window as win
from .util import LOG


class WeChatUI:
    def __init__(self, cfg, ocr, clock) -> None:
        self.cfg = cfg
        self.ocr = ocr
        self.clock = clock
        self.hwnd: Optional[int] = None
        self._win_rect: Optional[Tuple[int, int, int, int]] = None

    # ------------------------------------------------------------------
    # 窗口
    # ------------------------------------------------------------------
    def ensure_window(self) -> None:
        hwnd = win.find_window_by_process()
        if hwnd is None:
            raise RuntimeError("未找到微信主窗口，请先登录微信（WeChat.exe / Weixin.exe）")
        self.hwnd = hwnd
        self._win_rect = win.get_window_rect(hwnd)
        if not win.activate_window(hwnd):
            LOG.warning("微信窗口无法获得前台焦点，后续按键可能无效；请检查是否有全屏/弹窗遮挡")
        time.sleep(0.3)

    @property
    def win_rect(self):
        if self._win_rect is None:
            self._win_rect = win.get_window_rect(self.hwnd)
        return self._win_rect

    def refresh_rect(self) -> None:
        self._win_rect = win.get_window_rect(self.hwnd)

    # ------------------------------------------------------------------
    # OCR 辅助
    # ------------------------------------------------------------------
    def _ocr_region(self, bbox) -> Tuple[List[ocr_mod.Line], float]:
        """截取区域并 OCR，返回 (lines, 截图时刻 perf)。"""
        img, perf = win.grab_region(bbox)
        lines = self.ocr.recognize(img)
        return lines, perf

    # ------------------------------------------------------------------
    # 打开聊天（纯键盘：Ctrl+F 搜索 -> 输入 -> Enter）
    # ------------------------------------------------------------------
    def open_chat(self, name: str, timeout: float = 8.0) -> bool:
        """通过搜索打开聊天（与 ChatAI-流萤 完全一致，全程键盘）：

          Ctrl+F 打开搜索框 -> Ctrl+A 清空 -> 逐字输入名字
          -> Enter 回车进入聊天
          -> 防御：误开「搜一搜」网页则关闭并中止
          -> 若出现独立聊天窗口则切换目标（合并窗口模式沿用主窗口）
        """
        from . import inputer

        # 0) 激活微信主窗口（多轮重试，确保拿到前台焦点）
        main_hwnd = win.find_window_by_process()
        if main_hwnd is None:
            raise RuntimeError("未找到微信主窗口，请先登录微信")
        self.hwnd = main_hwnd
        self.refresh_rect()
        if not win.activate_window(main_hwnd):
            LOG.warning("微信主窗口无法获得前台焦点，搜索可能无效")
        time.sleep(0.4)

        # 1) Ctrl+F 打开搜索框 + 清空旧内容
        inputer.hotkey(inputer.VK_CONTROL, ord("F"))
        time.sleep(0.6)
        inputer.hotkey(inputer.VK_CONTROL, ord("A"))
        time.sleep(0.15)

        # 2) 逐字输入目标名
        inputer.type_text(name, interval=0.06)
        time.sleep(1.0)

        # 3) Enter 进入聊天
        inputer.press_enter()
        time.sleep(1.0)

        # 4) 防御：误开了「搜一搜」网页则关闭并中止
        if self._close_stray_web_window(name):
            return False

        # 5) 独立聊天窗口模式：切换到标题匹配的聊天窗口
        chat_hwnd = win.find_window_by_title(name, exclude_hwnd=main_hwnd)
        if chat_hwnd is not None:
            LOG.debug("检测到独立聊天窗口「%s」hwnd=%d，切换到该窗口", name, chat_hwnd)
            self.hwnd = chat_hwnd
            if not win.activate_window(chat_hwnd):
                LOG.warning("聊天窗口无法获得前台焦点")
            time.sleep(0.3)
        else:
            LOG.debug("合并窗口模式：聊天显示在主窗口内，沿用主窗口")
        self.refresh_rect()
        return True

    # ------------------------------------------------------------------
    # 粘贴（剪贴板 + Ctrl+V 一次，信任流程，与 ChatAI-流萤 一致）
    # ------------------------------------------------------------------
    def paste_into_input(self, text: str, verify_prefix: Optional[str] = None,
                         timeout: float = 8.0) -> bool:
        """粘贴文本到输入框（一次粘贴，不校验不重试）。

        进入聊天后焦点自动落在输入框，剪贴板 + Ctrl+V 即可；
        像 ChatAI-流萤 一样信任流程，避免重复粘贴/校验误判。
        """
        from . import inputer

        inputer.set_clipboard(text)
        time.sleep(0.2)
        inputer.ctrl_v()
        time.sleep(0.5)  # 等粘贴完成
        return True

    # ------------------------------------------------------------------
    # 气泡校验（发送后确认，仅用于报告/校准测量）
    # ------------------------------------------------------------------
    def wait_bubble(self, marker: str, timeout: float = 10.0,
                    poll: float = 0.12) -> Tuple[bool, float]:
        """轮询 OCR 直到聊天区出现包含 marker 的消息气泡。

        返回 (是否出现, 气泡出现帧的截图时刻 perf)。匹配策略：
        优先整段 marker，再依次尝试 marker 中的字母数字片段
        （OCR 对中文的误读率高于字母数字）。
        """
        import re

        candidates = [marker, marker[:4], marker[:2]]
        candidates += re.findall(r"[A-Za-z0-9]{4,}", marker)
        candidates = list(dict.fromkeys([c for c in candidates if c]))  # 去重保序
        l, t, r, b = self.win_rect
        iy0 = b - int((b - t) * 0.35)
        chat_bbox = (l, t + 45, r, iy0 - 5)
        deadline = time.time() + timeout
        while time.time() < deadline:
            lines, perf = self._ocr_region(chat_bbox)
            for cand in candidates:
                if ocr_mod.find_text(lines, cand):
                    return True, perf
            time.sleep(poll)
        return False, 0.0

    # ------------------------------------------------------------------
    # 防御：误开「搜一搜」网页
    # ------------------------------------------------------------------
    def _close_stray_web_window(self, name: str) -> bool:
        """检查是否误开了「搜一搜」网页/浏览器窗口，是则关闭并返回 True。"""
        fg = win.user32.GetForegroundWindow()
        title, proc = win.get_window_info(fg)
        if not title:
            return False
        if name and name in title:
            return False  # 标题就是目标聊天名，正常
        stray = (
            "搜一搜" in title
            or ("搜索" in title and "browser" in proc)
            or proc in ("chrome.exe", "msedge.exe", "firefox.exe", "qqbrowser.exe", "360se.exe")
            or "weixin.qq.com" in title
        )
        if stray:
            LOG.error("误开了「搜一搜」/网页窗口（标题=%r 进程=%s），正在关闭并中止", title, proc)
            win.user32.PostMessageW(fg, 0x0010, 0, 0)  # WM_CLOSE
            time.sleep(0.5)
            return True
        return False
