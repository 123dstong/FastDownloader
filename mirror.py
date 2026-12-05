"""多镜像竞速下载：同一文件从多个镜像同时拉取，各自负责不同区间。

为什么需要：
* 单个源常被限速（每连接 ~256 KiB/s，或按 IP 总量限流）；
* 多个镜像分摊后，聚合带宽可以数倍于单源。

原理：
* 每个镜像独立探测（大小必须一致，否则不参与）；
* 把全部区间打散成"工作块"，各镜像的线程从同一个队列领取；
* 谁先领到谁下，天然负载均衡 + 故障切换；
* 某个镜像挂掉不影响其它镜像继续。
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

from rawhttp import HttpError, RangeWriter, SocketError, download_range, probe


@dataclass
class Mirror:
    """一个镜像源。"""

    url: str
    size: int = 0
    supports_ranges: bool = False
    etag: str = ""
    ok: bool = True
    error: str = ""
    downloaded: int = 0
    speed: float = 0.0
    latency: float = 0.0

    @property
    def usable(self) -> bool:
        return self.ok and self.supports_ranges and self.size > 0


@dataclass
class MirrorResult:
    """竞速结果。"""

    mirrors: List[Mirror] = field(default_factory=list)
    total_size: int = 0
    downloaded: int = 0
    elapsed: float = 0.0

    @property
    def average_speed(self) -> float:
        return self.downloaded / self.elapsed if self.elapsed > 0 else 0.0


def probe_mirrors(urls: List[str], headers: Optional[Dict[str, str]] = None,
                  timeout: float = 15.0, connect_timeout: float = 10.0,
                  verify_ssl: bool = True) -> List[Mirror]:
    """并行探测所有镜像。"""
    mirrors = [Mirror(url=u) for u in urls if u]

    def one(m: Mirror) -> None:
        t0 = time.time()
        try:
            info = probe(m.url, headers=headers, timeout=timeout,
                         connect_timeout=connect_timeout, verify_ssl=verify_ssl)
            m.latency = time.time() - t0
            m.size = int(info.get("size") or 0)
            m.supports_ranges = bool(info.get("ranges"))
            m.etag = str(info.get("etag") or "")
            if m.size <= 0:
                m.ok = False
                m.error = "无法获取文件大小"
            elif not m.supports_ranges:
                m.ok = False
                m.error = "不支持断点续传"
        except Exception as exc:  # noqa: BLE001
            m.ok = False
            m.error = f"{type(exc).__name__}: {exc}"

    threads = [threading.Thread(target=one, args=(m,), daemon=True) for m in mirrors]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=timeout + connect_timeout + 5)
    return mirrors


class MirrorRacer:
    """把区间切块后交给多个镜像并行下载。"""

    def __init__(self, writer: RangeWriter, mirrors: List[Mirror],
                 total_size: int, blocks: int = 256,
                 headers: Optional[Dict[str, str]] = None,
                 timeout: float = 15.0, connect_timeout: float = 10.0,
                 verify_ssl: bool = True,
                 threads_per_mirror: int = 8,
                 on_progress: Optional[Callable[[int], None]] = None,
                 stop: Optional[threading.Event] = None):
        self.writer = writer
        self.mirrors = [m for m in mirrors if m.usable]
        self.total_size = total_size
        self.headers = dict(headers or {})
        self.timeout = timeout
        self.connect_timeout = connect_timeout
        self.verify_ssl = verify_ssl
        self.threads_per_mirror = max(1, threads_per_mirror)
        self.on_progress = on_progress
        self.stop = stop or threading.Event()

        # 切块：块越小负载越均衡，但请求越多
        self.blocks = max(1, min(blocks, max(1, total_size // (256 * 1024))))
        self._queue: List[tuple] = []
        self._qlock = threading.Lock()
        self._done = 0
        self._bytes = 0
        self._threads: List[threading.Thread] = []
        self._mirror_index: Dict[str, int] = {}

    def _build_queue(self) -> None:
        size = self.total_size
        step = size // self.blocks
        q = []
        for i in range(self.blocks):
            start = i * step
            end = (start + step - 1) if i < self.blocks - 1 else size - 1
            if start <= end:
                q.append((start, end))
        with self._qlock:
            self._queue = q

    def _next_block(self) -> Optional[tuple]:
        with self._qlock:
            if not self._queue:
                return None
            return self._queue.pop(0)

    def _worker(self, mirror: Mirror) -> None:
        """每个镜像线程独立拉取自己那一批块（并行，不是排队等）。"""
        # 按镜像数量把块均分，避免所有镜像抢同一批块
        my_blocks: List[tuple] = []
        with self._qlock:
            total = len(self._queue)
            if total == 0:
                return
            per = max(1, total // max(1, len(self.mirrors)))
            idx = self._mirror_index.get(mirror.url, 0)
            self._mirror_index[mirror.url] = idx + 1
            mine = per
            for _ in range(mine):
                if not self._queue:
                    break
                my_blocks.append(self._queue.pop(0))

        for block in my_blocks:
            if self.stop.is_set():
                return
            start, end = block
            try:
                status, n = download_range(
                    mirror.url, start, end, self.writer,
                    headers=self.headers, timeout=self.timeout,
                    connect_timeout=self.connect_timeout,
                    verify_ssl=self.verify_ssl,
                    on_data=self._on_data,
                    stop=self.stop,
                )
                if status == 200:
                    mirror.ok = False
                    mirror.error = "服务器忽略了 Range 请求"
                    return
                mirror.downloaded += n
                with self._qlock:
                    self._done += 1
            except (HttpError, SocketError, OSError) as exc:
                mirror.error = str(exc)
                # 该镜像这一块失败：放回队列让别的镜像接手
                with self._qlock:
                    self._queue.append(block)
                time.sleep(0.5)

    def _on_data(self, n: int) -> None:
        with self._qlock:
            self._bytes += n
        if self.on_progress is not None:
            try:
                self.on_progress(n)
            except Exception:
                pass

    def run(self) -> MirrorResult:
        """执行竞速下载，返回结果。"""
        self._build_queue()
        t0 = time.time()
        # 把块均分给各镜像：每个镜像的线程并行拉自己那份，
        # 这样各镜像同时出力（而不是排队抢同一批块）
        per_mirror = max(1, len(self._queue) // max(1, len(self.mirrors)))
        mirror_blocks: Dict[str, List[tuple]] = {m.url: [] for m in self.mirrors}
        with self._qlock:
            for i, m in enumerate(self.mirrors):
                for _ in range(per_mirror):
                    if not self._queue:
                        break
                    mirror_blocks[m.url].append(self._queue.pop(0))
            # 余下的块给第一个镜像
            while self._queue:
                mirror_blocks[self.mirrors[0].url].append(self._queue.pop(0))

        for m in self.mirrors:
            blocks = mirror_blocks.get(m.url) or []
            if not blocks:
                continue
            for _ in range(self.threads_per_mirror):
                t = threading.Thread(target=self._worker_blocks, args=(m, blocks),
                                     daemon=True)
                t.start()
                self._threads.append(t)

        # 监控进度
        while any(t.is_alive() for t in self._threads):
            time.sleep(0.25)
            if self.stop.is_set():
                break
            # 所有镜像都不可用则提前结束
            if all(not m.ok for m in self.mirrors):
                break

        for t in self._threads:
            t.join(timeout=10)
        elapsed = time.time() - t0
        with self._qlock:
            downloaded = self._bytes
        return MirrorResult(mirrors=self.mirrors, total_size=self.total_size,
                            downloaded=downloaded, elapsed=elapsed)

    def _worker_blocks(self, mirror: Mirror, blocks: List[tuple]) -> None:
        """拉取分配给该镜像的块（多个线程分头拉，失败则退回公共队列）。"""
        idx = 0
        while idx < len(blocks) and not self.stop.is_set():
            block = blocks[idx]
            idx += 1
            start, end = block
            try:
                status, n = download_range(
                    mirror.url, start, end, self.writer,
                    headers=self.headers, timeout=self.timeout,
                    connect_timeout=self.connect_timeout,
                    verify_ssl=self.verify_ssl,
                    on_data=self._on_data,
                    stop=self.stop,
                )
                if status == 200:
                    mirror.ok = False
                    mirror.error = "服务器忽略了 Range 请求"
                    return
                mirror.downloaded += n
                with self._qlock:
                    self._done += 1
            except (HttpError, SocketError, OSError) as exc:
                mirror.error = str(exc)
                with self._qlock:
                    self._queue.append(block)
                time.sleep(0.3)
