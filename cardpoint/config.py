# -*- coding: utf-8 -*-
"""配置加载/保存。首次运行生成 config.json（复制自示例配置）。"""
import json
import os
from typing import Dict

from .util import LOG

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DEFAULT_CONFIG: Dict = {
    "message": {
        "text": "新年快乐！",
        "recipient": "文件传输助手",
        "target_time": "00:00:00.000",
        "mode": "timer",           # timer | ocr_clock
        "lead_ms": 0,              # 0=自动（校准 + 配置估算）
        "auto_calibrate": False,   # 发送前自动校准本机链路（推荐首次使用开启）
    },
    "wechat": {
        "search_timeout_s": 8,
        "input_retries": 3,
    },
    "timing": {
        "ntp_servers": [
            "ntp.aliyun.com",
            "ntp.tencent.com",
            "cn.pool.ntp.org",
            "time.windows.com",
        ],
        "ntp_timeout_s": 3,
        "local_link_ms": 80,          # 本机链路默认值；用 calibrate 命令实测后覆盖
        "delivery_margin_ms": 120,    # 服务器腿 + 对方设备投递，需按实测调
        "jitter_buffer_ms": 30,       # 网络抖动缓冲
        "lead_override_ms": 0,        # 直接覆盖 lead（实测调优后最准）
        "prep_ms": 10000,             # 快到点才开始整套动作（搜索+输入+粘贴）的提前量
        "paste_lead_extra_s": 5,      # 兼容旧字段（粘贴提前量，已由 prep_ms 取代）
        "clock_region": [100, 100, 820, 320],  # OCR 时钟浮层区域 [x,y,x2,y2]
        "clock_font_size": 96,
        "clock_opacity": 255,
    },
    "ocr": {
        "backend": "auto",           # auto | winrt | tesseract
        "language": "zh-Hans",
        "tesseract_exe": "",
    },
    "log": {
        "level": "INFO",
        "file": "cardpoint.log",
    },
}


def config_path() -> str:
    return os.path.join(BASE_DIR, "config.json")


def example_path() -> str:
    return os.path.join(BASE_DIR, "config.example.json")


def load_config() -> Dict:
    """加载 config.json；不存在则从示例创建。返回合并默认值后的配置。"""
    path = config_path()
    if not os.path.exists(path):
        if not os.path.exists(example_path()):
            with open(example_path(), "w", encoding="utf-8") as f:
                json.dump(DEFAULT_CONFIG, f, ensure_ascii=False, indent=2)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(DEFAULT_CONFIG, f, ensure_ascii=False, indent=2)
        LOG.info("已生成 %s（首次运行），请按需修改后再次运行", path)
    with open(path, "r", encoding="utf-8") as f:
        user = json.load(f)
    return _deep_merge(DEFAULT_CONFIG, user)


def save_config(cfg: Dict) -> None:
    with open(config_path(), "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def _deep_merge(base: Dict, override: Dict) -> Dict:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out
