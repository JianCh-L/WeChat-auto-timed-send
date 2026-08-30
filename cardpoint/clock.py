# -*- coding: utf-8 -*-
"""高精度时钟模块。

职责：
  1. 通过 SNTP（NTP 协议客户端模式）对时，估算本机系统时钟相对真实时间
     的偏移量 offset 与往返时延 rtt。微信服务器时间即为标准时间，
     对时后本机时间即可作为「微信时间」的近似（误差 ≈ NTP 抖动，毫秒级）。
  2. 维护 perf_counter <-> epoch 的映射，提供 wait_until_epoch 忙等触发，
     卡点精度受限于 QPC 分辨率（亚微秒），实际触发误差 ±(0.1~1)ms。

不修改系统时间，全部以软件偏移量校正，避免权限问题和系统副作用。
"""
import socket
import struct
import threading
import time
from typing import List, Optional, Tuple

from .util import LOG

NTP_EPOCH_OFFSET = 2208988800.0  # 1900-01-01 -> 1970-01-01 的秒数

DEFAULT_SERVERS = [
    "ntp.aliyun.com",      # 阿里云公共 NTP
    "ntp.tencent.com",     # 腾讯公共 NTP
    "cn.pool.ntp.org",     # 中国 NTP 池
    "time.windows.com",    # Windows 时间服务器
    "pool.ntp.org",        # 全球 NTP 池（兜底）
]


def _ntp_request(server: str, timeout: float = 3.0) -> Optional[Tuple[float, float]]:
    """发送 SNTP v4 请求，返回 (offset_秒, rtt_秒)。失败返回 None。

    offset = 真实时间 - 本机时间（time.time() 域）。
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    try:
        pkt = b"\x1b" + 47 * b"\x00"  # LI=0 VN=4 Mode=3（client）
        t0_perf = time.perf_counter()
        sock.sendto(pkt, (server, 123))
        resp, _ = sock.recvfrom(1024)
        t3_perf = time.perf_counter()
        if len(resp) < 48:
            return None
        # 本地发送/接收时刻换算到 epoch 域（用同一单调钟差分，避免 time.time 跳变）
        t3_epoch = time.time()
        t0_epoch = t3_epoch - (t3_perf - t0_perf)
        rtt = t3_perf - t0_perf
        # 服务器时间戳（32 位整数秒 + 32 位小数秒），转 epoch 域
        def _ts(i):
            return struct.unpack("!I", resp[i : i + 4])[0] + (
                struct.unpack("!I", resp[i + 4 : i + 8])[0] / 2.0**32
            ) - NTP_EPOCH_OFFSET

        t1 = _ts(32)  # 服务器接收时刻
        t2 = _ts(40)  # 服务器发送时刻
        if t1 < 1e9 or t2 < 1e9:  # 无效时间戳（如 0）
            return None
        # 时钟偏移 = ((t1 - t0) + (t2 - t3)) / 2
        offset = ((t1 - t0_epoch) + (t2 - t3_epoch)) / 2.0
        return offset, rtt
    except (socket.timeout, OSError):
        return None
    finally:
        sock.close()


class Clock:
    """对时 + 高精度等待。线程安全（偏移量读取使用锁）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._offset = 0.0
        self._rtt = 0.0
        self._server = ""
        self._synced = False
        # 映射基准：perf=p0 时 epoch=e0
        self._p0 = time.perf_counter()
        self._e0 = time.time()
        self._sync_count = 0

    # ---------- 对时 ----------
    def sync(self, servers: Optional[List[str]] = None, timeout: float = 3.0,
             min_samples: int = 3) -> bool:
        """依次尝试多个服务器，取 RTT 最小的一次作为结果。

        min_samples 为 0 时只要求至少 1 个成功样本。
        """
        servers = servers or DEFAULT_SERVERS
        best: Optional[Tuple[float, float, str]] = None
        for srv in servers:
            for _ in range(2):  # 每个服务器最多尝试 2 次
                r = _ntp_request(srv, timeout)
                if r:
                    off, rtt = r
                    if best is None or rtt < best[1]:
                        best = (off, rtt, srv)
                    if best is not None and best[1] < 0.02:  # RTT 足够小即提前收工
                        break
            if best is not None and best[1] < 0.02:
                break
        if best is None:
            LOG.warning("NTP 对时失败：所有服务器均无响应")
            return False
        off, rtt, srv = best
        with self._lock:
            self._offset = off
            self._rtt = rtt
            self._server = srv
            self._p0 = time.perf_counter()
            self._e0 = time.time() + off
            self._synced = True
            self._sync_count += 1
        LOG.info(
            "NTP 对时成功：服务器=%s offset=%+.3fms rtt=%.1fms（真实时间 = 本机时间 %+.3fms）",
            srv, off * 1000.0, rtt * 1000.0, off * 1000.0,
        )
        return True

    @property
    def synced(self) -> bool:
        return self._synced

    @property
    def offset_ms(self) -> float:
        with self._lock:
            return self._offset * 1000.0

    @property
    def rtt_ms(self) -> float:
        with self._lock:
            return self._rtt * 1000.0

    @property
    def ntp_server(self) -> str:
        with self._lock:
            return self._server

    # ---------- 时间读取 ----------
    def epoch(self) -> float:
        """当前校正后的 epoch 秒（真实时间近似）。"""
        with self._lock:
            return self._e0 + (time.perf_counter() - self._p0)

    def perf_at_epoch(self, target_epoch: float) -> float:
        """给定 epoch 时刻，返回对应的 perf_counter 值。"""
        with self._lock:
            return self._p0 + (target_epoch - self._e0)

    def epoch_at_perf(self, perf: float) -> float:
        """给定 perf_counter 值，返回对应的 epoch 时刻。"""
        with self._lock:
            return self._e0 + (perf - self._p0)

    # ---------- 高精度等待 ----------
    def wait_until_epoch(self, target_epoch: float, horizon: float = 0.03,
                         busy: bool = True) -> float:
        """忙等直到 perf 到达 target_epoch 对应的时刻，返回实际到达 perf。

        horizon 秒之前用 sleep 让出 CPU，最后窗口用自旋，
        触发精度通常 ±(0.1~1)ms；busy=False 时仅用 sleep（精度差，仅供测试）。
        """
        target_perf = self.perf_at_epoch(target_epoch)
        p = time.perf_counter()
        if p >= target_perf:
            return p
        if busy:
            while p < target_perf - horizon:
                time.sleep(0.0005)
                p = time.perf_counter()
            while p < target_perf:
                p = time.perf_counter()
            return time.perf_counter()
        time.sleep(target_perf - p)
        return time.perf_counter()


def self_test() -> None:
    """快速自测：对时 + 忙等精度统计。"""
    import statistics

    LOG.info("开始 NTP 对时自测…")
    clk = Clock()
    ok = clk.sync()
    if not ok:
        LOG.error("对时失败，无法自测")
        return
    LOG.info("当前校正时间: %s", time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(clk.epoch())))
    LOG.info("忙等精度自测（10 次，目标 = 现在+0.3s）…")
    errs = []
    for _ in range(10):
        tgt = clk.epoch() + 0.3
        p = clk.wait_until_epoch(tgt)
        errs.append((p - clk.perf_at_epoch(tgt)) * 1000.0)
    LOG.info("忙等超调（应接近 0，越小越好）: mean=%+.3fms max=%+.3fms",
             statistics.mean(errs), max(errs))
