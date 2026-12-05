"""多线程分段下载引擎。

要点：
* HEAD/Range 探测文件大小、是否支持断点续传（Accept-Ranges）、ETag；
* 支持 Range 时按连接数切分区间，多线程各自 seek 写入同一预分配文件；
* 不支持 Range 时退化为单连接流式下载；
* 断点续传：.tdmpart 文件 + .state.json 记录每个分片已完成字节；
* 全局限速采用令牌桶；每线程独立 Session、独立文件句柄，吞吐最大化；
* 仅依赖标准库 + requests。
"""
from __future__ import annotations

import os
import socket
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional
from urllib.parse import urlparse

import requests

try:  # urllib3 是 requests 的自带依赖
    import urllib3
except ImportError:  # pragma: no cover
    urllib3 = None

from models import (
    AppSettings,
    DownloadTask,
    Segment,
    SegmentStatus,
    TaskStatus,
    TaskStore,
    SettingsStore,
    unique_path,
)

# 网盘分享解析（可选依赖，缺失时自动降级）
try:
    import netdisk
    _NETDISK_AVAILABLE = True
except Exception:  # pragma: no cover
    netdisk = None  # type: ignore
    _NETDISK_AVAILABLE = False

# 原生套接字引擎（零第三方依赖，更快）；requests 引擎作为兼容回退
try:
    from rawhttp import (
        ConnectionInfo,
        HttpError as RawHttpError,
        KeepAliveConnection,
        RangeWriter,
        SocketError as RawSocketError,
        download_range as raw_download_range,
        download_range_keepalive,
        probe as raw_probe,
    )
    _RAW_AVAILABLE = True
except Exception:  # pragma: no cover
    _RAW_AVAILABLE = False


# --------------------------------------------------------------------------
# 高速连接适配器
# --------------------------------------------------------------------------
def _socket_options() -> List[tuple]:
    """TCP_NODELAY + 大接收缓冲，减少小延迟、提高单连接吞吐。"""
    opts = [(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)]
    try:
        opts.append((socket.SOL_SOCKET, socket.SO_RCVBUF, 8 * 1024 * 1024))
    except (OSError, AttributeError):  # pragma: no cover
        pass
    return opts


class _TunedAdapter(requests.adapters.HTTPAdapter):
    """HTTPAdapter + 自定义 socket 选项（requests 未暴露该参数）。"""

    def __init__(self, *args, **kwargs):
        self._socket_options = kwargs.pop("socket_options", None)
        super().__init__(*args, **kwargs)

    def init_poolmanager(self, connections, maxsize, block=False, **kwargs):
        if self._socket_options and urllib3 is not None:
            kwargs["socket_options"] = self._socket_options
            self.poolmanager = urllib3.PoolManager(
                num_pools=connections, maxsize=maxsize, block=block, **kwargs
            )
            return
        super().init_poolmanager(connections, maxsize, block=block, **kwargs)


# --------------------------------------------------------------------------
# 速度计量
# --------------------------------------------------------------------------
def pending_empty(pending: "deque") -> bool:
    """队列是否已空（线程局部判断用）。"""
    try:
        return len(pending) == 0
    except Exception:
        return True


class _KeepAlive:
    """伪线程对象：只为了让进度循环在镜像竞速期间保持运行。"""

    def __init__(self, event: threading.Event):
        self._event = event

    def is_alive(self) -> bool:
        return not self._event.is_set()

    def join(self, timeout=None) -> None:
        self._event.wait(timeout if timeout is not None else 0.2)


class SpeedMeter:
    """滑动窗口速度计算（基于累计字节 + 时间戳采样）。"""

    def __init__(self, window: float = 3.0):
        self.window = window
        self._samples: List[tuple[float, int]] = []
        self._lock = threading.Lock()
        self._total = 0

    def add(self, amount: int) -> None:
        if amount <= 0:
            return
        with self._lock:
            self._total += amount
            self._samples.append((time.monotonic(), self._total))
            cutoff = time.monotonic() - self.window
            while self._samples and self._samples[0][0] < cutoff:
                self._samples.pop(0)

    @property
    def speed(self) -> float:
        with self._lock:
            cutoff = time.monotonic() - self.window
            while self._samples and self._samples[0][0] < cutoff:
                self._samples.pop(0)
            if len(self._samples) < 2:
                return 0.0
            t0, b0 = self._samples[0]
            t1, b1 = self._samples[-1]
            dt = t1 - t0
            if dt <= 0.05:
                return 0.0
            return max(0.0, (b1 - b0) / dt)


# --------------------------------------------------------------------------
# 限速器
# --------------------------------------------------------------------------
class RateLimiter:
    """令牌桶限速器。limit_kb=0 表示不限速。"""

    def __init__(self, limit_kb: int = 0):
        self.limit_bytes = max(0, int(limit_kb)) * 1024
        self._tokens = float(self.limit_bytes)
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def update(self, limit_kb: int) -> None:
        with self._lock:
            self.limit_bytes = max(0, int(limit_kb)) * 1024
            self._tokens = min(self._tokens, float(self.limit_bytes))
            self._last = time.monotonic()

    def acquire(self, amount: int) -> None:
        if self.limit_bytes <= 0:
            return
        while True:
            with self._lock:
                now = time.monotonic()
                elapsed = now - self._last
                self._last = now
                self._tokens = min(float(self.limit_bytes), self._tokens + elapsed * self.limit_bytes)
                if self._tokens >= amount:
                    self._tokens -= amount
                    return
                deficit = amount - self._tokens
                wait = deficit / self.limit_bytes
            time.sleep(min(max(wait, 0.01), 0.5))


# --------------------------------------------------------------------------
# 事件
# --------------------------------------------------------------------------
@dataclass
class DownloadEvent:
    task_id: str
    status: str
    downloaded: int = 0
    total_size: int = 0
    speed: float = 0.0
    eta: float = 0.0
    error: str = ""


EventCallback = Callable[[DownloadEvent], None]


# --------------------------------------------------------------------------
# 单任务下载器
# --------------------------------------------------------------------------
class SegmentDownloader:
    """负责一个 DownloadTask 的实际下载。"""

    def __init__(
        self,
        task: DownloadTask,
        settings: AppSettings,
        limiter: Optional[RateLimiter] = None,
        on_event: Optional[EventCallback] = None,
        engine: Optional["Engine"] = None,
    ):
        self.task = task
        self.settings = settings
        self.limiter = limiter or RateLimiter(0)
        self.on_event = on_event
        self.engine = engine

        self._stop = threading.Event()      # 停止（取消）
        self._paused = threading.Event()    # 置位表示暂停
        self._paused.clear()                # 默认未暂停
        self._threads: List[threading.Thread] = []
        self._lock = threading.Lock()
        self._meter = SpeedMeter()
        self._seg_failures: Dict[int, int] = {}   # 分片跨线程重试轮数
        self._open_responses: List[requests.Response] = []  # 便于取消时中断
        self._slot_lock = threading.Lock()        # 自适应并发/冷却
        self._max_workers = 1
        self._active_slots = 0
        self._limit = 1
        self._cooldown_until = 0.0
        self._writer = None                       # 原生引擎的文件写入器
        self._native_bytes = 0
        self._native_limited = 0
        self._mirror_bytes = 0
        self._mirror_started = 0.0
        self._peak_speed = 0.0
        self._state_path = self.task.part_path.with_suffix(self.task.part_path.suffix + ".state.json")
        self._active = False
        # 网盘解析上下文（直链过期时可重新解析）
        self._netdisk_share = None
        self._netdisk_cookies = ""
        self._netdisk_timeout = 30.0
        self._sibling_tasks: List[DownloadTask] = []
        # 用户是否手动指定过文件名（网盘解析出的名字就不能覆盖了）
        self._filename_user_set = bool(task.filename) and not task.netdisk

    # ---- 对外控制 -------------------------------------------------------
    def pause(self) -> None:
        self._paused.set()
        self.task.status = TaskStatus.PAUSED.value
        self._emit()
    def resume(self) -> None:
        self._paused.clear()
        self.task.status = TaskStatus.DOWNLOADING.value
        self._emit()

    def cancel(self) -> None:
        self._stop.set()
        self._paused.clear()
        # 主动关闭正在进行的响应，让阻塞的读取立刻返回
        with self._lock:
            responses = list(self._open_responses)
        for resp in responses:
            try:
                resp.close()
            except Exception:
                pass

    @property
    def active(self) -> bool:
        return self._active

    def join(self, timeout: float = 30.0) -> None:
        """等待下载线程（含分片线程）退出，保证文件句柄释放。"""
        run = getattr(self, "run_thread", None)
        if run is not None:
            run.join(timeout)
        for t in list(self._threads):
            t.join(timeout)
        progress = getattr(self, "_progress_thread", None)
        if progress is not None:
            progress.join(timeout)

    # ---- 自适应并发 / 冷却 ----------------------------------------------
    def _acquire_slot(self) -> bool:
        """占用一个并发槽；被降速限制时等待。返回 False 表示已停止。"""
        while not self._stop.is_set():
            with self._slot_lock:
                if self._active_slots < self._limit:
                    self._active_slots += 1
                    return True
            time.sleep(0.2)
        return False

    def _release_slot(self) -> None:
        with self._slot_lock:
            self._active_slots = max(0, self._active_slots - 1)

    def _reduce_limit(self) -> None:
        """服务器限流（418/429/503）→ 砍半并发。"""
        with self._slot_lock:
            self._limit = max(1, self._limit // 2)

    def _grow_limit(self) -> None:
        """成功完成一个分片 → 恢复一个并发槽。"""
        with self._slot_lock:
            if self._limit < self._max_workers:
                self._limit += 1

    def _cooldown(self, seconds: float) -> None:
        with self._slot_lock:
            self._cooldown_until = max(self._cooldown_until, time.monotonic() + seconds)

    def _wait_cooldown(self) -> None:
        while not self._stop.is_set():
            with self._slot_lock:
                remaining = self._cooldown_until - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.25, remaining))

    # ---- 事件 -----------------------------------------------------------
    def _emit(self, error: str = "") -> None:
        if self.on_event is None:
            return
        ev = DownloadEvent(
            task_id=self.task.id,
            status=self.task.status,
            downloaded=self.task.downloaded,
            total_size=self.task.total_size,
            speed=self.task.speed,
            eta=self.task.eta,
            error=error or self.task.error,
        )
        try:
            self.on_event(ev)
        except Exception:
            pass

    # ---- HTTP 辅助 ------------------------------------------------------
    def _build_session(self) -> requests.Session:
        session = requests.Session()
        headers = {"User-Agent": self.task.user_agent or self.settings.user_agent}
        # 禁用压缩：解压会消耗 CPU，下载大文件时得不偿失
        headers["Accept-Encoding"] = "identity"
        headers.update(self.task.headers or {})
        if self.task.referer:
            headers["Referer"] = self.task.referer
        if self.task.cookies:
            headers["Cookie"] = self.task.cookies
        session.headers.update(headers)
        session.verify = self.settings.verify_ssl

        # 连接池按连接数开大，避免多线程抢池 / 重复建连
        pool = max(self.settings.max_connections, self.task.connections) + 8
        adapter = _TunedAdapter(
            pool_connections=pool, pool_maxsize=pool, socket_options=_socket_options()
        )
        session.mount("http://", adapter)
        session.mount("https://", adapter)

        proxy = self.task.proxy
        if not proxy and self.settings.proxy_enabled and self.settings.proxy_host:
            auth = ""
            if self.settings.proxy_user:
                auth = f"{self.settings.proxy_user}:{self.settings.proxy_pass}@"
            scheme = self.settings.proxy_type or "http"
            proxy = f"{scheme}://{auth}{self.settings.proxy_host}:{self.settings.proxy_port}"
        if proxy:
            session.proxies.update({"http": proxy, "https": proxy})
        return session

    def _build_worker_session(self) -> requests.Session:
        """工作线程专用 Session：大连接池 + socket 调优。

        每个工作线程持有独立 Session（独立连接池，无跨线程锁竞争），
        池内连接会被该线程反复复用，避免每个分片重建 TLS 握手。
        """
        session = requests.Session()
        headers = {"User-Agent": self.task.user_agent or self.settings.user_agent}
        headers["Accept-Encoding"] = "identity"
        headers.update(self.task.headers or {})
        if self.task.referer:
            headers["Referer"] = self.task.referer
        if self.task.cookies:
            headers["Cookie"] = self.task.cookies
        session.headers.update(headers)
        session.verify = self.settings.verify_ssl

        pool = max(self.settings.max_connections, self.task.connections) + 16
        adapter = _TunedAdapter(
            pool_connections=pool, pool_maxsize=pool, socket_options=_socket_options()
        )
        session.mount("http://", adapter)
        session.mount("https://", adapter)

        proxy = self.task.proxy
        if not proxy and self.settings.proxy_enabled and self.settings.proxy_host:
            auth = ""
            if self.settings.proxy_user:
                auth = f"{self.settings.proxy_user}:{self.settings.proxy_pass}@"
            scheme = self.settings.proxy_type or "http"
            proxy = f"{scheme}://{auth}{self.settings.proxy_host}:{self.settings.proxy_port}"
        if proxy:
            session.proxies.update({"http": proxy, "https": proxy})
        return session

    # ---- 原生引擎辅助 ---------------------------------------------------
    def _use_native(self) -> bool:
        """是否使用原生套接字引擎。代理场景下回退到 requests。"""
        if not (_RAW_AVAILABLE and self.task.native_engine and self.settings.native_engine):
            return False
        if self.task.proxy or (self.settings.proxy_enabled and self.settings.proxy_host):
            return False   # 原生引擎暂不支持代理
        return True

    def _native_headers(self) -> Dict[str, str]:
        h: Dict[str, str] = {}
        if self.task.user_agent or self.settings.user_agent:
            h["User-Agent"] = self.task.user_agent or self.settings.user_agent
        if self.task.referer:
            h["Referer"] = self.task.referer
        if self.task.cookies:
            h["Cookie"] = self.task.cookies
        h.update(self.task.headers or {})
        return h

    def _probe_native(self) -> Dict[str, object]:
        """用原生引擎探测。"""
        timeout = max(float(self.settings.socket_timeout), 30.0)
        return raw_probe(
            self.task.url,
            headers=self._native_headers(),
            timeout=timeout,
            connect_timeout=max(min(15.0, timeout), 20.0),
            verify_ssl=self.settings.verify_ssl,
        )

    def _probe(self, session: requests.Session) -> Dict[str, object]:
        """探测大小/是否支持 Range/校验信息。

        先试 HEAD（最省流量）；HEAD 被限流/拒绝时立刻改用 Range 探测，
        不再傻等超时。
        """
        info: Dict[str, object] = {
            "size": 0,
            "ranges": False,
            "etag": "",
            "last_modified": "",
            "content_disposition": "",
        }
        url = self.task.url
        timeout = self.settings.socket_timeout
        try:
            resp = session.head(url, timeout=timeout, allow_redirects=True)
            code = resp.status_code
            if code in (418, 429, 503):
                self._cooldown(5.0)   # 服务器限流：先退避
            if code < 400:
                try:
                    info["size"] = int(resp.headers.get("Content-Length") or 0)
                except ValueError:
                    info["size"] = 0
                info["ranges"] = resp.headers.get("Accept-Ranges", "").lower() == "bytes"
                info["etag"] = resp.headers.get("ETag", "")
                info["last_modified"] = resp.headers.get("Last-Modified", "")
                info["content_disposition"] = resp.headers.get("Content-Disposition", "")
            resp.close()
        except requests.RequestException:
            pass

        if not info["size"] or not info["ranges"]:
            # 用 Range 请求做二次探测（很多服务器 HEAD 不返回长度/被拦）
            try:
                resp = session.get(
                    url,
                    headers={"Range": "bytes=0-0"},
                    stream=True,
                    timeout=timeout,
                    allow_redirects=True,
                )
                if resp.status_code == 206:
                    info["ranges"] = True
                    cr = resp.headers.get("Content-Range", "")
                    if "/" in cr:
                        try:
                            info["size"] = int(cr.rsplit("/", 1)[1])
                        except ValueError:
                            pass
                    info["etag"] = resp.headers.get("ETag", "") or str(info["etag"])
                    info["last_modified"] = resp.headers.get("Last-Modified", "") or str(info["last_modified"])
                    info["content_disposition"] = resp.headers.get("Content-Disposition", "") or str(info["content_disposition"])
                elif resp.status_code == 200:
                    info["ranges"] = False
                    try:
                        info["size"] = int(resp.headers.get("Content-Length") or 0)
                    except ValueError:
                        info["size"] = 0
                    info["content_disposition"] = resp.headers.get("Content-Disposition", "") or str(info["content_disposition"])
                resp.close()
            except requests.RequestException:
                pass
        return info

    # ---- 分片规划 -------------------------------------------------------
    def _plan_segments(self, total_size: int, connections: int,
                       chunk_mb: int = 0) -> List[Segment]:
        connections = max(1, min(connections, self.settings.max_connections))
        if chunk_mb > 0:
            # 用探测出的最优片大小：片数 = 总大小/片大小（再保证 ≥ 连接数）
            want = max(1, total_size // (chunk_mb * 1024 * 1024))
            n = max(connections, want)
        else:
            # 过度订阅：切成比连接数更多的小片（每片不小于 2MB），
            # 快线程能领走更多小片、慢线程不会拖成"长尾"。
            n = connections
            if total_size > 0:
                n = max(connections, min(connections * 4,
                                        total_size // (2 * 1024 * 1024) or 1))
                while n > 1 and total_size // n == 0:
                    n -= 1
        chunk = total_size // n if total_size else 0
        segments: List[Segment] = []
        for i in range(n):
            start = i * chunk
            end = (start + chunk - 1) if i < n - 1 else total_size - 1
            if start > end:
                continue
            segments.append(Segment(index=i, start=start, end=end))
        return segments

    def _probe_optimal_chunk(self, total_size: int,
                             cands_mb: List[int]) -> int:
        """探测这个源的最优"每片大小"（MB）。

        实测 hf-mirror 大文件：4MB 片 2.80MB/s，1-2MB 片只有 0.67-1.43MB/s。
        分片太小 → 请求数暴增、服务端排队；太大 → 长尾明显。
        """
        if len(cands_mb) <= 1:
            return cands_mb[0] if cands_mb else 4
        best = cands_mb[0]
        best_speed = -1.0
        try:
            for mb in cands_mb:
                speed = self._sample_speed(4, total_size, block_mb=mb,
                                           timeout=12.0)
                if speed > best_speed:
                    best_speed = speed
                    best = mb
        except Exception:
            return cands_mb[0]
        return best

    def _probe_optimal_concurrency(self, total_size: int,
                                   candidates: List[int]) -> int:
        """探测这个源的最优并发数。

        不同源的最优并发差别巨大（实测 hf-mirror 的大文件：
        8 连接 2.80MB/s，16 连接只有 0.67MB/s；连接开太多反而被服务端降速）。
        所以先用少量样本实测几个并发档位，选最快的那个再正式下载。

        探测本身要**快**：只取 2MB 样本、最多测 3 档，总耗时控制在 ~10 秒内，
        否则会把本该用于下载的时间吃掉（实测探测过久会导致 0 字节）。
        """
        if len(candidates) <= 1:
            return candidates[0] if candidates else 1
        # 只保留最有代表性的几档，且相邻档位跨度不要太小
        picks: List[int] = []
        for n in candidates:
            if not picks or n >= picks[-1] * 2:
                picks.append(n)
            if len(picks) >= 3:
                break
        if len(picks) < 2:
            picks = candidates[:2]

        best_n = picks[-1]
        best_speed = -1.0
        try:
            for n in picks:
                speed = self._sample_speed(n, total_size, block_mb=2,
                                           timeout=12.0)
                if speed > best_speed:
                    best_speed = speed
                    best_n = n
        except Exception:
            return picks[-1]
        return best_n

    def _sample_speed(self, nconn: int, total_size: int,
                      block_mb: int = 4, timeout: float = 30.0) -> float:
        """用 nconn 条连接取样一小段，返回 MB/s。"""
        import os
        import shutil as _sh
        import tempfile
        import threading as _th
        import time as _t

        from rawhttp import ConnectionInfo, KeepAliveConnection
        from rawhttp import download_range_keepalive

        tmp = tempfile.mkdtemp(prefix="tdm_conc_")
        try:
            w = RangeWriter(os.path.join(tmp, "s.bin"), total_size)
            w.open()
            got = [0] * nconn
            t0 = _t.monotonic()

            def work(i):
                ka = KeepAliveConnection(ConnectionInfo(
                    url=self.task.url, method="GET",
                    headers=self._native_headers(),
                    timeout=timeout, connect_timeout=12.0,
                    verify_ssl=self.settings.verify_ssl))
                s = i * block_mb * 1024 * 1024
                e = min(s + block_mb * 1024 * 1024 - 1, total_size - 1)
                try:
                    st, cnt = download_range_keepalive(ka, s, e, w, timeout=timeout)
                    got[i] = cnt
                except Exception:
                    pass
                ka.close()

            ts = [_th.Thread(target=work, args=(i,), daemon=True)
                  for i in range(nconn)]
            for t in ts:
                t.start()
            for t in ts:
                t.join(timeout=timeout + 5)
            dt = max(0.001, _t.monotonic() - t0)
            return sum(got) / dt / 1e6
        finally:
            try:
                w.close()
            except Exception:
                pass
            _sh.rmtree(tmp, ignore_errors=True)

    def _load_state(self) -> bool:
        """读取续传状态。返回 True 表示可继续已有分片。"""
        if not self._state_path.exists():
            return False
        try:
            import json

            with open(self._state_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            return False
        if data.get("etag") and self.task.etag and data["etag"] != self.task.etag:
            return False
        if data.get("last_modified") and self.task.last_modified and data["last_modified"] != self.task.last_modified:
            return False
        segments = data.get("segments") or []
        if not segments:
            return False
        self.task.segments = [Segment.from_dict(s) for s in segments]
        return True

    def _save_state(self) -> None:
        try:
            import json

            tmp = self._state_path.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "etag": self.task.etag,
                        "last_modified": self.task.last_modified,
                        "total_size": self.task.total_size,
                        "segments": [s.to_dict() for s in self.task.segments],
                    },
                    fh,
                )
            os.replace(tmp, self._state_path)
        except Exception:
            pass

    # ---- 网盘分享解析 ----------------------------------------------------
    def _resolve_netdisk(self) -> Optional[List[Dict[str, object]]]:
        """如果是网盘分享链接，先解析成直链。

        返回 None 表示"不是网盘链接"（走普通直链流程）；
        返回列表表示解析出的文件列表（每个元素是一份下载参数）。
        """
        if not _NETDISK_AVAILABLE or netdisk is None:
            return None
        text = self.task.share_url or self.task.url
        try:
            share = netdisk.identify(text)
        except Exception:
            return None
        if not share.is_netdisk:
            return None

        # 标记任务类型（供界面显示 + 持久化）
        self.task.netdisk = share.provider
        if share.code and not self.task.share_code:
            self.task.share_code = share.code

        cookies = self.settings.netdisk_cookie_for(share.provider)
        timeout = float(self.settings.netdisk_timeout)

        # 直链有时效（几秒~几分钟），下载中途可能过期 → 允许重新解析
        self._netdisk_share = share
        self._netdisk_cookies = cookies
        self._netdisk_timeout = timeout

        links = self._do_resolve(share, cookies, timeout)
        if not links:
            raise netdisk.NetdiskError("网盘解析未返回任何文件")
        return links

    def _do_resolve(self, share, cookies: str, timeout: float) -> List[Dict[str, object]]:
        """调用网盘解析器（可能被重试，失败时抛 NetdiskError）。"""
        try:
            provider = netdisk.get_provider(share, cookies=cookies, timeout=timeout)
            link = provider.resolve()
        except netdisk.NetdiskError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise netdisk.NetdiskError(f"网盘解析异常: {type(exc).__name__}: {exc}") from exc

        out: List[Dict[str, object]] = []
        all_links = [link] + list(link.files)
        for dl in all_links:
            out.append({
                "url": dl.url,
                "filename": dl.filename,
                "size": dl.size,
                "headers": dict(dl.headers),
                "cookies": dl.cookies or cookies,
                "referer": dl.referer,
                "user_agent": dl.user_agent,
            })
        return out

    def _apply_netdisk_link(self, item: Dict[str, object]) -> None:
        """把解析出的直链参数写进任务（供后续探测/下载使用）。"""
        self.task.url = str(item.get("url") or "")
        self.task.headers.update(item.get("headers") or {})
        if item.get("cookies"):
            self.task.cookies = str(item["cookies"])
        if item.get("referer"):
            self.task.referer = str(item["referer"])
        if item.get("user_agent"):
            self.task.user_agent = str(item["user_agent"])
        name = str(item.get("filename") or "").strip()
        if name:
            from models import sanitize_filename

            # 网盘给出的文件名优先（add_task 时可能已用 URL 片段占位）
            # 但用户手动指定过文件名时不覆盖
            if not self._filename_user_set:
                self.task.filename = sanitize_filename(name.replace("/", "_"), "download.bin")
        size = int(item.get("size") or 0)
        if size > 0:
            self.task.total_size = size

    def _dedupe_filename(self) -> None:
        """解析出文件名后，检查是否与已有任务重名 → 加 (1) 后缀。"""
        if not self.task.filename:
            return
        engine = getattr(self, "engine", None)
        if engine is None:
            return
        try:
            existing = {t.filename for t in engine.tasks.values() if t.id != self.task.id}
        except Exception:
            return
        if self.task.filename not in existing:
            return
        stem = Path(self.task.filename).stem
        suffix = Path(self.task.filename).suffix
        i = 1
        while f"{stem} ({i}){suffix}" in existing:
            i += 1
        self.task.filename = f"{stem} ({i}){suffix}"

    def _spawn_sibling_tasks(self, items: List[Dict[str, object]]) -> None:
        """目录分享：把其余文件复制成兄弟任务，交给 Engine 排队。"""
        if not items:
            return
        engine = getattr(self, "engine", None)
        if engine is None:
            return
        from models import sanitize_filename

        spawned: List[DownloadTask] = []
        for item in items:
            try:
                name = sanitize_filename(
                    str(item.get("filename") or "download.bin").replace("/", "_"),
                    "download.bin")
                task = DownloadTask(
                    url=str(item.get("url") or ""),
                    filename=name,
                    save_dir=self.task.save_dir or self.settings.default_dir,
                    status=TaskStatus.QUEUED.value,
                    total_size=int(item.get("size") or 0),
                    connections=self.task.connections,
                    headers=dict(item.get("headers") or {}),
                    cookies=str(item.get("cookies") or ""),
                    referer=str(item.get("referer") or ""),
                    user_agent=str(item.get("user_agent") or ""),
                    category=self.task.category,
                    netdisk=self.task.netdisk,
                    share_code=self.task.share_code,
                    share_url=self.task.share_url,
                    resume=True,
                )
                engine.add_task(task)
                spawned.append(task)
            except Exception:
                continue
        self._sibling_tasks.extend(spawned)
        if spawned:
            try:
                engine.save_tasks()
            except Exception:
                pass
            # 兄弟任务立即开跑（引擎内部有并发上限，会排队）
            for task in spawned:
                try:
                    engine.start(task.id)
                except Exception:
                    continue

    # ---- 主流程 ---------------------------------------------------------
    def run(self) -> None:
        self._active = True
        self._stop.clear()
        self._paused.clear()
        self.task.status = TaskStatus.CONNECTING.value
        self._emit()

        session = self._build_session()
        try:
            # 网盘分享链接：先换成直链（可能返回多个文件）
            netdisk_files = self._resolve_netdisk()
            if netdisk_files:
                if len(netdisk_files) > 1 and self.task.filename:
                    # 目录分享 + 指定了文件名 → 只下匹配的那个
                    wanted = self.task.filename.strip().lower()
                    hit = [f for f in netdisk_files
                           if str(f.get("filename", "")).strip().lower().endswith(wanted)]
                    netdisk_files = hit or netdisk_files[:1]
                self._apply_netdisk_link(netdisk_files[0])
                # 同一分享的其余文件 → 复制成兄弟任务
                self._spawn_sibling_tasks(netdisk_files[1:])
                # 文件名可能在解析后才确定 → 补一次同名检查
                self._dedupe_filename()

            # 探测可能被限流/超时：退避重试。
            # 服务器明确答复"不支持 Range"（size 已知且 ranges=False）时立即停止重试。
            native = self._use_native()
            urls = self._collect_mirrors()

            # 多源时先测速选最快的（同一文件不同源速度差 10 倍很常见）
            if len(urls) > 1 and self.settings.auto_pick_source:
                picked = self._pick_fastest_source(urls)
                if picked and picked != self.task.url:
                    self.task.url = picked
                    self.task.segments = []
                    urls = [picked]

            info: Dict[str, object] = {"size": 0, "ranges": False}
            for attempt in range(3):
                if native:
                    info = self._probe_native()
                else:
                    info = self._probe(session)
                size = int(info.get("size") or 0)
                if size > 0:
                    break                       # 已拿到大小（无论是否支持 Range）
                if info.get("ranges"):
                    break                       # 支持 Range 但长度未知
                if attempt < 2:
                    time.sleep(2.0 * (attempt + 1))
            total_size = int(info["size"] or 0)
            self.task.etag = str(info["etag"] or "")
            self.task.last_modified = str(info["last_modified"] or "")
            self.task.supports_ranges = bool(info["ranges"])

            if not self.task.filename:
                from models import guess_filename

                self.task.filename = guess_filename(self.task.url, str(info["content_disposition"] or ""))
            if not self.task.filename:
                self.task.filename = "download.bin"

            if not self.task.save_dir:
                self.task.save_dir = self.settings.default_dir

            Path(self.task.save_dir).mkdir(parents=True, exist_ok=True)
            self.task.total_size = total_size
            self.task.status = TaskStatus.DOWNLOADING.value
            self._emit()

            resumed = False
            if self.task.resume and self.task.part_path.exists() and total_size > 0:
                resumed = self._load_state()

            if total_size > 0 and self.task.supports_ranges:
                chunk_mb = 0
                if not resumed or not self.task.segments:
                    self.task.segments = self._plan_segments(
                        total_size, self.task.connections, chunk_mb)
                    self.task.downloaded = 0
                with self._slot_lock:
                    self._max_workers = self.task.connections
                    self._limit = self._max_workers
                self._ensure_part_file(total_size)

                # 多镜像竞速：优先尝试（能突破单源限速）
                mirror_urls = self._collect_mirrors()
                if len(mirror_urls) > 1 and native:
                    done = self._run_mirror_race(total_size, mirror_urls)
                    if done:
                        self._finalize()
                        return
                    # 竞速失败 → 退回单源分段

                if native:
                    self._run_parallel_native(total_size)
                else:
                    self._run_parallel(session)
            else:
                # 单连接（不支持 Range）：失败退避重试，每次从头重下
                max_tries = self.settings.retry_count + 1
                last_exc: Optional[Exception] = None
                for attempt in range(max_tries):
                    try:
                        self._run_single_stream(session)
                        last_exc = None
                        break
                    except requests.RequestException as exc:
                        last_exc = exc
                        if attempt >= max_tries - 1 or self._stop.is_set():
                            break
                        time.sleep(2.0 * (attempt + 1))
                if last_exc is not None:
                    raise last_exc

            if self._stop.is_set():
                self.task.status = TaskStatus.CANCELED.value
                self._emit()
                return

            if self.task.downloaded < total_size > 0:
                # 未完成则保留 .part 供续传
                self.task.status = TaskStatus.PAUSED.value
                self._save_state()
                self._emit()
                return

            self._finalize()
        except Exception as exc:  # noqa: BLE001
            self.task.status = TaskStatus.FAILED.value
            self.task.error = f"{type(exc).__name__}: {exc}"
            self._emit(self.task.error)
        finally:
            self._active = False
            try:
                session.close()
            except Exception:
                pass

    def _ensure_part_file(self, total_size: int) -> None:
        """准备 .part 文件。

        注意：**不做预分配**。实测预分配 1.9GB 文件要 4.9 秒，
        会白白拖慢启动（大盘文件更明显）。文件改为"边下边长"，
        最终完成时再补齐到目标大小。
        但必须**先创建空文件**，否则续传时判断不到 .part 的存在。
        """
        path = self.task.part_path
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            with open(path, "wb"):
                pass

    # ---- 多镜像竞速 -----------------------------------------------------
    def _collect_mirrors(self) -> List[str]:
        """收集主地址 + 任务镜像 + 全局镜像（去重）。"""
        urls: List[str] = []
        for u in [self.task.url] + list(self.task.mirrors or []) + self.settings.mirror_list():
            u = (u or "").strip()
            if u and u not in urls:
                urls.append(u)
        return urls

    def _pick_fastest_source(self, urls: List[str]) -> Optional[str]:
        """多个候选源时，实测速度选最快的那个。

        同一个文件换个源速度可能差 10 倍（实测 modelscope 11MB/s vs
        hf-mirror 0.5MB/s），所以下载前先测速再选源。
        """
        if len(urls) <= 1:
            return urls[0] if urls else None
        try:
            from sources import SourcePicker
        except Exception:
            return urls[0]
        try:
            picker = SourcePicker()
            best = picker.pick(urls)
            if best and best.ok:
                return best.url
        except Exception:
            pass
        return urls[0]

    def _run_mirror_race(self, total_size: int, urls: List[str]) -> bool:
        """多镜像竞速下载。成功返回 True（文件已完整）。"""
        try:
            from mirror import MirrorRacer, probe_mirrors
        except Exception:
            return False

        headers = self._native_headers()
        timeout = max(float(self.settings.socket_timeout), 30.0)
        connect_timeout = max(min(15.0, timeout), 20.0)

        mirrors = probe_mirrors(urls, headers=headers, timeout=timeout,
                                connect_timeout=connect_timeout,
                                verify_ssl=self.settings.verify_ssl)
        usable = [m for m in mirrors if m.usable and m.size == total_size]
        if len(usable) < 2:
            return False    # 镜像不足两个或大小不一致 → 退回单源

        self.task.status = TaskStatus.DOWNLOADING.value
        self._emit()

        writer = RangeWriter(str(self.task.part_path), total_size)
        self._writer = writer
        try:
            # 不预分配（避免大文件初始化卡顿），文件边下边长
            self._ensure_part_file(total_size)
            writer.open()
        except OSError:
            writer.close()
            return False

        self._mirror_bytes = 0
        self._mirror_started = time.monotonic()

        def on_progress(n: int) -> None:
            self._mirror_bytes += n
            self._meter.add(n)

        racer = MirrorRacer(
            writer, usable, total_size,
            blocks=self.settings.mirror_blocks,
            headers=headers, timeout=timeout, connect_timeout=connect_timeout,
            verify_ssl=self.settings.verify_ssl,
            threads_per_mirror=self.settings.mirror_threads,
            on_progress=on_progress, stop=self._stop,
        )

        # 进度线程（依赖 self._threads 存活）
        self._threads = []
        keeper = threading.Event()
        self._threads.append(_KeepAlive(keeper))
        progress = threading.Thread(target=self._progress_loop, daemon=True)
        progress.start()
        self._progress_thread = progress

        try:
            result = racer.run()
        finally:
            keeper.set()
            writer.close()
            self._writer = None

        with self._lock:
            self.task.downloaded = result.downloaded
        self._meter = SpeedMeter()
        if result.downloaded >= total_size:
            self.task.downloaded = total_size
            return True
        # 没下完 → 保留已下数据，交给单源模式续传
        return False

    # ---- 并行分段 -------------------------------------------------------
    def _run_parallel_native(self, total_size: int) -> None:
        """原生引擎并行分段：每线程一个 socket，互不干扰。

        **直接开满 + 快速换连接**（实测 hf-mirror 10GB 文件：
        固定 64 连接 8.21MB/s > 自适应 5.28MB/s）。

        服务端随机放行：连接多 = 被放行的机会多。
        卡住的连接不是降并发，而是**快速丢掉重连**（见 _download_segment_native
        的停滞检测与重试），让新连接去碰运气。
        """
        self.task.downloaded = sum(s.downloaded for s in self.task.segments)
        self._emit()

        pending: deque = deque()
        for seg in self.task.segments:
            if seg.finished:
                seg.status = SegmentStatus.DONE.value
                continue
            pending.append(seg)

        writer = RangeWriter(str(self.task.part_path), total_size)
        self._writer = writer
        try:
            # 不预分配（避免大文件初始化卡顿），文件边下边长
            # 但要先建出空文件，否则续传判断不到 .part 的存在
            self._ensure_part_file(total_size)
            writer.open()
        except OSError:
            writer.close()
            self._writer = None
            raise

        self._threads = []
        target_threads = max(1, min(self.task.connections, len(pending) or 1))

        # 直接开满连接（并发多 = 被服务端放行的机会多）
        for _ in range(target_threads):
            t = threading.Thread(target=self._worker_pool_native, args=(pending,),
                                 daemon=True)
            t.start()
            self._threads.append(t)

        progress = threading.Thread(target=self._progress_loop, daemon=True)
        progress.start()
        self._progress_thread = progress

        # 运行时监控（仅统计，不再增删线程）
        self._adaptive_monitor(target_threads, pending)

        progress = threading.Thread(target=self._progress_loop, daemon=True)
        progress.start()
        self._progress_thread = progress

        # 运行时自适应：监测吞吐，动态增减线程
        self._adaptive_monitor(target_threads, pending)

        for t in self._threads:
            while t.is_alive():
                t.join(timeout=0.2)
                if self._stop.is_set():
                    self._paused.clear()

        self._paused.set()
        with self._lock:
            self.task.downloaded = sum(s.downloaded for s in self.task.segments)
        self._save_state()
        self.task.speed = 0.0
        self.task.eta = 0.0
        self._emit()
        try:
            writer.close()
        except Exception:
            pass
        self._writer = None

    def _adaptive_monitor(self, target_threads: int, pending: "deque") -> None:
        """监控吞吐，在并发梯度之外**补**线程（不杀线程）。

        服务端随机放行时，连接多是"备用"，快的那组自然会多拿分片。
        """
        if not self.settings.auto_concurrency:
            return
        last_bytes = 0
        last_t = time.monotonic()
        while any(t.is_alive() for t in self._threads) and not self._stop.is_set():
            time.sleep(2.0)
            now = time.monotonic()
            with self._lock:
                cur_bytes = self.task.downloaded
            dt = max(0.001, now - last_t)
            speed = (cur_bytes - last_bytes) / dt
            last_bytes, last_t = cur_bytes, now
            if speed > self._peak_speed:
                self._peak_speed = speed

    def _shutdown_extra_threads(self, keep: int) -> None:
        """砍并发：让多余的线程自己退出（它们领不到分片就会结束）。"""
        with self._slot_lock:
            self._limit = max(1, keep)
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            alive = sum(1 for t in self._threads if t.is_alive())
            if alive <= keep:
                break
            time.sleep(0.2)

        progress = threading.Thread(target=self._progress_loop, daemon=True)
        progress.start()
        self._progress_thread = progress

        for t in self._threads:
            while t.is_alive():
                t.join(timeout=0.2)
                if self._stop.is_set():
                    self._paused.clear()

        self._paused.set()
        with self._lock:
            self.task.downloaded = sum(s.downloaded for s in self.task.segments)
        self._save_state()
        self.task.speed = 0.0
        self.task.eta = 0.0
        self._emit()
        try:
            writer.close()
        except Exception:
            pass
        self._writer = None

    def _worker_pool_native(self, pending: "deque") -> None:
        """原生引擎工作线程：循环领取小片。

        每个线程持有一条 keep-alive 连接，跨分片复用（省掉反复 TLS 握手）。
        """
        headers = self._native_headers()
        timeout = max(float(self.settings.socket_timeout), 30.0)
        connect_timeout = max(min(15.0, timeout), 20.0)
        ka = KeepAliveConnection(ConnectionInfo(
            url=self.task.url, method="GET", headers=headers,
            timeout=timeout, connect_timeout=connect_timeout,
            verify_ssl=self.settings.verify_ssl,
        ))
        try:
            while not self._stop.is_set():
                # 暂停：所有线程停在原地等待，恢复后继续（不退出，保持下载器存活）
                while self._paused.is_set() and not self._stop.is_set():
                    time.sleep(0.05)
                if self._stop.is_set():
                    return
                try:
                    seg = pending.popleft()
                except IndexError:
                    return
                if self._download_segment_native(seg, ka):
                    # 暂停导致中断 → 放回队列，恢复后重新领取
                    if seg.status == SegmentStatus.PENDING.value and not self._stop.is_set():
                        pending.append(seg)
                    continue
                rounds = self._seg_failures.get(seg.index, 0) + 1
                self._seg_failures[seg.index] = rounds
                if rounds >= 2 or self._stop.is_set():
                    pending.clear()
                    return
                pending.append(seg)
                time.sleep(0.5)
        finally:
            try:
                ka.close()
            except Exception:
                pass

    # ---- 并行分段 -------------------------------------------------------
    def _run_parallel(self, session: requests.Session) -> None:
        total_size = self.task.total_size
        self.task.downloaded = sum(s.downloaded for s in self.task.segments)
        self._emit()

        # 待领小片队列：线程数 = 连接数，小片数 ≥ 线程数
        pending: deque = deque()
        for seg in self.task.segments:
            if seg.finished:
                seg.status = SegmentStatus.DONE.value
                continue
            pending.append(seg)

        self._threads = []
        thread_count = max(1, min(self.task.connections, len(pending) or 1))
        for _ in range(thread_count):
            t = threading.Thread(target=self._worker_pool, args=(session, pending), daemon=True)
            t.start()
            self._threads.append(t)

        # 进度线程
        progress = threading.Thread(target=self._progress_loop, daemon=True)
        progress.start()
        self._progress_thread = progress

        # 等待所有分片线程真正退出（文件句柄随之关闭）
        for t in self._threads:
            while t.is_alive():
                t.join(timeout=0.2)
                if self._stop.is_set():
                    self._paused.clear()

        self._paused.set()
        self.task.downloaded = sum(s.downloaded for s in self.task.segments)
        self._save_state()
        self.task.speed = 0.0
        self.task.eta = 0.0
        self._emit()

    def _worker_pool(self, _probe_session: requests.Session, pending: "deque") -> None:
        """工作线程：独立 Session（独立连接池，无锁竞争），循环领取小片。"""
        session = self._build_worker_session()
        try:
            while not self._stop.is_set():
                try:
                    seg = pending.popleft()
                except IndexError:
                    return
                if self._download_segment(session, seg):
                    self._grow_limit()   # 成功一个分片，恢复一个并发槽
                    continue
                # 分片在本线程重试耗尽：换线程/换连接再给一轮机会，
                # 同一分片连续失败到上限才判整个任务失败
                rounds = self._seg_failures.get(seg.index, 0) + 1
                self._seg_failures[seg.index] = rounds
                if rounds >= 2 or self._stop.is_set():
                    pending.clear()
                    return
                pending.append(seg)
                time.sleep(0.5)
        finally:
            try:
                session.close()
            except Exception:
                pass

    def _download_segment(self, session: requests.Session, seg: Segment) -> bool:
        """下载一个分片。成功返回 True，彻底失败返回 False。"""
        if self._use_native():
            return self._download_segment_native(seg)
        return self._download_segment_requests(session, seg)

    def _download_segment_native(self, seg: Segment,
                                 ka=None) -> bool:
        """原生套接字引擎下载一个分片：直连 socket，收到即落盘。

        服务端随机放行时，卡住的连接要**快速换新**而不是干等：
        读超时（默认 8 秒，比之前短）→ 丢掉连接 → 重新请求同一区间，
        新连接可能立刻被放行。
        """
        attempts = 0
        # 连接数多时服务端会排队，握手要更宽容；但重试次数要多（换连接碰运气）
        max_attempts = max(self.settings.retry_count + 1, 8)
        timeout = max(float(self.settings.socket_timeout), 30.0)
        connect_timeout = max(min(15.0, timeout), 20.0)
        headers = self._native_headers()
        writer = self._writer
        if writer is None:
            return False

        while not self._stop.is_set():
            while self._paused.is_set() and not self._stop.is_set():
                time.sleep(0.05)
            if self._stop.is_set():
                return True

            position = seg.start + seg.downloaded
            if position > seg.end:
                seg.status = SegmentStatus.DONE.value
                return True

            # 暂停后恢复：从新的位置重新发起 Range 请求
            seg.status = SegmentStatus.DOWNLOADING.value
            if not self._acquire_slot():
                return True
            try:
                if ka is not None:
                    # 读超时设短一点（停滞检测）：卡住的连接快速换新
                    stall = float(self.settings.stall_timeout)
                    ka.set_read_timeout(stall)
                    status, n = download_range_keepalive(
                        ka, position, seg.end, writer,
                        headers=headers, timeout=timeout,
                        verify_ssl=self.settings.verify_ssl,
                        on_data=self._on_native_data,
                        stop=self._stop,
                        pause_check=self._is_paused,
                        stall_timeout=stall,
                    )
                else:
                    status, n = raw_download_range(
                        self.task.url, position, seg.end, writer,
                        headers=headers, timeout=timeout,
                        connect_timeout=connect_timeout,
                        verify_ssl=self.settings.verify_ssl,
                        on_data=self._on_native_data,
                        stop=self._stop,
                        pause_check=self._is_paused,
                    )
                if status == 200:
                    # 服务器忽略 Range：整个文件重下（单片模式下不安全），
                    # 标记失败并交给上层用单连接流式兜底
                    seg.downloaded = 0
                    seg.status = SegmentStatus.FAILED.value
                    self.task.status = TaskStatus.FAILED.value
                    self.task.error = "服务器忽略了 Range 请求，无法分段下载"
                    self._emit(self.task.error)
                    return False
                seg.downloaded += n
                if self._is_paused():
                    # 暂停：保留已下数据，连接关闭后重新请求会从新位置续传
                    seg.status = SegmentStatus.PENDING.value
                    return True
                seg.status = SegmentStatus.DONE.value
                self._grow_limit()
                return True
            except (RawHttpError, RawSocketError, OSError) as exc:
                attempts += 1
                seg.error = str(exc)
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if status in (418, 429, 503):
                    self._cooldown(min(20.0, 2.0 * attempts))
                    self._reduce_limit()
                if attempts >= max_attempts or self._stop.is_set():
                    seg.status = SegmentStatus.FAILED.value
                    self.task.status = TaskStatus.FAILED.value
                    self.task.error = f"分片 {seg.index + 1} 失败: {exc}"
                    self._emit(self.task.error)
                    return False
                time.sleep(min(0.5 * attempts, 3.0))
            finally:
                self._release_slot()
        return True

    def _is_paused(self) -> bool:
        return self._paused.is_set()

    def _on_native_data(self, n: int) -> None:
        """原生引擎的数据回调：累加字节 + 令牌桶限速（每 64KB 结算一次）。"""
        self._native_bytes += n
        pending = self._native_bytes - self._native_limited
        if pending >= 64 * 1024:
            self._native_limited = self._native_bytes
            self.limiter.acquire(pending)

    def _download_segment_requests(self, session: requests.Session, seg: Segment) -> bool:
        """requests 引擎下载一个分片（兼容回退路径）。"""
        # 自适应读块：起始 64KB 让首字节尽快到达（进度平滑），
        # 连接跑得快时逐步放大到 2MB（系统调用更少、吞吐更高）。
        min_read = 64 * 1024
        max_read = max(min_read, self.settings.chunk_size_kb * 1024)
        chunk_size = min_read
        attempts = 0
        max_attempts = self.settings.retry_count + 1
        # 连接建立给足超时；读取超过 15s 无数据即判定停滞、换连接重试
        timeout = (self.settings.socket_timeout, min(self.settings.socket_timeout, 15))
        url = self.task.url

        while not self._stop.is_set():
            # 暂停等待
            while self._paused.is_set() and not self._stop.is_set():
                time.sleep(0.1)
            if self._stop.is_set():
                return True
            # 服务器限流冷却
            self._wait_cooldown()

            position = seg.start + seg.downloaded
            if position > seg.end:
                seg.status = SegmentStatus.DONE.value
                return True

            seg.status = SegmentStatus.DOWNLOADING.value
            if not self._acquire_slot():
                return True
            resp = None
            try:
                headers = {"Range": f"bytes={position}-{seg.end}"}
                with session.get(url, headers=headers, stream=True, timeout=timeout) as resp:
                    with self._lock:
                        self._open_responses.append(resp)
                    if resp.status_code not in (200, 206):
                        resp.raise_for_status()
                    if resp.status_code == 200:
                        # 服务器忽略 Range：只能从头写，重置该分片进度
                        seg.downloaded = 0
                        position = seg.start
                    mode = "r+b" if self.task.part_path.exists() else "wb"
                    with open(self.task.part_path, mode, buffering=0) as fh:
                        fh.seek(position)
                        for block in resp.iter_content(chunk_size=chunk_size):
                            if not block:
                                continue
                            if self._stop.is_set():
                                return True
                            # 暂停：立即停止读取，保留已下数据
                            if self._paused.is_set():
                                self.limiter.acquire(len(block))
                                fh.write(block)
                                seg.downloaded += len(block)
                                self._meter.add(len(block))
                                seg.status = SegmentStatus.PENDING.value
                                return True
                            self.limiter.acquire(len(block))
                            fh.write(block)
                            seg.downloaded += len(block)
                            self._meter.add(len(block))
                            # 读块自适应放大：连接越快块越大
                            if len(block) >= chunk_size and chunk_size < max_read:
                                chunk_size = min(max_read, chunk_size * 2)
                            # 进度汇总交给 _progress_loop（0.25s 一次），
                            # 这里不再每块加锁求和，减少多线程竞争
                seg.status = SegmentStatus.DONE.value
                return True
            except Exception as exc:  # noqa: BLE001
                attempts += 1
                seg.error = str(exc)
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if status in (418, 429, 503):
                    # 服务器要求降速：全体线程冷却 + 并发减半
                    self._cooldown(min(20.0, 2.0 * attempts))
                    self._reduce_limit()
                if attempts >= max_attempts or self._stop.is_set():
                    seg.status = SegmentStatus.FAILED.value
                    self.task.status = TaskStatus.FAILED.value
                    self.task.error = f"分片 {seg.index + 1} 失败: {exc}"
                    self._emit(self.task.error)
                    return False
                # 停滞/超时 → 丢掉旧连接，重建（新连接可能立刻被服务端放行）
                if ka is not None:
                    try:
                        ka.close()
                    except Exception:
                        pass
                time.sleep(min(0.3 * attempts, 2.0))
            finally:
                if resp is not None:
                    with self._lock:
                        try:
                            self._open_responses.remove(resp)
                        except ValueError:
                            pass
                self._release_slot()

    def _progress_loop(self) -> None:
        last_save = 0.0
        prev: Dict[int, tuple[float, int]] = {}
        while any(t.is_alive() for t in self._threads) and not self._stop.is_set():
            time.sleep(0.25)
            speed = self._meter.speed
            now = time.monotonic()
            with self._lock:
                for seg in self.task.segments:
                    p = prev.get(seg.index)
                    if p is not None:
                        dt = now - p[0]
                        if dt > 0.05:
                            seg.speed = max(0.0, (seg.downloaded - p[1]) / dt)
                    prev[seg.index] = (now, seg.downloaded)
                if self._mirror_started:
                    # 镜像竞速模式：字节数由回调累加
                    self.task.downloaded = self._mirror_bytes
                else:
                    self.task.downloaded = sum(s.downloaded for s in self.task.segments)
                self.task.speed = speed
                remaining = max(0, self.task.total_size - self.task.downloaded)
                self.task.eta = remaining / speed if speed > 0 else 0.0
                self.task.updated_at = time.time()
            self._emit()
            if now - last_save > 2.0:
                self._save_state()
                last_save = now

    # ---- 单连接流式 -----------------------------------------------------
    def _run_single_stream(self, session: requests.Session) -> None:
        min_read = 64 * 1024
        max_read = max(min_read, self.settings.chunk_size_kb * 1024)
        chunk_size = min_read
        timeout = self.settings.socket_timeout
        path = self.task.part_path
        path.parent.mkdir(parents=True, exist_ok=True)
        mode = "wb"   # 不支持 Range：重试/续传只能整段重下，追加会损坏文件
        self.task.downloaded = 0
        self.task.status = TaskStatus.DOWNLOADING.value
        with session.get(self.task.url, stream=True, timeout=timeout) as resp:
            resp.raise_for_status()
            if self.task.total_size <= 0:
                try:
                    self.task.total_size = int(resp.headers.get("Content-Length") or 0)
                except ValueError:
                    self.task.total_size = 0
            with open(path, mode, buffering=0) as fh:
                while True:
                    if self._stop.is_set():
                        return
                    while self._paused.is_set() and not self._stop.is_set():
                        time.sleep(0.1)
                    block = resp.raw.read(chunk_size) if hasattr(resp, "raw") else resp.content
                    if not block:
                        break
                    if len(block) >= chunk_size and chunk_size < max_read:
                        chunk_size = min(max_read, chunk_size * 2)
                    self.limiter.acquire(len(block))
                    fh.write(block)
                    self.task.downloaded += len(block)
                    self._meter.add(len(block))
                    self.task.speed = self._meter.speed
                    remaining = max(0, self.task.total_size - self.task.downloaded)
                    self.task.eta = remaining / self.task.speed if self.task.speed > 0 else 0.0
                    self._emit()
        self.task.status = TaskStatus.DOWNLOADING.value
        self._emit()

    # ---- 完成 -----------------------------------------------------------
    def _finalize(self) -> None:
        target = self.task.file_path
        part = self.task.part_path
        if part.exists():
            # 补齐到目标大小（下载过程中文件是"边下边长"的）
            try:
                expected = self.task.total_size
                if expected > 0:
                    actual = part.stat().st_size
                    if actual != expected:
                        with open(part, "r+b") as fh:
                            fh.truncate(expected)
            except OSError:
                pass
            if target.exists():
                target = unique_path(target.parent, target.name)
            try:
                os.replace(part, target)
            except OSError:
                import shutil

                shutil.move(str(part), str(target))
        try:
            if self._state_path.exists():
                self._state_path.unlink()
        except OSError:
            pass
        self.task.status = TaskStatus.COMPLETED.value
        self.task.speed = 0.0
        self.task.eta = 0.0
        self.task.downloaded = self.task.total_size or self.task.downloaded
        self.task.updated_at = time.time()
        self._emit()


# --------------------------------------------------------------------------
# 任务管理器
# --------------------------------------------------------------------------
class Engine:
    """管理任务队列、并发数、全局限速与持久化。"""

    def __init__(
        self,
        data_dir: Optional[Path | str] = None,
        settings: Optional[AppSettings] = None,
        on_event: Optional[EventCallback] = None,
    ):
        self.data_dir = Path(data_dir) if data_dir else None
        self.settings_store = SettingsStore(self.data_dir)
        self.task_store = TaskStore(self.data_dir)
        self.settings = settings or self.settings_store.load()
        self.on_event = on_event

        self.tasks: Dict[str, DownloadTask] = {}
        self.downloaders: Dict[str, SegmentDownloader] = {}
        self.limiter = RateLimiter(self.settings.max_rate_kb)
        self._lock = threading.RLock()
        self._save_timer: Optional[threading.Timer] = None

        for task in self.task_store.load():
            if task.status in (TaskStatus.DOWNLOADING.value, TaskStatus.CONNECTING.value):
                task.status = TaskStatus.PAUSED.value
            self.tasks[task.id] = task

    # ---- 任务操作 -------------------------------------------------------
    def add_task(self, task: DownloadTask) -> DownloadTask:
        with self._lock:
            # 避免同名任务写到同一个文件（会互相覆盖/冲突）
            base = task.filename or Path(task.url.split("?")[0]).name or "download.bin"
            if not task.filename:
                # 网盘分享：文件名要等解析出直链才知道，先留空
                if not task.netdisk:
                    task.filename = base
            existing = {t.filename for t in self.tasks.values()}
            if task.filename and task.filename in existing:
                stem = Path(task.filename).stem
                suffix = Path(task.filename).suffix
                i = 1
                while f"{stem} ({i}){suffix}" in existing:
                    i += 1
                task.filename = f"{stem} ({i}){suffix}"
            self.tasks[task.id] = task
        self.save_tasks()
        return task

    def remove_task(self, task_id: str, delete_files: bool = False) -> None:
        with self._lock:
            dl = self.downloaders.get(task_id)
            task = self.tasks.pop(task_id, None)
            self.downloaders.pop(task_id, None)
        if dl:
            # 先停线程、等文件句柄释放，再删文件（否则 Windows 上删不掉）
            dl.cancel()
            dl.join(timeout=10.0)
        if task and delete_files:
            for p in (task.part_path, task.file_path):
                try:
                    if p.exists():
                        p.unlink()
                except OSError:
                    pass
        self.save_tasks()

    def start(self, task_id: str) -> None:
        task = self.tasks.get(task_id)
        if not task:
            raise KeyError(task_id)
        with self._lock:
            existing = self.downloaders.get(task_id)
            if existing and existing.active:
                existing.resume()
                return
            dl = SegmentDownloader(task, self.settings, self.limiter, self.on_event,
                                   engine=self)
            self.downloaders[task_id] = dl
            task.status = TaskStatus.CONNECTING.value
        t = threading.Thread(target=dl.run, daemon=True)
        dl.run_thread = t
        t.start()

    def pause(self, task_id: str) -> None:
        dl = self.downloaders.get(task_id)
        if dl:
            dl.pause()

    def resume(self, task_id: str) -> None:
        dl = self.downloaders.get(task_id)
        if dl and dl.active:
            dl.resume()
        else:
            self.start(task_id)

    def cancel(self, task_id: str) -> None:
        dl = self.downloaders.get(task_id)
        if dl:
            dl.cancel()

    def set_rate_limit(self, limit_kb: int) -> None:
        self.settings.max_rate_kb = max(0, int(limit_kb))
        self.limiter.update(self.settings.max_rate_kb)
        self.save_settings()

    def save_settings(self) -> None:
        try:
            self.settings_store.save(self.settings)
        except Exception:
            pass

    def save_tasks(self) -> None:
        try:
            self.task_store.save(list(self.tasks.values()))
        except Exception:
            pass

    def shutdown(self, wait: bool = True, timeout: float = 10.0) -> None:
        for dl in list(self.downloaders.values()):
            dl.cancel()
        if wait:
            for dl in list(self.downloaders.values()):
                dl.join(timeout)
        self.save_tasks()
        self.save_settings()
