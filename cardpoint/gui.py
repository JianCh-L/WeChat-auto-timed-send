# -*- coding: utf-8 -*-
"""可视化界面（tkinter，零额外依赖）。

功能：
  - 实时显示延迟状态：NTP 偏移/RTT、本机链路、服务器腿估算、总 lead
  - 延迟曲线：最近 N 次 NTP RTT / 本机链路采样
  - 预设消息：内置 + 增删 + 一键填入
  - 设定接收者、消息、发送时间（日期 + HH:MM:SS.mmm + 快捷卡点按钮）
  - 卡点发送（后台线程，不卡界面）、校准、NTP 对时、网络 RTT 探测
  - 运行日志与发送报告实时滚动显示

启动：python main.py gui
"""
import datetime
import logging
import queue
import threading
import time
from typing import Dict, List, Optional

try:
    import tkinter as tk
    from tkinter import ttk, messagebox
except ImportError:  # pragma: no cover
    raise SystemExit("缺少 tkinter：请安装带 Tk 的 Python（官方安装包自带）")

from . import config as cfg_mod
from . import netprobe
from .util import LOG, fmt_epoch, fmt_hms

# 内置预设
BUILTIN_PRESETS = [
    "新年快乐！🎉",
    "生日快乐！🎂",
    "晚安，好梦🌙",
    "早安，今天也要开心☀",
    "记得按时吃饭哦",
    "测试消息（卡点发送）",
]

DEFAULT_WINDOW = "1000x720"
QUICK_OPTIONS = [
    ("现在+15秒", "now+15"),
    ("下一分钟整", "nextmin"),
    ("今天 23:59:59.500", "today2359"),
    ("明天 00:00:00", "tomorrow0000"),
]


class QueueLogHandler(logging.Handler):
    """把日志转发到 queue，供 GUI 线程消费。"""

    def __init__(self, q: queue.Queue) -> None:
        super().__init__()
        self.q = q

    def emit(self, record) -> None:
        try:
            self.q.put(self.format(record))
        except Exception:
            pass


class CardPointGUI:
    def __init__(self, cfg: Dict) -> None:
        self.cfg = cfg
        self.root = tk.Tk()
        self.root.title("微信定时卡点消息工具")
        self.root.geometry(DEFAULT_WINDOW)
        self.root.minsize(880, 620)

        self.msg_q: queue.Queue = queue.Queue()
        self.task_q: queue.Queue = queue.Queue()  # 线程回传的结果/日志
        self._install_log_handler()

        # 延迟采样（曲线用）
        self.ntp_rtt_samples: List[float] = []
        self.link_samples: List[float] = []
        self.probe_result: Optional[Dict] = None

        self._build_ui()
        self.root.after(100, self._poll)
        self.root.after(1200, self._task_probe)  # 启动后自动探测网络 RTT
        self._refresh_status()

    # ------------------------------------------------------------------
    def _install_log_handler(self) -> None:
        h = QueueLogHandler(self.msg_q)
        h.setFormatter(logging.Formatter(
            "%(asctime)s.%(msecs)03d | %(levelname)-5s | %(message)s",
            datefmt="%H:%M:%S"))
        logging.getLogger().addHandler(h)

    # ------------------------------------------------------------------
    # UI 构建
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        pad = {"padx": 8, "pady": 4}
        # 顶部说明
        top = tk.Frame(self.root)
        top.pack(fill=tk.X, **pad)
        tk.Label(top, text="微信定时卡点消息工具", font=("Microsoft YaHei UI", 14, "bold")).pack(side=tk.LEFT)
        tk.Label(top, text="无 hook · OCR + SendInput · 触发精度 ±1ms", fg="#666").pack(side=tk.LEFT, padx=12)

        body = tk.Frame(self.root)
        body.pack(fill=tk.BOTH, expand=True, **pad)

        # ---------- 左列：延迟状态 ----------
        left = tk.Frame(body)
        left.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        st = tk.LabelFrame(left, text=" 延迟状态 ", font=("Microsoft YaHei UI", 10, "bold"))
        st.pack(fill=tk.X, **pad)
        self.vars = {}
        for key, label in [
            ("ntp_offset", "NTP 时钟偏移"),
            ("ntp_rtt", "NTP 服务器 RTT"),
            ("local_link", "本机链路（回车→气泡）"),
            ("delivery", "服务器腿+投递（估算）"),
            ("lead", "总提前量 lead"),
        ]:
            row = tk.Frame(st)
            row.pack(fill=tk.X, padx=6, pady=2)
            tk.Label(row, text=f"{label}:", width=22, anchor="w").pack(side=tk.LEFT)
            v = tk.StringVar(value="--")
            self.vars[key] = v
            tk.Label(row, textvariable=v, fg="#0a0", anchor="w").pack(side=tk.LEFT)

        btns = tk.Frame(st)
        btns.pack(fill=tk.X, padx=6, pady=4)
        for txt, fn in [
            ("NTP 对时", self._task_ntp),
            ("校准本机链路", self._task_calibrate),
            ("探测网络 RTT", self._task_probe),
        ]:
            tk.Button(btns, text=txt, command=fn, width=14).pack(side=tk.LEFT, padx=3)

        # 曲线
        cvf = tk.LabelFrame(left, text=" 延迟曲线（最近采样） ", font=("Microsoft YaHei UI", 10, "bold"))
        cvf.pack(fill=tk.BOTH, expand=True, **pad)
        self.canvas = tk.Canvas(cvf, height=170, bg="#111")
        self.canvas.pack(fill=tk.BOTH, expand=True, padx=4, pady=4)

        # ---------- 右列：消息 + 时间（可滚动，防内容被截断） ----------
        right_wrap = tk.Frame(body, width=460)
        right_wrap.pack(side=tk.RIGHT, fill=tk.Y, padx=(4, 0))
        right_wrap.pack_propagate(False)
        right_canvas = tk.Canvas(right_wrap, width=460, highlightthickness=0, bg="#f0f0f0")
        right_sb = ttk.Scrollbar(right_wrap, orient="vertical", command=right_canvas.yview)
        right_canvas.configure(yscrollcommand=right_sb.set)
        right_sb.pack(side=tk.RIGHT, fill=tk.Y)
        right_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        right = tk.Frame(right_canvas, bg="#f0f0f0")
        right_id = right_canvas.create_window((0, 0), window=right, anchor="nw")
        right.bind("<Configure>",
                   lambda _e: right_canvas.configure(scrollregion=right_canvas.bbox("all")))
        right_canvas.bind("<Configure>",
                          lambda e: right_canvas.itemconfigure(right_id, width=e.width))

        def _on_wheel(e) -> None:
            # 仅当鼠标指针在右侧区域内时滚动（避免干扰左侧）
            x0 = right_wrap.winfo_rootx()
            if x0 <= e.x_root <= x0 + right_wrap.winfo_width():
                right_canvas.yview_scroll(int(-e.delta / 120), "units")

        right_canvas.bind_all("<MouseWheel>", _on_wheel)

        ms = tk.LabelFrame(right, text=" 预设消息 ", font=("Microsoft YaHei UI", 10, "bold"))
        ms.pack(fill=tk.X, **pad)
        presets = cfg_mod.load_config().get("presets") or BUILTIN_PRESETS
        self.preset_list = tk.Listbox(ms, height=5, exportselection=False)
        self.preset_list.pack(fill=tk.X, padx=6, pady=4)
        for p in presets:
            self.preset_list.insert(tk.END, p)
        pb = tk.Frame(ms)
        pb.pack(fill=tk.X, padx=6, pady=2)
        tk.Button(pb, text="填入消息", command=self._use_preset, width=10).pack(side=tk.LEFT, padx=2)
        tk.Button(pb, text="添加预设", command=self._add_preset, width=10).pack(side=tk.LEFT, padx=2)
        tk.Button(pb, text="删除预设", command=self._del_preset, width=10).pack(side=tk.LEFT, padx=2)

        mt = tk.LabelFrame(right, text=" 消息设置 ", font=("Microsoft YaHei UI", 10, "bold"))
        mt.pack(fill=tk.X, **pad)
        r1 = tk.Frame(mt); r1.pack(fill=tk.X, padx=6, pady=3)
        tk.Label(r1, text="接收者:", width=8).pack(side=tk.LEFT)
        self.var_recipient = tk.StringVar(value=self.cfg.get("message", {}).get("recipient", ""))
        tk.Entry(r1, textvariable=self.var_recipient).pack(side=tk.LEFT, fill=tk.X, expand=True)
        r2 = tk.Frame(mt); r2.pack(fill=tk.X, padx=6, pady=3)
        tk.Label(r2, text="消息内容:", width=8).pack(side=tk.LEFT, anchor="n")
        self.var_text = tk.StringVar(value=self.cfg.get("message", {}).get("text", ""))
        self.txt = tk.Text(r2, height=4)
        self.txt.insert("1.0", self.var_text.get())
        self.txt.pack(side=tk.LEFT, fill=tk.X, expand=True)

        tt = tk.LabelFrame(right, text=" 发送时间（下拉选择） ", font=("Microsoft YaHei UI", 10, "bold"))
        tt.pack(fill=tk.X, **pad)

        # 日期：日历弹窗选择，也可手动输入任意日期
        r3 = tk.Frame(tt); r3.pack(fill=tk.X, padx=6, pady=3)
        tk.Label(r3, text="日期:").pack(side=tk.LEFT)
        self.var_date = tk.StringVar(value=datetime.date.today().strftime("%Y-%m-%d"))
        tk.Entry(r3, textvariable=self.var_date, width=12).pack(side=tk.LEFT, padx=4)
        tk.Button(r3, text="📅 日历", command=self._pick_date).pack(side=tk.LEFT)

        # 时:分:秒.毫秒
        r3b = tk.Frame(tt); r3b.pack(fill=tk.X, padx=6, pady=3)
        tk.Label(r3b, text="时间:").pack(side=tk.LEFT)
        self.var_hour = tk.StringVar(value="00")
        self.var_min = tk.StringVar(value="00")
        self.var_sec = tk.StringVar(value="00")
        self.var_ms = tk.StringVar(value="000")
        ttk.Combobox(r3b, textvariable=self.var_hour, values=[f"{i:02d}" for i in range(24)],
                     width=4, state="readonly").pack(side=tk.LEFT, padx=2)
        tk.Label(r3b, text="时").pack(side=tk.LEFT)
        ttk.Combobox(r3b, textvariable=self.var_min, values=[f"{i:02d}" for i in range(60)],
                     width=4, state="readonly").pack(side=tk.LEFT, padx=2)
        tk.Label(r3b, text="分").pack(side=tk.LEFT)
        ttk.Combobox(r3b, textvariable=self.var_sec, values=[f"{i:02d}" for i in range(60)],
                     width=4, state="readonly").pack(side=tk.LEFT, padx=2)
        tk.Label(r3b, text="秒").pack(side=tk.LEFT)
        ttk.Combobox(r3b, textvariable=self.var_ms,
                     values=[f"{i:03d}" for i in range(0, 1000, 100)],
                     width=5, state="readonly").pack(side=tk.LEFT, padx=2)
        tk.Label(r3b, text="毫秒").pack(side=tk.LEFT)

        r4 = tk.Frame(tt); r4.pack(fill=tk.X, padx=6, pady=3)
        for label, val in QUICK_OPTIONS:
            tk.Button(r4, text=label, command=lambda v=val: self._quick_time(v),
                      font=("Microsoft YaHei UI", 8)).pack(side=tk.LEFT, padx=2)
        r5 = tk.Frame(tt); r5.pack(fill=tk.X, padx=6, pady=3)
        tk.Label(r5, text="模式:").pack(side=tk.LEFT)
        self.var_mode = tk.StringVar(value="timer")
        ttk.Combobox(r5, textvariable=self.var_mode, values=["timer", "ocr_clock"],
                     state="readonly", width=10).pack(side=tk.LEFT, padx=4)
        tk.Label(r5, text="（timer=±1ms / ocr_clock=OCR时钟±30~80ms）", fg="#888",
                 font=("Microsoft YaHei UI", 8)).pack(side=tk.LEFT)

        act = tk.Frame(right)
        act.pack(fill=tk.X, **pad)
        self.btn_send = tk.Button(act, text="🚀 卡点发送", command=self._task_send,
                                  bg="#0a6", fg="white", font=("Microsoft YaHei UI", 12, "bold"))
        self.btn_send.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=6)

        # 结果区
        res = tk.LabelFrame(right, text=" 发送报告 ", font=("Microsoft YaHei UI", 10, "bold"))
        res.pack(fill=tk.X, **pad)
        self.var_result = tk.StringVar(value="（尚未发送）")
        tk.Label(res, textvariable=self.var_result, justify=tk.LEFT, anchor="w",
                 fg="#06c", font=("Consolas", 9)).pack(fill=tk.X, padx=6, pady=4)

        # ---------- 底部日志 ----------
        logf = tk.LabelFrame(self.root, text=" 运行日志 ", font=("Microsoft YaHei UI", 10, "bold"))
        logf.pack(fill=tk.BOTH, expand=True, padx=8, pady=(0, 8))
        self.log_text = tk.Text(logf, height=8, state=tk.DISABLED, font=("Consolas", 9))
        sb = ttk.Scrollbar(logf, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=sb.set)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        self.log_text.pack(fill=tk.BOTH, expand=True, padx=4, pady=4)

    # ------------------------------------------------------------------
    # 日志 & 队列
    # ------------------------------------------------------------------
    def _append_log(self, line: str) -> None:
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, line + "\n")
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _poll(self) -> None:
        try:
            while True:
                line = self.msg_q.get_nowait()
                self._append_log(line)
        except queue.Empty:
            pass
        try:
            while True:
                msg = self.task_q.get_nowait()
                self._on_task_result(msg)
        except queue.Empty:
            pass
        self.root.after(100, self._poll)

    # ------------------------------------------------------------------
    # 任务执行（后台线程）
    # ------------------------------------------------------------------
    def _spawn(self, fn) -> None:
        self.btn_send.configure(state=tk.DISABLED)
        threading.Thread(target=self._runner, args=(fn,), daemon=True).start()

    def _runner(self, fn) -> None:
        try:
            result = fn()
            self.task_q.put({"type": "done", "ok": True, "data": result})
        except Exception as e:
            LOG.error("任务失败: %s", e)
            self.task_q.put({"type": "done", "ok": False, "data": str(e)})

    def _on_task_result(self, msg) -> None:
        self.btn_send.configure(state=tk.NORMAL)
        if msg.get("type") == "done":
            if msg["ok"]:
                if "report" in (msg["data"] or {}):
                    self._show_report(msg["data"]["report"])
                self._refresh_status()
            else:
                self.var_result.set(f"❌ 失败：{msg['data']}")
        elif msg.get("type") == "probe":
            self._refresh_status()

    # ------------------------------------------------------------------
    def _task_ntp(self):
        from .clock import Clock

        def run():
            clk = Clock()
            ok = clk.sync()
            if ok:
                self.ntp_rtt_samples.append(clk.rtt_ms)
                self.ntp_rtt_samples = self.ntp_rtt_samples[-40:]
            return {"ntp_ok": ok, "offset_ms": clk.offset_ms, "rtt_ms": clk.rtt_ms,
                    "server": clk.ntp_server}

        self._spawn(run)

    def _task_calibrate(self):
        from .scheduler import Scheduler

        def run():
            sch = Scheduler(self.cfg)
            sch.setup()
            sch.clock.sync()
            sch.ui.ensure_window()
            n = int(self.cfg.get("timing", {}).get("calibrate_count", 5))
            stats = sch.lead_model.calibrate_local(
                chat=self.var_recipient.get() or "文件传输助手", n=n)
            # 写入配置
            tim = self.cfg.setdefault("timing", {})
            tim["local_link_ms"] = round(stats["min_ms"])
            cfg_mod.save_config(self.cfg)
            self.link_samples = stats.get("samples", self.link_samples)
            return {"report": {"mode": "calibrate", "calibration": stats}}

        self._spawn(run)

    def _task_probe(self):
        def run():
            r = netprobe.probe_wechat_rtt()
            self.probe_result = r
            LOG.info("网络RTT探测: %s", r["note"])
            if r["rtt_p95"] and not r["proxy_detected"]:
                sugg = netprobe.suggest_delivery_margin(r["rtt_p95"])
                LOG.info("建议 delivery_margin ≈ %.0fms（网络腿 %.0fms + 服务器处理 + 推送）",
                         sugg, r["rtt_p95"] / 2)
                self.ntp_rtt_samples.append(r["rtt_p95"])
            self.task_q.put({"type": "probe", "data": r})
            return {"probe": r}

        self._spawn(run)

    def _task_send(self):
        from .scheduler import Scheduler, parse_target

        def run():
            chat = self.var_recipient.get().strip()
            text = self.txt.get("1.0", tk.END).strip()
            if not chat or not text:
                raise ValueError("请填写接收者和消息内容")
            mode = self.var_mode.get()
            target_spec = self._compose_target()
            # 更新配置里的 message（供 report 与校准使用）
            self.cfg.setdefault("message", {}).update(
                {"recipient": chat, "text": text, "mode": mode})
            sch = Scheduler(self.cfg)
            sch.setup()
            target = parse_target(target_spec, sch.clock)
            LOG.info("目标时刻: %s  消息: %r  →  %s", fmt_epoch(target), text[:20], chat)
            report = sch.send(chat=chat, text=text, target_epoch=target, mode=mode)
            report["chat"] = chat
            report["text_preview"] = text[:20]
            return {"report": report}

        self._spawn(run)

    # ------------------------------------------------------------------
    def _compose_target(self) -> str:
        date = self.var_date.get().strip()
        h = self.var_hour.get().strip() or "00"
        mi = self.var_min.get().strip() or "00"
        s = self.var_sec.get().strip() or "00"
        ms = self.var_ms.get().strip() or "000"
        return f"{date} {h}:{mi}:{s}.{ms}"

    def _pick_date(self) -> None:
        """弹出日历窗口，点选日期写入 var_date。"""
        cal = tk.Toplevel(self.root)
        cal.title("选择日期")
        cal.resizable(False, False)
        cal.grab_set()

        # 解析当前显示的年月
        def parse_ym() -> Tuple[int, int]:
            try:
                d = datetime.date.fromisoformat(self.var_date.get().strip())
                return d.year, d.month
            except ValueError:
                return datetime.date.today().year, datetime.date.today().month

        state = {"y": parse_ym()[0], "m": parse_ym()[1]}
        var_ym = tk.StringVar()

        grid = tk.Frame(cal)
        grid.pack(padx=8, pady=4)

        def rebuild() -> None:
            for w in grid.winfo_children():
                w.destroy()
            var_ym.set(f"{state['y']} 年 {state['m']:02d} 月")
            # 星期表头（周一开头）
            for i, wd in enumerate(["一", "二", "三", "四", "五", "六", "日"]):
                tk.Label(grid, text=wd, width=4, fg="#a44" if i >= 5 else "#666",
                         font=("Microsoft YaHei UI", 9)).grid(row=0, column=i, padx=1)
            first = datetime.date(state["y"], state["m"], 1)
            offset = (first.weekday() + 1) % 7  # 周日开头 -> 周一开头
            import calendar

            days = calendar.monthrange(state["y"], state["m"])[1]  # 当月天数
            today = datetime.date.today()
            sel = None
            try:
                sel = datetime.date.fromisoformat(self.var_date.get().strip())
            except ValueError:
                pass
            for d in range(1, days + 1):
                r, c = divmod(offset + d - 1, 7)
                dt = datetime.date(state["y"], state["m"], d)
                fg = "#000"
                bg = "#cff"
                if dt == today:
                    fg, bg = "#fff", "#08f"
                elif dt == sel:
                    fg, bg = "#fff", "#0a6"
                elif c >= 5:
                    fg = "#a44"
                tk.Button(grid, text=str(d), width=4, fg=fg, bg=bg,
                          command=lambda dd=dt: self._set_date(dd, cal),
                          font=("Microsoft YaHei UI", 9)).grid(row=r + 1, column=c, padx=1, pady=1)

        top = tk.Frame(cal)
        top.pack(padx=8, pady=(8, 2))
        tk.Button(top, text="◀", width=3, command=lambda: self._cal_move(state, -1, rebuild)).pack(side=tk.LEFT)
        tk.Label(top, textvariable=var_ym, width=14, font=("Microsoft YaHei UI", 11, "bold")).pack(side=tk.LEFT, padx=6)
        tk.Button(top, text="▶", width=3, command=lambda: self._cal_move(state, 1, rebuild)).pack(side=tk.LEFT)
        rebuild()
        cal.transient(self.root)
        cal.wait_window()

    @staticmethod
    def _cal_move(state: Dict, delta: int, rebuild) -> None:
        m = state["m"] + delta
        y = state["y"]
        if m < 1:
            m, y = 12, y - 1
        elif m > 12:
            m, y = 1, y + 1
        state["y"], state["m"] = y, m
        rebuild()

    def _set_date(self, dt: datetime.date, cal: tk.Toplevel) -> None:
        self.var_date.set(dt.strftime("%Y-%m-%d"))
        cal.destroy()

    def _quick_time(self, kind: str) -> None:
        now = datetime.datetime.now()
        if kind == "now+15":
            t = now + datetime.timedelta(seconds=15)
            self.var_date.set(t.strftime("%Y-%m-%d"))
            self.var_hour.set(f"{t.hour:02d}")
            self.var_min.set(f"{t.minute:02d}")
            self.var_sec.set(f"{t.second:02d}")
            self.var_ms.set("000")
        elif kind == "nextmin":
            t = (now + datetime.timedelta(minutes=1)).replace(second=0, microsecond=0)
            self.var_date.set(t.strftime("%Y-%m-%d"))
            self.var_hour.set(f"{t.hour:02d}")
            self.var_min.set(f"{t.minute:02d}")
            self.var_sec.set("00")
            self.var_ms.set("000")
        elif kind == "today2359":
            self.var_date.set(now.strftime("%Y-%m-%d"))
            self.var_hour.set("23")
            self.var_min.set("59")
            self.var_sec.set("59")
            self.var_ms.set("500")
        elif kind == "tomorrow0000":
            tom = (now + datetime.timedelta(days=1)).strftime("%Y-%m-%d")
            self.var_date.set(tom)
            self.var_hour.set("00")
            self.var_min.set("00")
            self.var_sec.set("00")
            self.var_ms.set("000")

    # ------------------------------------------------------------------
    # 预设
    # ------------------------------------------------------------------
    def _use_preset(self) -> None:
        sel = self.preset_list.curselection()
        if not sel:
            return
        text = self.preset_list.get(sel[0])
        self.txt.delete("1.0", tk.END)
        self.txt.insert("1.0", text)

    def _save_presets(self) -> None:
        items = list(self.preset_list.get(0, tk.END))
        self.cfg["presets"] = items
        cfg_mod.save_config(self.cfg)

    def _add_preset(self) -> None:
        text = self.txt.get("1.0", tk.END).strip()
        if not text:
            return
        self.preset_list.insert(tk.END, text)
        self._save_presets()

    def _del_preset(self) -> None:
        sel = self.preset_list.curselection()
        if not sel:
            return
        self.preset_list.delete(sel[0])
        self._save_presets()

    # ------------------------------------------------------------------
    # 状态 / 报告
    # ------------------------------------------------------------------
    def _refresh_status(self) -> None:
        tim = self.cfg.get("timing", {})
        self.vars["local_link"].set(f"{tim.get('local_link_ms', 80)} ms（默认/校准后）")
        base_delivery = tim.get("delivery_margin_ms", 120)
        if self.probe_result and self.probe_result.get("rtt_p95") and not self.probe_result.get("proxy_detected"):
            sugg = netprobe.suggest_delivery_margin(self.probe_result["rtt_p95"])
            self.vars["delivery"].set(
                f"{base_delivery} ms（估算） → 实测建议 {sugg:.0f} ms")
        else:
            self.vars["delivery"].set(f"{base_delivery} ms（估算，网络不可测）")
        lead = tim.get("local_link_ms", 80) + base_delivery \
            + tim.get("jitter_buffer_ms", 30) + tim.get("input_overhead_ms", 1)
        self.vars["lead"].set(f"{lead} ms")
        if self.ntp_rtt_samples:
            self.vars["ntp_rtt"].set(f"{self.ntp_rtt_samples[-1]:.0f} ms（最近）")
        self._draw_curve()

    def _draw_curve(self) -> None:
        c = self.canvas
        c.delete("all")
        data = self.ntp_rtt_samples if self.ntp_rtt_samples else self.link_samples
        if not data:
            c.create_text(240, 80, text="暂无采样（点「NTP 对时」或「校准本机链路」）",
                          fill="#888")
            return
        w, h = c.winfo_width() or 480, c.winfo_height() or 170
        mx = max(data) * 1.2 or 1
        n = len(data)
        pts = []
        for i, v in enumerate(data):
            x = 10 + i * (w - 20) / max(1, n - 1)
            y = h - 14 - (v / mx) * (h - 30)
            pts.append((x, y))
        for i in range(len(pts) - 1):
            c.create_line(pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1],
                          fill="#0f6", width=2)
        c.create_text(8, 10, anchor="nw", text=f"max={mx:.0f}ms n={n}", fill="#aaa")
        c.create_text(8, h - 12, anchor="sw", text=f"最近: {data[-1]:.0f}ms", fill="#0f6")

    def _show_report(self, report: Dict) -> None:
        lines = []
        if report.get("mode") == "calibrate":
            st = report.get("calibration", {})
            lines = [
                "✅ 校准完成（本机链路延迟）",
                f"  min={st.get('min_ms', 0):.1f}ms  mean={st.get('mean_ms', 0):.1f}ms",
                f"  p95={st.get('p95_ms', 0):.1f}ms  抖动={st.get('jitter_ms', 0):.1f}ms",
                "  已写入 config.json 的 timing.local_link_ms",
            ]
        else:
            target = report.get("target_epoch")
            enter = report.get("enter_epoch")
            err = report.get("enter_error_ms")
            lines = [
                f"✅ 已发送 → {report.get('chat', '')}",
                f"  消息: {report.get('text_preview', '')}",
                f"  目标时刻: {fmt_epoch(target) if target else '--'}",
                f"  回车按下: {fmt_hms(enter) if enter else '--'}（相对计划 {err:+.1f}ms 触发）",
            ]
            if report.get("local_link_ms"):
                lines.append(f"  本机链路: {report['local_link_ms']:.1f}ms")
            if report.get("est_recipient_arrival_epoch"):
                lines.append(f"  预计对方收到: {fmt_hms(report['est_recipient_arrival_epoch'])}")
        self.var_result.set("\n".join(lines))

    # ------------------------------------------------------------------
    def run(self) -> None:
        self.root.mainloop()


def launch(cfg: Dict) -> None:
    app = CardPointGUI(cfg)
    app.run()
