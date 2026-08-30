# -*- coding: utf-8 -*-
"""网络层 RTT 探测：估算「本机 ↔ 微信服务器」的网络腿延迟。

用于改进 delivery_margin（服务器腿 + 投递）的估算：若能实测网络 RTT，
margin ≈ RTT_p95/2（单程） + 服务器处理常数 + 对方设备推送余量。

注意：
  - 本机 DNS 可能被代理工具（Clash fake-ip）劫持，返回 198.18.x.x 等保留段；
    此时用公共 DoH（阿里/腾讯/Cloudflare）解析真实 IP。
  - TUN/系统代理模式下，直连流量仍可能进代理（测到的是本机→代理延迟，
    RTT 异常小且 IP 为代理特征），此时判定为「代理环境」，测量不可用，
    返回 proxy_detected=True，调用方应回退估算值。
"""
import json
import socket
import statistics
import time
import urllib.request
from typing import Dict, List, Optional

from .util import LOG

DOH_URLS = [
    "https://doh.aliyun.com/dns-query",
    "https://doh.pub/dns-query",
    "https://dns.alidns.com/resolve",
    "https://cloudflare-dns.com/dns-query",
]
WECHAT_HOSTS = ["sz.weixin.qq.com", "short.weixin.qq.com", "weixin.qq.com"]

# 保留段 / 代理特征 IP 前缀（198.18.0.0/15 是 Clash fake-ip 常用段）
_PROXY_IP_PREFIXES = ("198.18.", "127.", "10.", "192.168.", "172.16.", "0.")


def _doh_resolve(host: str) -> List[str]:
    """通过公共 DoH 解析真实 A 记录。返回 IP 列表。"""
    for base in DOH_URLS:
        try:
            url = f"{base}?name={host}&type=A"
            req = urllib.request.Request(url, headers={"Accept": "application/dns-json"})
            with urllib.request.urlopen(req, timeout=4) as r:
                data = json.load(r)
                ips = [a["data"] for a in data.get("Answer", []) if a.get("type") == 1]
                if ips:
                    return ips
        except Exception:
            continue
    return []


def _is_proxy_ip(ip: str) -> bool:
    return ip.startswith(_PROXY_IP_PREFIXES)


def _tcp_rtt(ip: str, port: int = 443, timeout: float = 3.0) -> Optional[float]:
    try:
        t0 = time.perf_counter()
        s = socket.create_connection((ip, port), timeout=timeout)
        s.close()
        return (time.perf_counter() - t0) * 1000.0
    except OSError:
        return None


def probe_wechat_rtt(samples: int = 8, timeout: float = 3.0) -> Dict:
    """探测微信服务器网络 RTT。返回 dict：

      proxy_detected : 是否处于代理环境（此时 rtt 不可信）
      rtt_p50/rtt_p95: 实测 RTT（ms），proxy 环境下可能失真
      ips            : 探测到的真实 IP
      note           : 中文说明
    """
    # 1) 解析真实 IP
    all_ips: List[str] = []
    sources: Dict[str, str] = {}
    for host in WECHAT_HOSTS:
        ips = _doh_resolve(host)
        for ip in ips:
            if ip not in sources:
                sources[ip] = host
                all_ips.append(ip)
    if not all_ips:
        return {
            "proxy_detected": False,
            "rtt_p50": None, "rtt_p95": None, "ips": [],
            "note": "无法解析微信服务器 IP（DoH 全部失败）",
        }

    # 2) 代理环境判定：多数 IP 是保留段
    proxy_ips = [ip for ip in all_ips if _is_proxy_ip(ip)]
    proxy_detected = len(proxy_ips) >= len(all_ips) / 2

    # 3) 直连测 RTT（去重）
    rtts: List[float] = []
    tested = set()
    for ip in all_ips:
        if ip in tested:
            continue
        tested.add(ip)
        for _ in range(max(1, samples // max(1, len(all_ips)))):
            r = _tcp_rtt(ip, 443, timeout)
            if r is not None:
                rtts.append(r)
    if len(rtts) < 2:
        return {
            "proxy_detected": proxy_detected,
            "rtt_p50": None, "rtt_p95": None, "ips": all_ips,
            "note": "TCP 连接全部失败" + ("（疑似代理环境）" if proxy_detected else ""),
        }
    rtts.sort()
    p50 = statistics.median(rtts)
    p95 = rtts[min(len(rtts) - 1, int(len(rtts) * 0.95))]
    if proxy_detected:
        note = f"检测到代理环境（IP 含保留段 {proxy_ips[:3]}），实测 RTT 为本机→代理延迟，不可信，请使用估算值"
    else:
        note = f"网络 RTT 实测可用：单程 ≈ {p95 / 2:.0f}ms（p95 折半）"
    LOG.info("网络探测: p50=%.1fms p95=%.1fms 代理环境=%s", p50, p95, proxy_detected)
    return {
        "proxy_detected": proxy_detected,
        "rtt_p50": p50, "rtt_p95": p95, "ips": list(tested),
        "note": note,
    }


def suggest_delivery_margin(rtt_p95: Optional[float], server_processing_ms: float = 50.0,
                            push_margin_ms: float = 30.0) -> Optional[float]:
    """根据实测 RTT 建议 delivery_margin。RTT 不可用返回 None。"""
    if rtt_p95 is None:
        return None
    return rtt_p95 / 2.0 + server_processing_ms + push_margin_ms
