# -*- coding: utf-8 -*-
"""延迟校准与提前量（lead）模型。

把「目标时刻 T 的接收」拆成可量化、可补偿的几段：
    T 接收 ≈ 触发时刻 + 输入开销 + 本机链路 + 服务器腿 + 投递余量 + 抖动缓冲
    触发时刻 = T - lead

各段含义与测量方式：
  input_overhead : 从「忙等到达目标 perf」到「回车事件注入完成」的开销，
                   由 press_enter_at 内部保证 < 1~2ms，直接取固定值。
  local_link     : 回车按下 → 自己窗口出现气泡。用唯一标记文本 + OCR 测量，
                   取多次试验的 min（min 最接近真实渲染延迟，OCR 轮询只会高估）。
  server_leg     : 消息离开本机 → 微信服务器接受 → 推送到对方设备的耗时。
                   发送方无法直接观测对方设备，只能：
                     a) 用配置 delivery_margin_ms 估计（默认 120ms）；
                     b) 用户实测调参：发一条测试消息让对方报到达时刻，
                        把误差写进 config 的 lead_override_ms。
  jitter_buffer  : 网络/服务器抖动预留，默认 30ms，防止「平均对、单次早到」。

最终 lead_ms = input_overhead + local_link(min) + delivery_margin + jitter_buffer，
可用 lead_override_ms 直接覆盖（用户实测调优后最准）。
"""
import time
from typing import Dict, Optional

from . import inputer
from .util import LOG, fmt_ms


class LeadModel:
    def __init__(self, cfg, ui, clock) -> None:
        self.cfg = cfg
        self.ui = ui
        self.clock = clock
        self.local_link_ms: Optional[float] = None
        self.local_link_samples: list = []
        self.measured_enter_overhead_ms: Optional[float] = None

    # ------------------------------------------------------------------
    def calibrate_local(self, chat: str = "文件传输助手", n: int = 5) -> Dict:
        """在指定聊天（默认文件传输助手）里发 n 条带标记的测试消息，
        测量「回车 → 气泡出现」延迟。返回统计字典。"""
        if not self.ui.open_chat(chat):
            raise RuntimeError(f"无法打开「{chat}」，请确认其存在于微信（最近聊天或通讯录）")

        samples: list = []
        overheads: list = []
        dropped = 0
        paste_fail = 0
        send_mode: Optional[str] = None  # None=未知，'enter' / 'ctrl_enter'
        for i in range(n):
            marker = f"cpcal{int(time.time() * 1000) % 100000}{i}"
            # 粘贴并等待出现（粘贴本身耗时可忽略，重点是回车时刻）
            if not self.ui.paste_into_input(marker, verify_prefix="cpcal"):
                paste_fail += 1
                LOG.error("第 %d 次校准：粘贴校验失败，跳过", i + 1)
                if paste_fail >= 2:
                    raise RuntimeError(
                        "连续 %d 次粘贴校验失败：聊天可能未打开或窗口异常。"
                        "请确认微信界面正常、聊天窗口已打开后重试" % paste_fail
                    )
                continue
            # 忙等一小段随机时间后按发送键，让样本独立
            target_perf = time.perf_counter() + 0.05 + 0.02 * (i % 3)
            if send_mode is None:
                # 首次：探测发送模式（Enter 或 Ctrl+Enter）
                send_mode = self._probe_send_mode(marker, target_perf)
                if send_mode is None:
                    raise RuntimeError(
                        "发送模式探测失败：Enter 与 Ctrl+Enter 均未发出消息。"
                        "可能聊天未打开或微信窗口异常，请确认微信界面正常后重试"
                    )
                LOG.info("检测到微信发送模式: %s", send_mode)
            if send_mode == "ctrl_enter":
                enter_done = inputer.press_ctrl_enter_at(target_perf)
            else:
                enter_done = inputer.press_enter_at(target_perf)
            overheads.append((enter_done - target_perf) * 1000.0)
            found, bubble_perf = self.ui.wait_bubble(marker, timeout=8.0)
            if found:
                link_ms = (bubble_perf - target_perf) * 1000.0
                if link_ms > 800.0:
                    # 异常样本：正常链路 30~80ms，>800ms 说明窗口状态异常/校验误判
                    dropped += 1
                    LOG.warning("校准[%d/%d]: 剔除异常样本 %.1fms（窗口状态异常？）",
                                i + 1, n, link_ms)
                    continue
                samples.append(link_ms)
                LOG.info("校准[%d/%d]: 回车→气泡 %.1fms (输入开销 %.2fms)",
                         i + 1, n, link_ms, overheads[-1])
            else:
                LOG.warning("校准[%d/%d]: 未检测到气泡（OCR 漏读？），跳过", i + 1, n)
            time.sleep(0.8)  # 等气泡渲染稳定，避免遮挡后续

        # 发送模式固化到配置（供正式发送使用）
        if send_mode:
            wc = self.cfg.setdefault("wechat", {})
            if wc.get("send_mode") != send_mode:
                wc["send_mode"] = send_mode
                from . import config as cfg_mod

                cfg_mod.save_config(self.cfg)
                LOG.info("已将发送模式 %s 写入 config.json（wechat.send_mode）", send_mode)

        if not samples:
            raise RuntimeError("校准失败：没有有效样本。请检查 OCR 是否工作、微信窗口是否在最前")

        samples.sort()
        mean = sum(samples) / len(samples)
        p95 = samples[min(len(samples) - 1, int(len(samples) * 0.95))]
        jitter = p95 - samples[0]
        self.local_link_ms = samples[0]
        self.local_link_samples = samples
        if overheads:
            self.measured_enter_overhead_ms = max(overheads)
        LOG.info(
            "本机链路延迟统计（%d 次，剔除异常 %d 次）：min=%.1fms mean=%.1fms p95=%.1fms 抖动=%.1fms",
            len(samples), dropped, samples[0], mean, p95, jitter,
        )
        return {
            "n": len(samples),
            "min_ms": samples[0],
            "mean_ms": mean,
            "p95_ms": p95,
            "jitter_ms": jitter,
            "enter_overhead_ms": self.measured_enter_overhead_ms,
        }

    # ------------------------------------------------------------------
    def _probe_send_mode(self, marker: str, target_perf: float,
                         timeout: float = 3.0) -> Optional[str]:
        """探测微信发送模式：先试 Enter，气泡未出现则试 Ctrl+Enter。

        返回 'enter' / 'ctrl_enter' / None（都失败）。
        """
        enter_done = inputer.press_enter_at(target_perf)
        found, _ = self.ui.wait_bubble(marker, timeout=timeout)
        if found:
            return "enter"
        # Enter 未发出（可能是 Ctrl+Enter 发送模式），试 Ctrl+Enter
        LOG.info("Enter 未发出消息，尝试 Ctrl+Enter…")
        inputer.press_ctrl_enter_at(time.perf_counter() + 0.1)
        found, _ = self.ui.wait_bubble(marker, timeout=timeout)
        if found:
            return "ctrl_enter"
        return None

    # ------------------------------------------------------------------
    def lead_ms(self, delivery_margin_ms: Optional[int] = None) -> Dict:
        """计算推荐提前量，返回明细。"""
        t = self.cfg.get("timing", {})
        input_overhead = self.measured_enter_overhead_ms or t.get("input_overhead_ms", 1.0)
        local_link = self.local_link_ms if self.local_link_ms is not None else t.get("local_link_ms", 80.0)
        margin = delivery_margin_ms if delivery_margin_ms is not None else t.get("delivery_margin_ms", 120)
        jitter = t.get("jitter_buffer_ms", 30)
        override = t.get("lead_override_ms", 0)
        base = input_overhead + local_link + margin + jitter
        lead = override if override > 0 else base
        return {
            "input_overhead_ms": input_overhead,
            "local_link_ms": local_link,
            "delivery_margin_ms": margin,
            "jitter_buffer_ms": jitter,
            "lead_override_ms": override,
            "lead_ms": lead,
        }

    # ------------------------------------------------------------------
    def dry_run_lead(self) -> None:
        """打印 lead 明细（供 --calibrate 之后的 send 参考）。"""
        d = self.lead_ms()
        LOG.info("提前量模型：输入开销 %.1fms + 本机链路 %.1fms + 服务器/投递 %.1fms + 抖动缓冲 %.1fms => lead=%.1fms",
                 d["input_overhead_ms"], d["local_link_ms"], d["delivery_margin_ms"],
                 d["jitter_buffer_ms"], d["lead_ms"])
        LOG.info("含义：在 T - %.1fms 处按回车，对方预计在 T 前后 ±(网络抖动) 收到。", d["lead_ms"])
