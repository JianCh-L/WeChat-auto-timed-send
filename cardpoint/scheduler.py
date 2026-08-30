# -*- coding: utf-8 -*-
"""卡点调度器：把「目标时刻 T 发送」变成「T - lead 处按下回车」。

两种卡点模式：
  timer      —— 纯高精度定时器（NTP 对时 + QPC 忙等），触发精度 ±(0.1~1)ms。
                推荐：精度最高。
  ocr_clock  —— OCR 读屏上数字时钟（本工具提供的穿透浮层 / 任意大号时钟），
                用最近两次 OCR 采样预测目标时刻，再进入忙等。
                触发精度 ±(30~80)ms，适合「想用 OCR 参与卡点」或外接时钟源的场景。

发送前流程（都提前做，绝不影响热路径）：
  1. NTP 对时；2. 打开目标聊天；3. 提前粘贴消息并用 OCR 校验；
  4. 计算 lead；5. 热路径忙等按回车；6. OCR 校验气泡并出报告。
"""
import datetime
import statistics
import time
from typing import Dict, List, Optional, Tuple

from . import inputer, ocr as ocr_mod, window as win
from .clock import Clock
from .clockwindow import ClockWindow
from .latency import LeadModel
from .util import LOG, fmt_epoch, fmt_hms, parse_hhmmss_ms
from .wechat_ui import WeChatUI


# ---------------------------------------------------------------------------
# 目标时刻解析
# ---------------------------------------------------------------------------


def parse_target(spec: str, clock: Clock, now_epoch: Optional[float] = None) -> float:
    """把目标时刻字符串解析为 epoch 秒。

    支持格式：
      "2026-01-01 00:00:00"     绝对时刻
      "2026-01-01 00:00:00.000" 带毫秒
      "00:00:00" / "00:00:00.000" 今天的该时刻（已过则明天）
      "now+10" / "now+10.5"      相对当前（秒）
    """
    spec = spec.strip()
    now = now_epoch if now_epoch is not None else clock.epoch()
    if spec.lower().startswith("now+"):
        return now + float(spec[4:])
    # 绝对时刻
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.datetime.strptime(spec, fmt).timestamp()
        except ValueError:
            continue
    # 时分秒（今天/明天）
    for fmt in ("%H:%M:%S.%f", "%H:%M:%S"):
        try:
            dt = datetime.datetime.strptime(spec, fmt)
        except ValueError:
            continue
        base = datetime.datetime.fromtimestamp(now)
        cand = base.replace(hour=dt.hour, minute=dt.minute, second=dt.second,
                            microsecond=dt.microsecond)
        ts = cand.timestamp()
        if ts <= now:
            ts += 86400.0
        return ts
    raise ValueError(f"无法解析目标时刻: {spec!r}")


# ---------------------------------------------------------------------------
# OCR 时钟观察器（预测下一次目标到达）
# ---------------------------------------------------------------------------


class OcrClockWatcher:
    def __init__(self, clock: Clock, ocr, region: Tuple[int, int, int, int]) -> None:
        self.clock = clock
        self.ocr = ocr
        self.region = region
        self.samples: List[Tuple[float, float]] = []  # (value_epoch, capture_perf)

    def _normalize(self, value_epoch: float, target_epoch: float) -> float:
        """把当日时间值对齐到目标附近（处理跨午夜）。"""
        while value_epoch - target_epoch > 43200.0:
            value_epoch -= 86400.0
        while target_epoch - value_epoch > 43200.0:
            value_epoch += 86400.0
        return value_epoch

    def _parse_sample(self, lines) -> Optional[float]:
        for ln in lines:
            v = parse_hhmmss_ms(ln.text)
            if v is not None:
                return v
        return None

    def predict_trigger_perf(self, target_epoch: float, lead_sec: float,
                             max_early_sec: float = 10.0,
                             stop_remaining: float = 0.25) -> Optional[float]:
        """轮询 OCR 时钟，预测「target - lead」对应的 perf，然后返回。

        返回触发 perf；在 lead 时间前无法获得足够采样时返回 None。
        """
        self.samples.clear()
        t_begin = time.monotonic()
        while True:
            img, cap_perf = win.grab_region(self.region)
            lines = self.ocr.recognize(img)
            v = self._parse_sample(lines)
            if v is not None:
                value_epoch = self._normalize(v, target_epoch)
                self.samples.append((value_epoch, cap_perf))
                # 显示滞后 L = 显示值 - 截图时刻的真实时间（恒定 ≈ 0~1 帧）
                lag = value_epoch - self.clock.epoch_at_perf(cap_perf)
                n = len(self.samples)
                if n >= 3 and abs(lag) < 0.5:
                    lags = [s[0] - self.clock.epoch_at_perf(s[1]) for s in self.samples[-4:]]
                    lag_f = statistics.median(lags)
                    v_last, p_last = self.samples[-1]
                    remaining = target_epoch - self.clock.epoch()
                    if remaining <= stop_remaining + lead_sec + 0.05:
                        # 预测：从最后一帧按显示值 + 滞后补偿，减去 lead
                        pred_perf = p_last + (target_epoch - v_last) - lag_f - lead_sec
                        LOG.debug(
                            "OCR 时钟预测: 采样=%d 显示滞后=%.1fms 目标剩余=%.1fms 触发提前=%.1fms",
                            n, lag_f * 1000.0, remaining * 1000.0, lead_sec * 1000.0,
                        )
                        return pred_perf
                if time.monotonic() - t_begin > max_early_sec + 60:
                    break
            time.sleep(0.06)
        return None


# ---------------------------------------------------------------------------
# 调度器
# ---------------------------------------------------------------------------


class Scheduler:
    def __init__(self, cfg: Dict) -> None:
        self.cfg = cfg
        self.clock = Clock()
        self.ocr = None
        self.ui = None
        self.lead_model = None

    def setup(self) -> None:
        from .ocr import create_ocr

        ocr_cfg = self.cfg.get("ocr", {})
        self.ocr = create_ocr(backend=ocr_cfg.get("backend", "auto"),
                              tesseract_exe=ocr_cfg.get("tesseract_exe"))
        self.ui = WeChatUI(self.cfg, self.ocr, self.clock)
        self.lead_model = LeadModel(self.cfg, self.ui, self.clock)

    # ------------------------------------------------------------------
    def send(self, chat: str, text: str, target_epoch: float,
             mode: str = "timer", lead_ms: Optional[float] = None,
             calibrate: bool = False, no_paste: bool = False,
             clock_region: Optional[Tuple[int, int, int, int]] = None,
             verbose_clock: bool = False) -> Dict:
        """执行一次卡点发送，返回报告 dict。"""
        if mode not in ("timer", "ocr_clock"):
            raise ValueError(f"未知模式: {mode}")
        tim_cfg = self.cfg.get("timing", {})
        report: Dict = {"mode": mode, "target_epoch": target_epoch}

        # ---- 1. 对时 ----
        if not self.clock.synced:
            self.clock.sync(servers=tim_cfg.get("ntp_servers"),
                            timeout=tim_cfg.get("ntp_timeout_s", 3.0))
        report["ntp_offset_ms"] = self.clock.offset_ms
        report["ntp_rtt_ms"] = self.clock.rtt_ms

        # ---- 2. 提前量 ----
        if lead_ms is None:
            if calibrate or tim_cfg.get("auto_calibrate", False):
                stats = self.lead_model.calibrate_local(n=int(tim_cfg.get("calibrate_count", 5)))
                report["calibration"] = stats
            if self.lead_model.local_link_ms is None and tim_cfg.get("local_link_ms") is None:
                LOG.warning("未做延迟校准且配置里没有 local_link_ms，用默认 80ms 估算")
            lead = self.lead_model.lead_ms()
        else:
            lead = {"lead_ms": lead_ms}
        lead_sec = lead["lead_ms"] / 1000.0
        report["lead"] = lead
        LOG.info("目标时刻: %s  lead=%.1fms → 计划触发: %s",
                 fmt_epoch(target_epoch), lead["lead_ms"],
                 fmt_hms(target_epoch - lead_sec))

        # ---- 3. 窗口与聊天：提前完成操作（不等到点才做） ----
        self.ui.ensure_window()
        if not self.ui.open_chat(chat):
            raise RuntimeError(f"无法打开聊天「{chat}」，已中止（避免发错）")

        # ---- 4. 粘贴消息：提前粘贴，留充足余量，到点只按回车 ----
        if not no_paste:
            paste_extra = tim_cfg.get("prep_ms", 10000) / 1000.0  # 粘贴提前量（默认10s）
            paste_deadline_epoch = target_epoch - lead_sec - paste_extra
            wait_paste = paste_deadline_epoch - self.clock.epoch()
            if wait_paste > 0:
                LOG.info("%.1fs 后粘贴消息到输入框（提前准备，到点只按回车）…", wait_paste)
                time.sleep(wait_paste)
            ok = self.ui.paste_into_input(text, timeout=8.0)
            if not ok:
                raise RuntimeError("消息粘贴失败，已中止（避免发送空/错内容）")
            LOG.info("消息已就位（输入框），等待卡点触发…")
        else:
            LOG.warning("no_paste=True：假定消息已在输入框，直接卡点发送")

        # ---- 5. 热路径 ----
        enter_epoch_planned = target_epoch - lead_sec
        send_mode = self.cfg.get("wechat", {}).get("send_mode", "enter")
        if send_mode == "ctrl_enter":
            press_fn = inputer.press_ctrl_enter_at
            key_name = "Ctrl+Enter"
        else:
            press_fn = inputer.press_enter_at
            key_name = "Enter"
        if mode == "timer":
            LOG.info("热路径：忙等至 %s 按 %s（±1ms）…", fmt_hms(enter_epoch_planned), key_name)
            self.clock.wait_until_epoch(enter_epoch_planned, horizon=0.03)
            t_done = press_fn(self.clock.perf_at_epoch(enter_epoch_planned))
        else:
            if clock_region is None:
                clock_region = self._resolve_clock_region(verbose_clock)
            watcher = OcrClockWatcher(self.clock, self.ocr, clock_region)
            pred_perf = watcher.predict_trigger_perf(target_epoch, lead_sec)
            if pred_perf is None:
                raise RuntimeError("OCR 时钟模式未能完成预测（区域里没读到时间？），已中止")
            t_done = press_fn(pred_perf)

        enter_epoch = self.clock.epoch_at_perf(t_done)
        enter_err_ms = (enter_epoch - enter_epoch_planned) * 1000.0
        report["enter_epoch"] = enter_epoch
        report["enter_error_ms"] = enter_err_ms
        LOG.info("回车按下: %s  相对计划 %+.1fms", fmt_hms(enter_epoch), enter_err_ms)

        # ---- 6. 发送后校验 ----
        marker = text[:8] if text else ""
        found, bubble_perf = self.ui.wait_bubble(marker or " ", timeout=8.0)
        if found:
            local_link_ms = (bubble_perf - t_done) * 1000.0
            report["local_link_ms"] = local_link_ms
            est_arrival = enter_epoch + (local_link_ms + lead.get("delivery_margin_ms", 0)) / 1000.0
            report["est_recipient_arrival_epoch"] = est_arrival
            LOG.info("气泡已出现: 本机链路 %.1fms（OCR 轮询可能高估）", local_link_ms)
            LOG.info("预计对方收到时刻: %s（= 回车 + 本机链路 + 服务器/投递 %dms）",
                     fmt_hms(est_arrival), int(lead.get("delivery_margin_ms", 0)))
        else:
            LOG.warning("未检测到气泡（可能被遮挡或 OCR 漏读），请人工确认消息是否发出")
        return report

    def _resolve_clock_region(self, verbose: bool) -> Tuple[int, int, int, int]:
        tim = self.cfg.get("timing", {})
        reg = tim.get("clock_region")
        if reg:
            return tuple(reg)
        if verbose:
            raise RuntimeError(
                "未配置 clock_region。请先运行: python main.py clock --preview\n"
                "把控制台打印的 [x, y, x2, y2] 填入 config.json 的 timing.clock_region"
            )
        return None  # type: ignore


# ---------------------------------------------------------------------------
# OCR 时钟浮层预览
# ---------------------------------------------------------------------------


def run_clock_preview(cfg: Dict, target_spec: Optional[str], seconds: float = 30.0) -> None:
    clock = Clock()
    clock.sync()
    target_epoch = parse_target(target_spec, clock) if target_spec else None
    tim = cfg.get("timing", {})
    rect = tim.get("clock_region")
    if rect:
        x, y, x2, y2 = rect
    else:
        x, y, x2, y2 = 100, 100, 820, 320
    LOG.info("预览模式：窗口可拖动；控制台每 2 秒打印当前位置；Ctrl+C 结束并抄坐标进配置")
    w = ClockWindow(clock, x=x, y=y, width=x2 - x, height=y2 - y,
                    font_size=tim.get("clock_font_size", 96),
                    target_epoch=target_epoch, click_through=False)
    w.run(duration=seconds)
    r = w.rect
    LOG.info("最终窗口位置: [%d, %d, %d, %d] 尺寸 %dx%d", r[0], r[1], r[2], r[3], r[2] - r[0], r[3] - r[1])
