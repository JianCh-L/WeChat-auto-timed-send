# -*- coding: utf-8 -*-
"""微信定时卡点消息工具 —— 命令行入口。

用法示例：
  python main.py sync                 # NTP 对时自测
  python main.py ocrtest              # OCR 后端自测（生成测试图识别）
  python main.py clock --preview      # 显示可拖动的 OCR 时钟浮层（抄坐标进配置）
  python main.py calibrate --count 5  # 在「文件传输助手」里实测本机链路延迟
  python main.py send --chat 张三 --time "2026-01-01 00:00:00.000" --text "新年快乐"
  python main.py send --chat 张三 --time "00:00:00" --text "新年快乐" --mode ocr_clock
  python main.py send --config        # 用 config.json 里的 message 配置
  python main.py selftest             # 非侵入自测（剪贴板/OCR/窗口）
"""
import argparse
import sys
import time


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="cardpoint",
        description="微信定时卡点消息工具（OCR + UI 自动化，无 hook）",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("sync", help="NTP 对时并显示忙等精度自测")
    sub.add_parser("ocrtest", help="OCR 后端识别自测")

    c = sub.add_parser("clock", help="显示 OCR 时钟浮层")
    c.add_argument("--preview", action="store_true", help="可拖动预览模式（打印坐标）")
    c.add_argument("--time", default=None, help="目标时刻（浮层同时显示剩余时间）")
    c.add_argument("--seconds", type=float, default=30.0, help="预览时长（秒）")

    cal = sub.add_parser("calibrate", help="实测本机链路延迟")
    cal.add_argument("--count", type=int, default=5, help="测试次数")
    cal.add_argument("--chat", default="文件传输助手", help="用于校准的聊天")

    s = sub.add_parser("send", help="执行一次卡点发送")
    s.add_argument("--chat", default=None, help="接收者（联系人/群名）")
    s.add_argument("--text", default=None, help="消息内容")
    s.add_argument("--time", default=None, help="目标时刻，如 2026-01-01 00:00:00.000 或 00:00:00")
    s.add_argument("--mode", choices=["timer", "ocr_clock"], default=None)
    s.add_argument("--lead", type=float, default=None, help="提前量（ms），0 自动")
    s.add_argument("--calibrate", action="store_true", help="发送前先校准本机链路")
    s.add_argument("--config", action="store_true", help="使用 config.json 的 message 配置")
    s.add_argument("--no-paste", action="store_true", help="假定消息已在输入框（只卡点回车）")

    sub.add_parser("gui", help="启动可视化界面（延迟显示/预设消息/设定发送时间）")

    p2 = sub.add_parser("probe", help="探测微信服务器网络 RTT，推算 delivery_margin")
    p2.add_argument("--samples", type=int, default=8, help="采样次数")

    sub.add_parser("selftest", help="非侵入自测：剪贴板/OCR/窗口查找")
    return p


def main(argv=None) -> int:
    args = _build_parser().parse_args(argv)

    if args.cmd in ("sync", "clock"):
        from cardpoint import clock as clock_mod
        from cardpoint.util import setup_logging

        setup_logging()
        if args.cmd == "sync":
            clock_mod.self_test()
        else:
            from cardpoint import config as cfg_mod
            from cardpoint.scheduler import run_clock_preview

            cfg = cfg_mod.load_config()
            run_clock_preview(cfg, args.time, args.seconds)
        return 0

    from cardpoint import config as cfg_mod

    cfg = cfg_mod.load_config()
    from cardpoint.util import setup_logging

    setup_logging(cfg.get("log", {}).get("level", "INFO"),
                  cfg.get("log", {}).get("file"))

    if args.cmd == "ocrtest":
        from cardpoint import ocr as ocr_mod

        ocr_mod.self_test()
        return 0

    if args.cmd == "gui":
        from cardpoint.gui import launch

        launch(cfg)
        return 0

    if args.cmd == "probe":
        from cardpoint import netprobe

        r = netprobe.probe_wechat_rtt(samples=args.samples)
        print("=== 网络 RTT 探测 ===")
        print(f"  微信服务器 IP : {', '.join(r['ips'][:4]) or '无'}")
        print(f"  RTT p50       : {r['rtt_p50']:.1f} ms" if r["rtt_p50"] else "  RTT p50       : 不可测")
        print(f"  RTT p95       : {r['rtt_p95']:.1f} ms" if r["rtt_p95"] else "  RTT p95       : 不可测")
        print(f"  单程网络腿    : {r['rtt_p95'] / 2:.0f} ms" if r["rtt_p95"] else "")
        print(f"  代理环境      : {'是（测量不可信）' if r['proxy_detected'] else '否'}")
        if r["rtt_p95"] and not r["proxy_detected"]:
            s = netprobe.suggest_delivery_margin(r["rtt_p95"])
            print(f"  建议 delivery_margin_ms : {s:.0f}（可写入 config.json）")
        print(f"  说明          : {r['note']}")
        return 0

    if args.cmd == "selftest":
        from cardpoint import clock as clock_mod
        from cardpoint import inputer
        from cardpoint import ocr as ocr_mod
        from cardpoint import window as win

        inputer.self_test()
        win.self_test()
        ocr_mod.self_test()
        clock_mod.Clock().sync()
        return 0

    if args.cmd == "calibrate":
        from cardpoint.scheduler import Scheduler

        sch = Scheduler(cfg)
        sch.setup()
        sch.clock.sync()
        sch.ui.ensure_window()
        stats = sch.lead_model.calibrate_local(chat=args.chat, n=args.count)
        print("\n=== 校准结果 ===")
        print(f"  本机链路 min : {stats['min_ms']:.1f} ms")
        print(f"  本机链路 mean: {stats['mean_ms']:.1f} ms")
        print(f"  本机链路 p95 : {stats['p95_ms']:.1f} ms")
        print(f"  抖动 (p95-min): {stats['jitter_ms']:.1f} ms")
        print(f"  建议把 config.json 的 timing.local_link_ms 设为 {stats['min_ms']:.0f}")
        sch.lead_model.dry_run_lead()
        return 0

    if args.cmd == "send":
        from cardpoint.scheduler import Scheduler, parse_target

        if args.config:
            msg = cfg.get("message", {})
            chat = msg.get("recipient")
            text = msg.get("text")
            target_spec = msg.get("target_time")
            mode = msg.get("mode", "timer")
            lead = msg.get("lead_ms") or None
            calibrate = msg.get("auto_calibrate", False)
        else:
            chat = args.chat or cfg.get("message", {}).get("recipient")
            text = args.text or cfg.get("message", {}).get("text")
            target_spec = args.time or cfg.get("message", {}).get("target_time")
            mode = args.mode or cfg.get("message", {}).get("mode", "timer")
            lead = args.lead if args.lead not in (None, 0) else None
            calibrate = args.calibrate or cfg.get("message", {}).get("auto_calibrate", False)
        if not chat or not text:
            print("错误：缺少 --chat / --text（或 config.json 的 message 配置）", file=sys.stderr)
            return 2

        sch = Scheduler(cfg)
        sch.setup()
        target = parse_target(target_spec, sch.clock)
        sch.send(chat=chat, text=text, target_epoch=target, mode=mode,
                 lead_ms=lead, calibrate=calibrate, no_paste=args.no_paste)
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
