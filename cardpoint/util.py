# -*- coding: utf-8 -*-
"""通用工具：日志、性能计数、时间格式化。"""
import logging
import os
import sys
import time
from typing import Optional

# 日志风格：时间 + 相对程序启动毫秒，便于核对卡点链路
LOG = logging.getLogger("cardpoint")

_FMT = "%(asctime)s.%(msecs)03d | %(levelname)-5s | %(message)s"
_START_PERF = time.perf_counter()


def setup_logging(level: str = "INFO", log_file: Optional[str] = None) -> None:
    handlers: list = [logging.StreamHandler(sys.stdout)]
    if log_file:
        try:
            handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
        except OSError as e:  # 文件不可写时降级为仅控制台
            LOG.warning("无法写入日志文件 %s: %s", log_file, e)
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format=_FMT,
        datefmt="%H:%M:%S",
        handlers=handlers,
    )


def ms_since_start() -> float:
    """程序启动以来经过的毫秒数（单调），用于日志中对齐时序。"""
    return (time.perf_counter() - _START_PERF) * 1000.0


def fmt_ms(t_ms: float) -> str:
    return f"{t_ms:,.1f}ms"


def perf_to_epoch_approx() -> float:
    return time.time()


_FULLWIDTH_MAP = str.maketrans(
    {
        "：": ":", "；": ";", "，": ",", "。": ".", "．": ".", "·": ".",
        "？": "?", "！": "!", "（": "(", "）": ")", "｛": "{", "｝": "}",
        "－": "-", "﹣": "-", "—": "-", "　": " ", "％": "%", "＊": "*",
    }
)


def norm_text(s: str) -> str:
    """OCR 文本归一化：全角标点 -> 半角，去掉空白。

    Windows OCR 在中文语言下会把 ASCII 冒号/点识别成全角：/中点号，
    归一化后便于匹配与解析。
    """
    return s.translate(_FULLWIDTH_MAP).replace(" ", "").replace("\u3000", "")


def fmt_epoch(epoch: float) -> str:
    """epoch 秒 -> 'YYYY-MM-DD HH:MM:SS.mmm'（strftime 不支持 %f，用 datetime）。"""
    import datetime

    dt = datetime.datetime.fromtimestamp(epoch)
    return dt.strftime("%Y-%m-%d %H:%M:%S") + f".{dt.microsecond // 1000:03d}"


def fmt_hms(epoch: float) -> str:
    """epoch 秒 -> 'HH:MM:SS.mmm'。"""
    return fmt_epoch(epoch)[11:]


def parse_hhmmss_ms(text: str) -> Optional[float]:
    """把时钟文本解析为当日秒数（含毫秒）。

    容忍：全角/半角冒号、中点号/句点、数字间空格（Windows OCR 会把
    '23:59:58.742' 读成 '23 ： 59 ： 58 · 742'）。
    返回 None 表示无法解析。
    """
    import re

    t = norm_text(text)
    # 从行内提取 HH:MM:SS(.mmm)（容忍全角冒号、中点号、数字间空白）
    m = re.search(r"(\d{1,2})[:：]\s*(\d{1,2})[:：]\s*(\d{1,2})(?:[.·．]\s*(\d{1,3}))?", t)
    if not m:
        return None
    h, mi, s = int(m.group(1)), int(m.group(2)), int(m.group(3))
    ms = int((m.group(4) or "0").ljust(3, "0"))
    if h > 23 or mi > 59 or s > 59:
        return None
    return h * 3600.0 + mi * 60.0 + s + ms / 1000.0
