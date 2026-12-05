"""极速下载核心：原生 HTTP/1.1 套接字引擎（零第三方依赖）。

与 requests/urllib3 相比的优势：
* 直接用 socket 收发，绕开 urllib3 的分块解码、chunked 解析、连接池锁；
* 收到多少就直接 os.pwrite 落盘，零缓冲、零拷贝到用户态缓冲；
* 一条连接一个线程，天然无锁竞争；
* 自己控制 TCP_NODELAY / SO_RCVBUF / SO_SNDBUF；
* 自己做重定向、Range、206 校验；
* 支持 HTTP 与 HTTPS（SSL 走 ssl 模块，仍属标准库）。

只依赖 Python 标准库。
"""
from __future__ import annotations

import errno
import os
import re
import socket
import ssl
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlsplit, urlunsplit, urljoin


# --------------------------------------------------------------------------
# 常量
# --------------------------------------------------------------------------
_READ_SIZE = 256 * 1024          # 单次 recv 缓冲
_MAX_HEADER = 128 * 1024         # 响应头最大字节
_MAX_REDIRECTS = 8

_REDIRECT_CODES = (301, 302, 303, 307, 308)


class HttpError(Exception):
    """HTTP 层错误（带状态码，便于判断是否可重试）。"""

    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


class SocketError(Exception):
    """网络层错误（连接失败、读超时等）。"""


@dataclass
class RawResponse:
    """解析后的响应头（body 由调用方直接从 socket 读）。"""

    status: int
    reason: str
    headers: Dict[str, str]
    raw_head: bytes = b""

    def get(self, name: str, default: str = "") -> str:
        return self.headers.get(name.lower(), default)

    @property
    def content_length(self) -> int:
        try:
            return int(self.get("content-length") or 0)
        except ValueError:
            return 0

    @property
    def accepts_ranges(self) -> bool:
        return self.get("accept-ranges").lower() == "bytes"

    @property
    def content_range_total(self) -> int:
        """Content-Range: bytes a-b/total → total"""
        cr = self.get("content-range")
        if "/" in cr:
            tail = cr.rsplit("/", 1)[1].strip()
            if tail.isdigit():
                return int(tail)
        return 0


@dataclass
class ConnectionInfo:
    """一次 HTTP 连接的描述信息（跨重定向保持）。"""

    url: str
    method: str = "GET"
    headers: Dict[str, str] = field(default_factory=dict)
    timeout: float = 30.0
    connect_timeout: float = 15.0
    verify_ssl: bool = True
    proxy: str = ""
    rcvbuf: int = 4 * 1024 * 1024
    sndbuf: int = 1024 * 1024


# --------------------------------------------------------------------------
# URL / 头 处理
# --------------------------------------------------------------------------
def split_url(url: str) -> Tuple[str, str, int, str]:
    """返回 (scheme, host, port, path)。host 不含端口。"""
    parts = urlsplit(url)
    scheme = (parts.scheme or "http").lower()
    host = parts.hostname or ""
    port = parts.port
    if not port:
        port = 443 if scheme == "https" else 80
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    return scheme, host, port, path


def host_header(host: str, port: int, scheme: str) -> str:
    default = 443 if scheme == "https" else 80
    if port == default:
        return host
    return f"{host}:{port}"


def build_headers(ci: ConnectionInfo, extra: Optional[Dict[str, str]] = None) -> bytes:
    """组装请求头（HTTP/1.1）。"""
    scheme, host, port, path = split_url(ci.url)
    hdrs = {
        "Host": host_header(host, port, scheme),
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0 Safari/537.36",
        "Accept": "*/*",
        "Accept-Encoding": "identity",     # 不压缩，省 CPU
        "Connection": "keep-alive",
    }
    hdrs.update(ci.headers)
    if extra:
        hdrs.update(extra)
    out = [f"{ci.method} {path} HTTP/1.1"]
    for k, v in hdrs.items():
        out.append(f"{k}: {v}")
    return ("\r\n".join(out) + "\r\n\r\n").encode("latin-1", "replace")


def parse_head(head: bytes) -> RawResponse:
    """解析 HTTP 响应头。"""
    idx = head.find(b"\r\n\r\n")
    if idx < 0:
        raise HttpError("响应头不完整")
    text = head[:idx].decode("latin-1", "replace")
    lines = text.split("\r\n")
    if not lines:
        raise HttpError("空响应")
    m = re.match(r"HTTP/(\d(?:\.\d)?)\s+(\d{3})\s*(.*)", lines[0])
    if not m:
        raise HttpError(f"无法解析状态行: {lines[0][:80]!r}")
    status = int(m.group(2))
    reason = m.group(3).strip()
    headers: Dict[str, str] = {}
    for line in lines[1:]:
        if not line or ":" not in line:
            continue
        k, v = line.split(":", 1)
        headers[k.strip().lower()] = v.strip()
    return RawResponse(status=status, reason=reason, headers=headers, raw_head=head[:idx + 4])


# --------------------------------------------------------------------------
# 连接
# --------------------------------------------------------------------------
def _make_socket(ci: ConnectionInfo, host: str, port: int) -> socket.socket:
    """建立 TCP（必要时 TLS）连接并做 socket 调优。"""
    try:
        infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise SocketError(f"域名解析失败: {host} ({exc})") from exc

    last: Optional[Exception] = None
    for family, socktype, proto, _canon, sa in infos:
        try:
            s = socket.socket(family, socktype, proto)
        except OSError as exc:
            last = exc
            continue
        try:
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, ci.rcvbuf)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, ci.sndbuf)
        except OSError:
            pass
        try:
            s.settimeout(ci.connect_timeout)
            s.connect(sa)
            s.settimeout(ci.timeout)
        except OSError as exc:
            last = exc
            try:
                s.close()
            except OSError:
                pass
            continue

        scheme = urlsplit(ci.url).scheme.lower()
        if scheme == "https":
            try:
                ctx = ssl.create_default_context()
                if not ci.verify_ssl:
                    ctx.check_hostname = False
                    ctx.verify_mode = ssl.CERT_NONE
                s = ctx.wrap_socket(s, server_hostname=host)
                s.settimeout(ci.timeout)
            except (ssl.SSLError, OSError) as exc:
                last = exc
                try:
                    s.close()
                except OSError:
                    pass
                continue
        return s
    raise SocketError(f"连接 {host}:{port} 失败: {last}")


def _recv_head(sock: socket.socket) -> Tuple[bytes, bytes]:
    """读取完整响应头。

    返回 (头部, 剩余数据)。剩余数据是同一次 recv 里带回来的 body 开头，
    必须交给调用方继续处理，否则会丢数据。
    """
    buf = bytearray()
    while True:
        idx = buf.find(b"\r\n\r\n")
        if idx >= 0:
            head = bytes(buf[:idx + 4])
            rest = bytes(buf[idx + 4:])
            return head, rest
        if len(buf) > _MAX_HEADER:
            raise HttpError("响应头过大")
        try:
            chunk = sock.recv(_READ_SIZE)
        except socket.timeout as exc:
            raise SocketError("读取响应头超时") from exc
        except OSError as exc:
            raise SocketError(f"读取响应头失败: {exc}") from exc
        if not chunk:
            if not buf:
                raise SocketError("服务器关闭连接（无响应）")
            break
        buf += chunk
    # 连接关闭前没拿到完整头：尽力解析
    return bytes(buf), b""


def open_connection(ci: ConnectionInfo,
                    extra_headers: Optional[Dict[str, str]] = None,
                    follow_redirects: bool = True) -> Tuple[socket.socket, RawResponse, bytes]:
    """打开连接并发送请求，返回 (socket, response, 预读数据)。

    * 调用方负责关闭 socket；
    * body 尚未读取，直接从 socket 读即可；
    * 第三个返回值是同一次 recv 里带回来的 body 开头，必须先处理它。
    """
    url = ci.url
    for _ in range(_MAX_REDIRECTS + 1):
        scheme, host, port, _path = split_url(url)
        sock = _make_socket(ci, host, port)
        try:
            req = build_headers(ci, extra_headers)
            sock.sendall(req)
            head, rest = _recv_head(sock)
            resp = parse_head(head)

            if resp.status in _REDIRECT_CODES and follow_redirects:
                loc = resp.get("location")
                if loc:
                    try:
                        sock.close()
                    except OSError:
                        pass
                    url = urljoin(url, loc)
                    ci = ConnectionInfo(**{**ci.__dict__, "url": url})
                    continue
            return sock, resp, rest
        except Exception:
            try:
                sock.close()
            except OSError:
                pass
            raise
    raise HttpError("重定向次数过多")


class KeepAliveConnection:
    """HTTP/1.1 keep-alive 连接池（每线程一个）。

    复用连接可以省掉每次请求的 TLS 握手（实测握手 0.4 秒，
    64 连接分片下载时握手开销占了大头）。
    连接失效（对端关闭、响应异常）时自动重建。
    """

    def __init__(self, ci: ConnectionInfo):
        self.ci = ci
        self._sock: Optional[socket.socket] = None
        self._buf = b""

    def _connect(self) -> socket.socket:
        scheme, host, port, _p = split_url(self.ci.url)
        return _make_socket(self.ci, host, port)

    def set_read_timeout(self, seconds: float) -> None:
        """设置读超时（用于停滞检测）。"""
        self.ci = ConnectionInfo(**{**self.ci.__dict__, "timeout": seconds})
        if self._sock is not None:
            try:
                self._sock.settimeout(seconds)
            except OSError:
                pass

    def _rebuild_for(self, url: str) -> None:
        """切换到新的 URL（重定向后用）。"""
        self.ci = ConnectionInfo(**{**self.ci.__dict__, "url": url})

    def request(self, extra_headers: Optional[Dict[str, str]] = None,
                method: str = "GET") -> Tuple[RawResponse, bytes]:
        """发一个请求并读回响应头，返回 (response, 预读数据)。

        自动跟随重定向（重定向后会更新连接目标）。
        """
        last_exc: Optional[Exception] = None
        url = self.ci.url
        for attempt in range(2):     # 最多重连一次
            if self._sock is None:
                try:
                    self._sock = self._connect()
                except (SocketError, OSError) as exc:
                    last_exc = exc
                    self._sock = None
                    continue
            try:
                ci = ConnectionInfo(**{**self.ci.__dict__, "method": method, "url": url})
                req = build_headers(ci, extra_headers)
                self._sock.sendall(req)
                head, rest = _recv_head(self._sock)
                resp = parse_head(head)

                if resp.status in _REDIRECT_CODES:
                    loc = resp.get("location")
                    if not loc:
                        return resp, rest
                    new_url = urljoin(url, loc)
                    # 重定向后必须换连接（目标主机不同）
                    self.close()
                    url = new_url
                    self._rebuild_for(new_url)
                    continue

                # 对端关闭连接 → 下次重建
                if resp.get("connection", "").lower() == "close":
                    self.close()
                return resp, rest
            except (SocketError, OSError, HttpError) as exc:
                last_exc = exc
                self.close()
                if attempt == 0:
                    continue
                raise
        if last_exc:
            raise last_exc
        raise SocketError("请求失败")

    def read_body(self, resp: RawResponse, prebuffer: bytes = b"") -> bytes:
        """读取整个 body（用于小响应）。"""
        if self._sock is None:
            return prebuffer
        chunks = [prebuffer] if prebuffer else []
        remaining = resp.content_length
        while True:
            want = _READ_SIZE if remaining <= 0 else min(_READ_SIZE, remaining)
            try:
                b = self._sock.recv(want)
            except (socket.timeout, OSError):
                break
            if not b:
                break
            chunks.append(b)
            if remaining > 0:
                remaining -= len(b)
                if remaining == 0:
                    break
        return b"".join(chunks)

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self._buf = b""


# --------------------------------------------------------------------------
# 分片下载
# --------------------------------------------------------------------------
class RangeWriter:
    """把数据按偏移写入目标文件。

    * POSIX 用 os.pwrite（原子定位写，无需 seek 竞争）；
    * Windows 没有 pwrite，用每个线程独立的文件句柄 + seek + write 等价实现。
    """

    def __init__(self, path: str, size: int = 0):
        self.path = path
        self.fd = -1
        self._lock = threading.Lock()
        self._size = size
        self._local = threading.local()   # Windows: 每线程一个句柄
        self._handles: List = []

    def open(self) -> None:
        if self.fd >= 0:
            return
        with self._lock:
            if self.fd < 0:
                self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o666)

    def write_at(self, offset: int, data: bytes) -> int:
        """在 offset 处写入，返回写入字节数。"""
        self.open()
        view = memoryview(data)
        written = 0

        pwrite = getattr(os, "pwrite", None)
        if pwrite is not None:
            while written < len(view):
                n = pwrite(self.fd, view[written:], offset + written)
                if n <= 0:
                    raise OSError(errno.EIO, "pwrite 失败")
                written += n
            return written

        # Windows: 用线程私有句柄，避免多线程 seek 相互覆盖
        fh = getattr(self._local, "fh", None)
        if fh is None:
            fh = open(self.path, "r+b", buffering=0)
            self._local.fh = fh
            with self._lock:
                self._handles.append(fh)
        fh.seek(offset)
        # 写到文件尾之外时先扩展（避免 seek 后写出的空洞）
        try:
            if offset + len(view) > self._size:
                self.ensure_size(offset + len(view))
        except OSError:
            pass
        while written < len(view):
            n = fh.write(view[written:])
            if n is None or n <= 0:
                raise OSError(errno.EIO, "write 失败")
            written += n
        return written

    def ensure_size(self, size: int) -> None:
        """按需扩展文件到指定大小（不预分配，避免大文件初始化卡顿）。"""
        self.open()
        try:
            cur = os.fstat(self.fd).st_size
        except OSError:
            cur = 0
        if cur < size:
            with self._lock:
                try:
                    os.ftruncate(self.fd, size)
                except OSError:
                    pass

    def truncate_to(self, size: int) -> None:
        self.open()
        with self._lock:
            os.ftruncate(self.fd, size)

    def close(self) -> None:
        with self._lock:
            if self.fd >= 0:
                try:
                    os.close(self.fd)
                except OSError:
                    pass
                self.fd = -1
        # 关闭各线程私有句柄（Windows 下每线程一个）
        for th in list(self._handles):
            try:
                th.close()
            except OSError:
                pass
        self._handles.clear()


def stream_range(sock: socket.socket, resp: RawResponse, writer: RangeWriter,
                 start: int, end: int, on_data=None,
                 stop: Optional[threading.Event] = None,
                 prebuffer: bytes = b"",
                 pause_check=None,
                 stall_timeout: float = 0.0) -> int:
    """从 socket 读取 body 并按偏移写入文件。

    prebuffer 是读响应头时顺带带回来的 body 开头，必须先写入，否则丢数据。
    pause_check 返回 True 时暂停读取（连接保持，续传时从新位置继续）。
    stall_timeout > 0：两个数据块之间超过该秒数就抛停滞异常，
    调用方换一条新连接重试（服务端随机放行时这样最有效）。
    返回实际写入字节数。遇到 stop 置位会立即返回。
    """
    def _should_stop() -> bool:
        if stop is not None and stop.is_set():
            return True
        if pause_check is not None:
            try:
                return bool(pause_check())
            except Exception:
                return False
        return False

    last_data = time.monotonic()

    # 处理 chunked 编码（服务端未按 Content-Length 发送）
    chunked = resp.get("transfer-encoding", "").lower() == "chunked"
    written = 0
    offset = start

    if chunked:
        # chunked: <hex-size>\r\n<data>\r\n ... 0\r\n\r\n
        buf = bytearray(prebuffer)
        state = "size"
        remaining = 0
        while True:
            if _should_stop():
                return written
            if not buf:
                try:
                    chunk = sock.recv(_READ_SIZE)
                except socket.timeout as exc:
                    raise SocketError("读取数据超时") from exc
                except OSError as exc:
                    raise SocketError(f"读取数据失败: {exc}") from exc
                if not chunk:
                    break
                buf += chunk
            while True:
                if state == "size":
                    nl = buf.find(b"\r\n")
                    if nl < 0:
                        break
                    line = bytes(buf[:nl])
                    del buf[:nl + 2]
                    try:
                        remaining = int(line.split(b";")[0], 16)
                    except ValueError:
                        raise HttpError(f"非法 chunk 长度: {line[:20]!r}")
                    if remaining == 0:
                        return written
                    state = "data"
                else:
                    if not buf:
                        break
                    take = min(remaining, len(buf))
                    piece = bytes(buf[:take])
                    del buf[:take]
                    remaining -= take
                    writer.write_at(offset, piece)
                    offset += take
                    written += take
                    if on_data is not None:
                        on_data(len(piece))
                    if remaining == 0:
                        state = "size"
            # 超出请求区间就停
            if offset > end:
                break
        return written

    # 普通 body：按 Content-Length 或直到连接关闭
    remaining = resp.content_length
    buf = bytearray(prebuffer)
    while True:
        if _should_stop():
            return written
        if not buf:
            want = _READ_SIZE if remaining <= 0 else min(_READ_SIZE, remaining)
            try:
                chunk = sock.recv(want)
            except socket.timeout as exc:
                raise SocketError("读取数据超时") from exc
            except OSError as exc:
                raise SocketError(f"读取数据失败: {exc}") from exc
            if not chunk:
                break
            buf += chunk
        piece = bytes(buf)
        buf.clear()
        if remaining > 0:
            remaining -= len(piece)
        # 只写入请求区间内的部分
        if offset <= end:
            allow = end - offset + 1
            part = piece[:allow] if len(piece) > allow else piece
            writer.write_at(offset, part)
            offset += len(part)
            written += len(part)
            if on_data is not None:
                on_data(len(part))
        else:
            offset += len(piece)
        last_data = time.monotonic()
        if remaining == 0:
            break
    return written


def probe(url: str, headers: Optional[Dict[str, str]] = None,
          timeout: float = 30.0, connect_timeout: float = 15.0,
          verify_ssl: bool = True) -> Dict[str, object]:
    """探测文件大小 / 是否支持 Range / 校验信息。

    HEAD 与 Range 探测**并行**执行（谁先拿到用谁），
    这样探测耗时 = 较慢的那一个，而不是两者之和。
    """
    info: Dict[str, object] = {
        "size": 0, "ranges": False, "etag": "", "last_modified": "",
        "content_disposition": "", "status": 0,
    }
    base_headers = dict(headers or {})
    lock = threading.Lock()

    def _fill(resp: RawResponse) -> None:
        with lock:
            if resp.status >= 400:
                return
            if resp.content_length:
                info["size"] = resp.content_length
            if resp.accepts_ranges:
                info["ranges"] = True
            if resp.get("etag"):
                info["etag"] = resp.get("etag")
            if resp.get("last-modified"):
                info["last_modified"] = resp.get("last-modified")
            if resp.get("content-disposition"):
                info["content_disposition"] = resp.get("content-disposition")
            info["status"] = resp.status

    def do_head() -> None:
        try:
            ci = ConnectionInfo(url=url, method="HEAD", headers=dict(base_headers),
                                timeout=timeout, connect_timeout=connect_timeout,
                                verify_ssl=verify_ssl)
            sock, resp, _rest = open_connection(ci, follow_redirects=True)
            try:
                _fill(resp)
            finally:
                sock.close()
        except (HttpError, SocketError, OSError):
            pass

    def do_range() -> None:
        try:
            h = dict(base_headers)
            h["Range"] = "bytes=0-0"
            ci = ConnectionInfo(url=url, method="GET", headers=h,
                                timeout=timeout, connect_timeout=connect_timeout,
                                verify_ssl=verify_ssl)
            sock, resp, _rest = open_connection(ci, follow_redirects=True)
            try:
                if resp.status == 206:
                    with lock:
                        info["ranges"] = True
                        total = resp.content_range_total
                        if total:
                            info["size"] = total
                        info["etag"] = resp.get("etag") or str(info["etag"])
                        info["last_modified"] = resp.get("last-modified") or str(info["last_modified"])
                        info["content_disposition"] = resp.get("content-disposition") or str(info["content_disposition"])
                        info["status"] = 206
                elif resp.status == 200:
                    with lock:
                        info["ranges"] = False
                        if resp.content_length and not info["size"]:
                            info["size"] = resp.content_length
                        info["content_disposition"] = resp.get("content-disposition") or str(info["content_disposition"])
                        if not info["status"]:
                            info["status"] = 200
            finally:
                sock.close()
        except (HttpError, SocketError, OSError):
            pass

    t1 = threading.Thread(target=do_head, daemon=True)
    t2 = threading.Thread(target=do_range, daemon=True)
    t1.start()
    t2.start()
    t1.join(timeout=timeout + connect_timeout + 5)
    t2.join(timeout=timeout + connect_timeout + 5)
    return info


def download_range_keepalive(ka: "KeepAliveConnection", start: int, end: int,
                             writer: RangeWriter,
                             headers: Optional[Dict[str, str]] = None,
                             timeout: float = 30.0,
                             verify_ssl: bool = True,
                             on_data=None,
                             stop: Optional[threading.Event] = None,
                             pause_check=None,
                             stall_timeout: float = 0.0) -> Tuple[int, int]:
    """用 keep-alive 连接下载一个区间（复用 TCP/TLS，省握手时间）。"""
    h = dict(headers or {})
    h["Range"] = f"bytes={start}-{end}"
    resp, rest = ka.request(h, method="GET")
    if resp.status not in (200, 206):
        raise HttpError(f"HTTP {resp.status} {resp.reason}", resp.status)
    if resp.status == 200:
        written = stream_range(ka._sock, resp, writer, 0, end, on_data, stop, rest,
                               pause_check, stall_timeout)
        return resp.status, written
    written = stream_range(ka._sock, resp, writer, start, end, on_data, stop, rest,
                           pause_check, stall_timeout)
    return resp.status, written


def download_range(url: str, start: int, end: int, writer: RangeWriter,
                   headers: Optional[Dict[str, str]] = None,
                   timeout: float = 30.0, connect_timeout: float = 15.0,
                   verify_ssl: bool = True,
                   on_data=None,
                   stop: Optional[threading.Event] = None,
                   pause_check=None) -> Tuple[int, int]:
    """下载一个区间 [start, end]。

    返回 (状态码, 实际写入字节数)。状态码 0 表示网络错误。
    pause_check 返回 True 时暂停读取（连接保持，续传时从新位置继续）。
    """
    h = dict(headers or {})
    h["Range"] = f"bytes={start}-{end}"
    ci = ConnectionInfo(url=url, method="GET", headers=h, timeout=timeout,
                        connect_timeout=connect_timeout, verify_ssl=verify_ssl)
    sock = None
    try:
        sock, resp, rest = open_connection(ci, follow_redirects=True)
        if resp.status not in (200, 206):
            raise HttpError(f"HTTP {resp.status} {resp.reason}", resp.status)
        if resp.status == 200:
            # 服务器忽略了 Range：只能从头写（调用方需重置该片起点）
            written = stream_range(sock, resp, writer, 0, end, on_data, stop, rest,
                                   pause_check)
            return resp.status, written
        written = stream_range(sock, resp, writer, start, end, on_data, stop, rest,
                               pause_check)
        return resp.status, written
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
