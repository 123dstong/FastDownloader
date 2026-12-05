"""自动测速选源：对多个候选地址并发探测，挑选实际速度最快的那个。

解决"同一个文件换个源速度差 10 倍"的问题：
下载前先用小样本实测各源吞吐，自动选最快的源开始下载。
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from rawhttp import (ConnectionInfo, HttpError, KeepAliveConnection, RangeWriter,
                     SocketError, download_range_keepalive, probe)


@dataclass
class Candidate:
    """候选源。"""

    url: str
    size: int = 0
    supports_ranges: bool = False
    speed: float = 0.0          # 实测 MB/s
    latency: float = 0.0
    ok: bool = True
    error: str = ""


@dataclass
class SourcePicker:
    """多源测速选择器。"""

    sample_bytes: int = 8 * 1024 * 1024   # 每个源取多少样本
    probe_timeout: float = 15.0
    connect_timeout: float = 12.0
    candidates: List[Candidate] = field(default_factory=list)

    def _probe_one(self, c: Candidate) -> None:
        t0 = time.time()
        try:
            info = probe(c.url, timeout=self.probe_timeout,
                         connect_timeout=self.connect_timeout)
            c.latency = time.time() - t0
            c.size = int(info.get("size") or 0)
            c.supports_ranges = bool(info.get("ranges"))
            if c.size <= 0:
                c.ok = False
                c.error = "拿不到文件大小"
        except Exception as exc:  # noqa: BLE001
            c.ok = False
            c.error = f"{type(exc).__name__}: {exc}"

    def _speed_one(self, c: Candidate, tmp_path: str) -> None:
        """取一小段实测速度。"""
        if not c.ok or not c.supports_ranges or c.size <= 0:
            return
        writer = RangeWriter(tmp_path, c.size)
        try:
            writer.open()
            ka = KeepAliveConnection(ConnectionInfo(
                url=c.url, method="GET", timeout=max(self.probe_timeout, 30.0),
                connect_timeout=self.connect_timeout))
            end = min(self.sample_bytes, c.size) - 1
            t0 = time.time()
            got = 0
            status, n = download_range_keepalive(
                ka, 0, end, writer, timeout=max(self.probe_timeout, 30.0))
            dt = max(1e-6, time.time() - t0)
            got = n
            ka.close()
            if status in (200, 206) and got > 0:
                c.speed = got / dt
            else:
                c.ok = False
                c.error = f"测速返回 status={status} got={got}"
        except (HttpError, SocketError, OSError) as exc:
            c.ok = False
            c.error = str(exc)
        finally:
            writer.close()

    def pick(self, urls: List[str], size_hint: int = 0,
             workers: int = 8) -> Candidate:
        """并发探测+测速，返回最快且可用的候选。"""
        import os
        import tempfile

        self.candidates = [Candidate(url=u) for u in urls if u]

        # 1) 并发探测（拿大小、是否支持 Range）
        threads = []
        for c in self.candidates:
            t = threading.Thread(target=self._probe_one, args=(c,), daemon=True)
            t.start()
            threads.append(t)
        for t in threads:
            t.join(timeout=self.probe_timeout + self.connect_timeout + 5)

        # 2) 大小必须一致（否则不是同一个文件）
        sizes = {c.size for c in self.candidates if c.ok and c.size > 0}
        target = size_hint or (max(sizes) if sizes else 0)
        valid = [c for c in self.candidates
                 if c.ok and c.supports_ranges and c.size > 0
                 and (not target or c.size == target)]
        if not valid:
            # 退而求其次：只要能用就行
            valid = [c for c in self.candidates if c.ok and c.supports_ranges]
        if not valid:
            return Candidate(url=urls[0] if urls else "", ok=False,
                            error="没有可用候选源")

        # 3) 并发测速（每个源取样）
        tmp = tempfile.mkdtemp(prefix="tdm_pick_")
        sample_file = os.path.join(tmp, "sample.bin")
        threads = []
        for c in valid:
            t = threading.Thread(target=self._speed_one, args=(c, sample_file),
                                 daemon=True)
            t.start()
            threads.append(t)
        for t in threads:
            t.join(timeout=max(self.probe_timeout, 30.0) + 10)
        try:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)
        except Exception:
            pass

        usable = [c for c in valid if c.ok and c.speed > 0]
        if not usable:
            usable = valid
        # 速度优先；速度接近时选延迟低的
        usable.sort(key=lambda c: (-c.speed, c.latency))
        return usable[0]
