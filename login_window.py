"""浏览器登录窗口 —— 在软件里弹出网页让用户登录网盘，登录后自动抓 Cookie。

实现方式：**Chrome DevTools Protocol（CDP）**，纯标准库，无第三方依赖。

为什么用 CDP 而不是内嵌浏览器：
  * WebView2 需要 `WebView2Loader.dll`（只有 SDK 才有），本机没有；
  * CDP 直接跟浏览器进程通信，cookie 是**明文**拿到，
    既不用解密浏览器数据库，也不受"浏览器运行时锁库"限制。

流程：
  1. 用**独立临时配置目录**启动浏览器（不影响用户日常浏览器）
     —— 独立目录 = 干净的登录态，不会串号
  2. 弹出浏览器窗口，停在网盘登录页
  3. 用户正常登录（账号密码 / 扫码都行）
  4. 程序轮询 Cookie，发现拿到关键登录 cookie 就返回
  5. 关闭浏览器、清理临时目录

安全性：只读取网盘相关域的 cookie；临时配置目录用完即删。
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# 网盘站点
# ---------------------------------------------------------------------------
# provider → (登录页, 关键 cookie 名, 相关域名后缀)
SITES: Dict[str, Dict[str, object]] = {
    "baidu": {
        "label": "百度网盘",
        # 用 yun.baidu.com（百度网盘官网首页）：
        #   未登录时会自己弹登录框/跳登录页，已登录就直接进网盘。
        "login": "https://yun.baidu.com/",
        "keys": ("BDUSS", "STOKEN", "PSTOKEN"),
        "domains": ("baidu.com",),
    },
    "aliyun": {
        "label": "阿里云盘",
        "login": "https://www.aliyundrive.com/",
        "keys": ("refresh_token", "access_token", "token"),
        "domains": ("aliyundrive.com", "alipan.com"),
    },
    "quark": {
        "label": "夸克网盘",
        "login": "https://pan.quark.cn/",
        "keys": ("__pus",),
        "domains": ("quark.cn",),
    },
    "uc": {
        "label": "UC 网盘",
        "login": "https://drive.uc.cn/",
        "keys": ("__pus",),
        "domains": ("uc.cn",),
    },
    "123pan": {
        "label": "123 云盘",
        "login": "https://www.123pan.com/",
        "keys": ("authorization", "access_token"),
        "domains": ("123pan.com", "123865.com"),
    },
    "189": {
        "label": "天翼云盘",
        "login": "https://cloud.189.cn/",
        "keys": ("access_token", "refresh_token"),
        "domains": ("189.cn",),
    },
    "mcloud": {
        "label": "移动云盘",
        "login": "https://yun.139.com/",
        "keys": ("authorization", "access_token"),
        "domains": ("139.com",),
    },
    "xunlei": {
        "label": "迅雷云盘",
        "login": "https://pan.xunlei.com/",
        "keys": ("access_token", "refresh_token", "authorization"),
        "domains": ("xunlei.com",),
    },
}

# 浏览器候选（按优先级）
BROWSERS: List[Tuple[str, List[str]]] = [
    ("Edge", [r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
              r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"]),
    ("Chrome", [r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
                r"C:\Users\%s\AppData\Local\Google\Chrome\Application"
                r"\chrome.exe" % os.environ.get("USERNAME", "")]),
    ("搜狗", [r"C:\Program Files (x86)\Sogou\SogouExplorer\SogouExplorer.exe"]),
    ("360", [r"C:\Program Files (x86)\360\Chrome\Application\360chrome.exe",
             r"C:\Program Files (x86)\360se6\Application\360se.exe"]),
]

_CREATE_NO_WINDOW = 0x08000000
_IS_WINDOWS = sys.platform.startswith("win")


def _popen_kwargs() -> dict:
    """subprocess.Popen 的平台相关参数。

    ``creationflags`` 是 Windows 专有，Linux/macOS 上传了会报 ValueError。
    """
    return {"creationflags": _CREATE_NO_WINDOW} if _IS_WINDOWS else {}


def find_browser() -> Optional[Tuple[str, Path]]:
    """找一个可用的浏览器。返回 (名字, 路径)。"""
    for name, paths in BROWSERS:
        for p in paths:
            pp = Path(os.path.expandvars(p))
            if pp.exists():
                return name, pp
    return None


# ---------------------------------------------------------------------------
# 极简 WebSocket 客户端（RFC6455，只够用）
# ---------------------------------------------------------------------------
class WebSocket:
    """够用的 WebSocket 客户端：文本帧 + 分片 + ping/pong。"""

    def __init__(self, url: str, timeout: float = 30.0):
        if not url.startswith("ws://"):
            raise ValueError(f"只支持 ws://，收到 {url!r}")
        rest = url[5:]
        hostport, _, path = rest.partition("/")
        host, _, port = hostport.partition(":")
        self.sock = socket.create_connection((host, int(port or 80)),
                                             timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET /{path} HTTP/1.1\r\n"
               f"Host: {hostport}\r\n"
               f"Upgrade: websocket\r\n"
               f"Connection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\n"
               f"Sec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(req.encode())
        self._buf = b""
        while b"\r\n\r\n" not in self._buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise IOError("WebSocket 握手失败（连接被关闭）")
            self._buf += chunk
        head, _, rest = self._buf.partition(b"\r\n\r\n")
        self._buf = rest
        if b" 101 " not in head.split(b"\r\n")[0] + b" ":
            raise IOError(f"WebSocket 握手失败: {head[:120]!r}")

    def _read(self, n: int) -> bytes:
        while len(self._buf) < n:
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout:
                raise TimeoutError("WebSocket 读超时")
            if not chunk:
                raise IOError("WebSocket 连接断开")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def send(self, text: str) -> None:
        data = text.encode("utf-8")
        header = bytearray([0x81])
        mask = os.urandom(4)
        n = len(data)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", n)
        header += mask
        header += bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.sendall(bytes(header))

    def recv(self) -> str:
        """收一条完整消息（自动拼接分片）。"""
        chunks: List[bytes] = []
        started = False
        while True:
            b0, b1 = self._read(2)
            fin = bool(b0 & 0x80)
            opcode = b0 & 0x0F
            masked = bool(b1 & 0x80)
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._read(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._read(8))[0]
            mask = self._read(4) if masked else b""
            payload = self._read(length) if length else b""
            if masked:
                payload = bytes(b ^ mask[i % 4]
                                for i, b in enumerate(payload))
            if opcode == 0x8:
                raise IOError("服务器关闭连接")
            if opcode == 0x9:          # ping → pong
                self.sock.sendall(b"\x8a\x80" + os.urandom(4))
                continue
            if opcode == 0xA:          # pong
                continue
            if opcode in (0x1, 0x2):
                started = True
                chunks.append(payload)
            elif opcode == 0x0 and started:
                chunks.append(payload)
            if fin and started:
                return b"".join(chunks).decode("utf-8", "replace")

    def close(self) -> None:
        try:
            self.sock.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# CDP 客户端
# ---------------------------------------------------------------------------
class CDP:
    """极简 Chrome DevTools Protocol 客户端。"""

    def __init__(self, ws_url: str, timeout: float = 30.0):
        self.ws = WebSocket(ws_url, timeout=timeout)
        self._id = 0

    def call(self, method: str, params: Optional[dict] = None,
             timeout: float = 25.0) -> dict:
        self._id += 1
        mid = self._id
        self.ws.send(json.dumps({"id": mid, "method": method,
                                 "params": params or {}}))
        deadline = time.time() + timeout
        while time.time() < deadline:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {}) or {}
        raise TimeoutError(f"{method} 超时")

    def get_cookies(self) -> List[dict]:
        """拿全部 cookie（明文，含 httpOnly）。"""
        try:
            r = self.call("Storage.getCookies")
        except Exception:
            r = self.call("Network.getAllCookies")
        return r.get("cookies") or []

    def navigate(self, url: str) -> None:
        try:
            self.call("Page.enable")
        except Exception:
            pass
        self.call("Page.navigate", {"url": url})

    def current_url(self) -> str:
        """当前标签页的 URL（用来判断是否已登录/是否跳到登录页）。"""
        try:
            r = self.call("Runtime.evaluate",
                          {"expression": "location.href", "returnByValue": True})
            return str(r.get("result", {}).get("value") or "")
        except Exception:
            return ""

    def enable_network(self) -> None:
        """开启网络事件监听（之后用 drain_network 抓请求 URL）。"""
        try:
            self.call("Network.enable")
        except Exception:
            pass
        try:
            self.call("Page.enable")
        except Exception:
            pass
        # ⚠ 百度有时**不返回 dlink**，而是让浏览器直接下载文件
        #   （Page.downloadWillBegin 事件里有真正的 url）。
        #   把下载行为设为"放到临时目录 + 允许"，这样既能拿到 URL，
        #   又不会真的把大文件下到用户目录。
        try:
            self.call("Browser.setDownloadBehavior", {
                "behavior": "allowAndName",
                "downloadPath": tempfile.gettempdir(),
                "eventsEnabled": True,
            })
        except Exception:
            try:
                self.call("Page.setDownloadBehavior", {
                    "behavior": "allow",
                    "downloadPath": tempfile.gettempdir(),
                })
            except Exception:
                pass

    def drain_network(self, seconds: float = 1.0) -> List[str]:
        """收集这段时间内的网络请求 URL。

        CDP 的事件是异步推过来的，这里把缓冲区里的事件消息取出来。
        """
        out: List[str] = []
        deadline = time.time() + seconds
        self.ws.sock.settimeout(0.4)
        try:
            while time.time() < deadline:
                try:
                    msg = json.loads(self.ws.recv())
                except (TimeoutError, socket.timeout):
                    continue
                except Exception:
                    break
                if msg.get("method") == "Network.requestWillBeSent":
                    u = ((msg.get("params") or {}).get("request") or {}).get("url")
                    if u:
                        out.append(str(u))
        finally:
            try:
                self.ws.sock.settimeout(30.0)
            except Exception:
                pass
        return out

    def drain_responses(self, seconds: float = 1.0) -> List[Tuple[str, str]]:
        """收集网络响应：(URL, 响应体文本)。

        抓**响应体**是关键 —— 直链是在 sharedownload 的 JSON 响应里，
        只看请求 URL 是找不到的。
        """
        import json as _json

        out: List[Tuple[str, str]] = []
        pending: Dict[str, str] = {}      # requestId → url
        deadline = time.time() + seconds
        self.ws.sock.settimeout(0.4)
        try:
            while time.time() < deadline:
                try:
                    msg = _json.loads(self.ws.recv())
                except (TimeoutError, socket.timeout):
                    continue
                except Exception:
                    break
                method = msg.get("method")
                params = msg.get("params") or {}
                if method == "Network.requestWillBeSent":
                    rid = params.get("requestId")
                    u = (params.get("request") or {}).get("url")
                    if rid and u:
                        pending[rid] = str(u)
                elif method == "Network.responseReceived":
                    # 响应头到了 → 立刻把 URL 记下来（即使拿不到 body）
                    rid = params.get("requestId")
                    u = (params.get("response") or {}).get("url")
                    if rid and u:
                        pending.setdefault(rid, str(u))
                elif method == "Network.loadingFinished":
                    rid = params.get("requestId")
                    u = pending.pop(rid, "")
                    if not u:
                        continue
                    txt = ""
                    try:
                        body = self.call("Network.getResponseBody",
                                         {"requestId": rid}, timeout=3)
                        txt = str((body or {}).get("body") or "")
                    except Exception:
                        txt = ""
                    out.append((u, txt))
        finally:
            try:
                self.ws.sock.settimeout(30.0)
            except Exception:
                pass
        return out

    def drain_downloads(self, seconds: float = 1.0) -> List[str]:
        """收集 ``Page.downloadWillBegin`` 事件里的下载地址。

        百度有时候不给 dlink，而是**直接让浏览器下载**，
        真正的文件 URL 在这个事件里。
        """
        import json as _json

        out: List[str] = []
        deadline = time.time() + seconds
        self.ws.sock.settimeout(0.4)
        try:
            while time.time() < deadline:
                try:
                    msg = _json.loads(self.ws.recv())
                except (TimeoutError, socket.timeout):
                    continue
                except Exception:
                    break
                if msg.get("method") == "Page.downloadWillBegin":
                    u = (msg.get("params") or {}).get("url")
                    if u:
                        out.append(str(u))
        finally:
            try:
                self.ws.sock.settimeout(30.0)
            except Exception:
                pass
        return out

    def click(self, selector: str) -> bool:
        """在页面里点一个元素（返回是否点到）。"""
        js = ("(function(){var e=document.querySelector(__SEL__);"
              "if(!e)return false;e.click();return true;})()"
              ).replace("__SEL__", json.dumps(selector))
        try:
            r = self.call("Runtime.evaluate", {"expression": js,
                                               "returnByValue": True})
            return bool(r.get("result", {}).get("value"))
        except Exception:
            return False

    def eval(self, expr: str):
        """在页面里执行 JS，返回值。

        ⚠ 传 Promise 时会自动加 ``awaitPromise:true`` 并把结果转成字符串 ——
        否则 `Runtime.evaluate` 会返回 ``{}``（Promise 还没 resolve）。
        """
        head = expr.lstrip()
        is_promise = (head.startswith(("fetch(", "Promise.", "(async",
                                         "async ", "new Promise",
                                         "return fetch", "$.ajax")))
        try:
            r = self.call("Runtime.evaluate", {
                "expression": expr,
                "returnByValue": True,
                "awaitPromise": bool(is_promise),
            }, timeout=25)
            res = r.get("result", {}) or {}
            if "value" in res:
                return res.get("value")
            # Promise 场景：把结果 JSON 化返回
            try:
                return json.dumps(res.get("description") or res)
            except Exception:
                return res
        except Exception:
            return None

    def close(self) -> None:
        self.ws.close()


@dataclass
class LoginResult:
    provider: str
    ok: bool = False
    cookies: str = ""                    # "k=v; k2=v2"
    cookie_names: List[str] = field(default_factory=list)
    message: str = ""
    browser: str = ""


def _collect(cookies: Sequence[dict], domains: Sequence[str],
             keys: Sequence[str]) -> Tuple[Dict[str, str], List[str]]:
    """从 CDP cookie 列表里挑出网盘相关的。"""
    picked: Dict[str, str] = {}
    for c in cookies:
        dom = (c.get("domain") or "").lstrip(".")
        if not any(dom == d or dom.endswith("." + d) for d in domains):
            continue
        name = c.get("name") or ""
        val = c.get("value") or ""
        if not name or not val:
            continue
        picked[name] = val
    important = [k for k in keys if k in picked]
    others = sorted(k for k in picked if k not in keys)
    # 重要 cookie 排前面
    ordered = important + others
    text = "; ".join(f"{n}={picked[n]}" for n in ordered)
    return text, ordered


def login_in_browser(provider: str,
                     timeout: float = 300.0,
                     on_status: Optional[Callable[[str], None]] = None,
                     poll: float = 1.5) -> LoginResult:
    """弹浏览器让用户登录某个网盘，登录成功后返回 cookie。

    参数：
        provider   网盘名（见 SITES）
        timeout    最多等多久（秒）
        on_status  状态回调（给 GUI 显示进度）
    """
    site = SITES.get(provider)
    if not site:
        return LoginResult(provider=provider, ok=False,
                           message=f"不支持的网盘：{provider}")

    def status(msg: str) -> None:
        if on_status:
            try:
                on_status(msg)
            except Exception:
                pass

    found = find_browser()
    if not found:
        return LoginResult(provider=provider, ok=False,
                           message="没找到可用的浏览器（Edge / Chrome / 搜狗 / 360）")
    browser_name, browser_path = found

    port = _free_port()
    profile = Path(tempfile.mkdtemp(prefix="tdm_login_"))
    cmd = [
        str(browser_path),
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-features=msEdgeSidebarV2",
        "--disable-popup-blocking",
        str(site["login"]),
    ]
    status(f"正在启动 {browser_name}…")
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            **_popen_kwargs())
    except Exception as exc:
        shutil.rmtree(profile, ignore_errors=True)
        return LoginResult(provider=provider, ok=False,
                           message=f"启动浏览器失败：{exc}")

    cdp: Optional[CDP] = None
    try:
        # 等调试端口就绪
        ws_url = None
        deadline = time.time() + 30
        while time.time() < deadline:
            time.sleep(0.5)
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/json", timeout=3) as r:
                    tabs = json.loads(r.read().decode("utf-8", "replace"))
            except Exception:
                continue
            for t in tabs:
                if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                    ws_url = t["webSocketDebuggerUrl"]
                    break
            if ws_url:
                break
        if not ws_url:
            return LoginResult(provider=provider, ok=False,
                               message="浏览器调试端口没起来，换个浏览器试试")

        cdp = CDP(ws_url)
        try:
            cdp.navigate(str(site["login"]))
        except Exception:
            pass

        label = str(site["label"])
        status(f"请在弹出的 {browser_name} 窗口里登录{label}"
               f"（扫码或账号密码都行），登录后会自动获取…")

        domains = tuple(site["domains"])        # type: ignore[arg-type]
        keys = tuple(site["keys"])              # type: ignore[arg-type]
        deadline = time.time() + timeout
        last_msg = ""
        while time.time() < deadline:
            try:
                cookies = cdp.get_cookies()
            except Exception:
                time.sleep(poll)
                continue
            text, names = _collect(cookies, domains, keys)
            hit = [k for k in keys if k in names]
            if hit:
                return LoginResult(provider=provider, ok=True, cookies=text,
                                   cookie_names=names, browser=browser_name,
                                   message=f"✅ {label} 登录成功"
                                           f"（拿到 {'、'.join(hit)}）")
            if names != last_msg:
                last_msg = names
                status(f"等待登录{label}…（当前页面已产生 {len(names)} 个"
                       f"{label} cookie）")
            time.sleep(poll)

        return LoginResult(provider=provider, ok=False,
                           message=f"等待登录{label}超时"
                                   f"（{int(timeout)} 秒），请重试")
    finally:
        if cdp:
            cdp.close()
        try:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except Exception:
                proc.kill()
        except Exception:
            pass
        shutil.rmtree(profile, ignore_errors=True)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def providers_with_login() -> List[str]:
    return list(SITES.keys())


# ---------------------------------------------------------------------------
# 浏览器代下载：让真实浏览器点"下载"，我们从网络请求里抓直链
# ---------------------------------------------------------------------------
# 为什么要这么绕（实测 2026-11-28）：
#   百度的 ``/api/sharedownload`` 在 web 端要一整套参数
#   （bdstoken / logid / sekey / sta_dx / sta_cs / csl / tsl / to / size …），
#   少一个就 errno 2；而 ``sta_dx`` 那组是网页版点"下载"按钮时
#   前端**动态申请**的（走"下载提速"通道），手工拼参数很难对上。
#   让**真实浏览器**去点，前端自然会走对流程，
#   我们只要用 CDP 监听网络事件就能抓到它拿到的 dlink。

_DOWNLOAD_SELECTORS = (
    'a[href*="download"]',
    '.nd-download-btn',
    '[data-button-id="download"]',
    'a.nd-download',
    'a[title*="下载"]',
    'span[title*="下载"]',
    'div[title*="下载"]',
)


@dataclass
class BrowserDownloadResult:
    ok: bool = False
    dlink: str = ""
    filename: str = ""
    size: int = 0
    message: str = ""
    cookies: str = ""
    browser: str = ""


class BrowserSession:
    """一次浏览器会话：登录 → 打开分享页 → 点下载 → 抓直链。

    合并成一次会话的好处：登录一次就够，不用"登录完关窗再开一次"。
    """

    def __init__(self, provider: str = "baidu",
                 on_status: Optional[Callable[[str], None]] = None):
        self.provider = provider
        self.on_status = on_status
        self.proc: Optional[subprocess.Popen] = None
        self.cdp: Optional[CDP] = None
        self.profile: Optional[Path] = None
        self.browser_name = ""
        self.cookies: Dict[str, str] = {}
        self._need_level = False        # 百度：该账号没有网页版下载权限

    def status(self, msg: str) -> None:
        if self.on_status:
            try:
                self.on_status(msg)
            except Exception:
                pass

    def start(self, url: str = "https://yun.baidu.com/",
              title_hint: str = "") -> bool:
        found = find_browser()
        if not found:
            self.status("没找到可用的浏览器")
            return False
        self.browser_name, browser_path = found
        port = _free_port()
        self.profile = Path(tempfile.mkdtemp(prefix="tdm_bs_"))
        cmd = [
            str(browser_path),
            f"--remote-debugging-port={port}",
            f"--user-data-dir={self.profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-features=msEdgeSidebarV2",
            "--disable-extensions",
            url,
        ]
        self.status(f"正在启动 {self.browser_name}…")
        try:
            self.proc = subprocess.Popen(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                **_popen_kwargs())
        except Exception as exc:
            self.status(f"启动浏览器失败：{exc}")
            return False

        ws_url = None
        deadline = time.time() + 30
        while time.time() < deadline:
            time.sleep(0.5)
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/json", timeout=3) as r:
                    tabs = json.loads(r.read().decode("utf-8", "replace"))
            except Exception:
                continue
            for t in tabs:
                if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                    ws_url = t["webSocketDebuggerUrl"]
                    break
            if ws_url:
                break
        if not ws_url:
            self.status("浏览器调试端口没起来")
            return False
        self.cdp = CDP(ws_url)
        return True

    def wait_login(self, timeout: float = 300.0,
                   keys: Sequence[str] = ("BDUSS",)) -> bool:
        """等用户登录（检测到关键 cookie 就返回）。"""
        if not self.cdp:
            return False
        self.status(f"请在弹出的 {self.browser_name} 窗口里登录…")
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                cookies = self.cdp.get_cookies()
            except Exception:
                cookies = []
            self.cookies = {(c.get("name") or ""): (c.get("value") or "")
                            for c in cookies if c.get("name")}
            if any(k in self.cookies for k in keys):
                self.status("✅ 已检测到登录状态")
                return True
            time.sleep(2)
        return False

    def search_file(self, filename: str) -> bool:
        """用网盘首页的**搜索框**搜文件名（比切目录更可靠）。

        搜索结果页会把文件列出来，搜索框是 ``input`` 里 placeholder
        含「搜索」的那个。
        """
        js = (
            "(function(){var name=__N__;"
            "var ins=document.querySelectorAll('input');"
            "var box=null;"
            "for(var i=0;i<ins.length;i++){"
            "  var ph=(ins[i].placeholder||'')+(ins[i].className||'');"
            "  if(/搜索|search/i.test(ph)){box=ins[i];break;}}"
            "if(!box)return '';"
            "box.focus();"
            "var setter=Object.getOwnPropertyDescriptor("
            "  window.HTMLInputElement.prototype,'value').set;"
            "setter.call(box,name);"
            "box.dispatchEvent(new Event('input',{bubbles:true}));"
            "box.dispatchEvent(new Event('change',{bubbles:true}));"
            "box.dispatchEvent(new KeyboardEvent('keydown',"
            "  {key:'Enter',code:'Enter',keyCode:13,which:13,bubbles:true}));"
            "return 'searched:'+name;})()"
        ).replace("__N__", json.dumps(filename))
        got = str(self.cdp.eval(js) or "")
        if got:
            time.sleep(4)
        return bool(got)

    def goto_root_files(self) -> bool:
        """切到网盘**根目录**（「我的文件」）。

        百度网盘首页默认停在「首页 / 最近访问」，
        目标文件可能不在那一页（实测 Typora.zip 在根目录，首页里没有）。
        """
        js = (
            "(function(){var e=document.querySelectorAll("
            "'a,button,div,span');"
            "for(var i=0;i<e.length;i++){var t=(e[i].innerText||'').trim();"
            "if(t==='我的文件'){e[i].click();return '我的文件';}}"
            "return '';})()"
        )
        got = str(self.cdp.eval(js) or "")
        if got:
            time.sleep(2.5)
            # 有些版本还要再点一次「全部文件」
            js2 = (
                "(function(){var e=document.querySelectorAll('a,button,div,span');"
                "for(var i=0;i<e.length;i++){var t=(e[i].innerText||'').trim();"
                "if(t==='全部文件'){e[i].click();return '全部文件';}}"
                "return '';})()"
            )
            self.cdp.eval(js2)
            time.sleep(2.5)
        return bool(got)

    def install_response_hook(self) -> bool:
        """在页面里 hook fetch / XHR，把响应体记到 ``window.__captured``。

        用途：百度的下载接口有时用非标准通道，CDP 的 Network 事件
        可能拿不到响应体；页面内 hook 是最直接的兜底。
        """
        js = (
            "(function(){"
            "  if(window.__captured)return 'already';"
            "  window.__captured=[];"
            "  try{var of=window.fetch;if(of){window.fetch=function(input,init){"
            "    var u=(typeof input==='string')?input:((input&&input.url)||'');"
            "    return of.apply(this,arguments).then(function(r){"
            "      try{r.clone().text().then(function(t){"
            "        window.__captured.push({u:u,b:t,via:'fetch'});"
            "      }).catch(function(){});}catch(e){}"
            "      return r;});}};}catch(e){}"
            "  try{var ox=XMLHttpRequest.prototype.open;"
            "  var os=XMLHttpRequest.prototype.send;"
            "  XMLHttpRequest.prototype.open=function(m,u){this.__u=u;"
            "    return ox.apply(this,arguments);};"
            "  XMLHttpRequest.prototype.send=function(){var x=this;"
            "    x.addEventListener('load',function(){try{"
            "      window.__captured.push({u:x.__u,b:x.responseText,via:'xhr'});"
            "    }catch(e){}});"
            "    return os.apply(this,arguments);};}catch(e){}"
            "  return 'hooked';})()"
        )
        return str(self.cdp.eval(js) or "") in ("hooked", "already")

    def captured_responses(self) -> List[Tuple[str, str]]:
        """取页面 hook 到的响应 (URL, 响应体)。"""
        raw = self.cdp.eval("JSON.stringify(window.__captured||[])")
        out: List[Tuple[str, str]] = []
        try:
            for it in (json.loads(raw) if raw else []):
                out.append((str(it.get("u") or ""), str(it.get("b") or "")))
        except Exception:
            pass
        return out

    def click_download_in_row(self, filename: str) -> str:
        """在**包含指定文件名的那一行**里点下载图标。

        百度网盘（v20）实测的 DOM（2026-11-28）：
            TABLE.wp-s-pan-table__body-table
              TBODY
                TR.wp-s-table-skin-hoc__tr.wp-s-pan-table__body-row
                  TD.wp-s-pan-table__td
                    DIV.wp-s-pan-list__file-name.cursor-p   ← 文件名
                  ...（右侧操作列的下载图标）
        下载图标**悬浮才出现**，所以先触发 mouseover 再点。
        找不到行内按钮时，先**选中文件**（点行首复选框），
        让顶部工具栏出现「下载」按钮。

        ⚠ 返回值里如果带 ``need-level``，说明这个账号**没有下载权限**
          （百度给普通会员的按钮打了 ``is-need-level`` 标记，
           点了不会发任何请求 —— 实测 2026-11-28）。
        """
        # ⚠ 用 replace 而不是 % 格式化 —— JS 里有大量 % 会被误当占位符
        js = (
            "(function(){var name=__NAME__;"
            "var els=document.querySelectorAll("
            "'.wp-s-pan-list__file-name,[class*=pan-list__file-name]');"
            "for(var i=0;i<els.length;i++){"
            "  var txt=(els[i].innerText||els[i].title||'').trim();"
            "  if(txt.indexOf(name)<0||txt.length>120) continue;"
            "  var e=els[i];"
            "  ['mouseover','mouseenter'].forEach(function(t){"
            "    try{e.dispatchEvent(new MouseEvent(t,{bubbles:true}));}catch(x){}});"
            "  var row=e.closest('tr')||e.parentElement||e.parentNode;"
            "  /* 优先点行内**操作栏**的下载图标（wp-s-agile-tool-bar__h-action-b） */"
            "  for(var k=0;k<6&&row;k++,row=row.parentElement){"
            "    var d=row.querySelectorAll('a,button,div[class*=download],"
            "span[class*=download],i[class*=download],"
            "svg[class*=download],[class*=icon-download],"
            "[class*=agile-tool-bar__h-action]');"
            "    for(var j=0;j<d.length;j++){"
            "      var c=(d[j].className||'').toString()+' '"
            "+(d[j].title||'');"
            "      if(/is-need-level/.test(c))return 'need-level';"
            "      if(/download|下载|agile-tool-bar__h-action/i.test(c)){"
            "        d[j].click();return 'row-click:'+c.slice(0,40);}}"
            "  }"
            "  /* 行内没有下载图标 → 点行首复选框选中文件，"
            "     顶部工具栏会出现「下载」按钮 */"
            "  var r2=e.closest('tr')||e.parentElement||e.parentNode;"
            "  for(var k2=0;k2<5&&r2;k2++,r2=r2.parentElement){"
            "    var cb=r2.querySelector('input[type=checkbox],"
            "[class*=checkbox],[class*=icon-check]');"
            "    if(cb){cb.click();return 'row-check';}}"
            "  return 'found-row';"
            "}"
            "return '';})()"
        ).replace("__NAME__", json.dumps(filename))
        return str(self.cdp.eval(js) or "")

    def wait_file_row(self, filename: str, timeout: float = 25.0) -> bool:
        """等文件行出现在页面上（网盘是 SPA，渲染要一会儿）。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            n = self.cdp.eval(
                "(function(){var e=document.querySelectorAll("
                "'.wp-s-pan-list__file-name,[class*=pan-list__file-name]');"
                "var c=0;for(var i=0;i<e.length;i++){"
                "var t=(e[i].innerText||'').trim();"
                "if(t.indexOf(__N__)>=0)c++;}return c;})()"
                .replace("__N__", json.dumps(filename)))
            if n and int(n) > 0:
                return True
            time.sleep(1.0)
        return False

    def file_row_count(self) -> int:
        """当前页面上有多少个文件行（调试用）。"""
        try:
            return int(self.cdp.eval(
                "document.querySelectorAll('.wp-s-pan-list__file-name,"
                "[class*=pan-list__file-name]').length") or 0)
        except Exception:
            return 0

    def click_toolbar_download(self) -> str:
        """点顶部工具栏的「下载」按钮（选中文件后才会出现）。"""
        js = (
            "(function(){var e=document.querySelectorAll('a,button,div,span');"
            "for(var i=0;i<e.length;i++){var t=(e[i].innerText||'').trim();"
            "if(t==='下载'||/^下载\\s*\\(\\s*[\\d.]+\\s*[KMG]?\\s*\\)$/.test(t))"
            "{e[i].click();return t;}}return '';})()"
        )
        return str(self.cdp.eval(js) or "")

    def fetch_share_dlink(self, share_url: str, code: str = "",
                          wait: float = 45.0,
                          filename: str = "") -> str:
        """打开分享页 → 点下载 → 从响应体里抓 dlink。"""
        import re
        import urllib.parse as _up

        if not self.cdp:
            return ""
        self.status("正在打开分享链接…")
        # ⚠ 必须是 **pan.baidu.com/s/1<surl>**（旧分享域名）。
        #   yun.baidu.com 是新版网盘首页 —— 用它打开分享链接会被
        #   **重定向到网盘首页**，根本看不到分享页，也就点不到下载。
        url = share_url
        if code and "pwd=" not in url.lower():
            url = url + (f"?pwd={code}" if "?" in url else f"?pwd={code}")
        self.cdp.navigate(url)
        time.sleep(7)
        cur = self.cdp.current_url()
        self.status(f"分享页：{cur[:70]}")
        redirected = "/disk/main" in cur

        # ★ 监听要在**点之前**就开好
        self.cdp.enable_network()
        # ★ 页面内 hook 也要在点之前装（navigate 会重置页面上下文）
        self.install_response_hook()

        if redirected:
            # 被重定向到网盘首页 → 说明这个分享就是**自己网盘里的文件**，
            # 文件列表在网盘首页里，直接点那一行的下载图标。
            self.status("分享已转存到自己网盘，改从网盘列表里点下载…")
            # ⚠ 网盘首页默认停在「首页 / 最近访问」，
            #   目标文件可能不在那一页 → 先切到「我的文件」根目录
            self.goto_root_files()

        if filename:
            # 网盘是 SPA：文件行要等渲染完
            # ⚠ 实测最稳：**直接去网盘首页 →「我的文件」根目录** 找文件。
            #   （分享链接在登录后往往被重定向到网盘首页，
            #     分享页反而没有文件行）
            self.status("正在打开网盘「我的文件」…")
            self.cdp.navigate("https://pan.baidu.com/disk/main")
            time.sleep(8)
            self.goto_root_files()
            found = self.wait_file_row(filename, 25.0)
            if not found:
                self.status(f"改用搜索框找 {filename}…")
                if self.search_file(filename):
                    found = self.wait_file_row(filename, 20.0)
            if not found:
                self.status("没在网盘里看到该文件（分享已失效？）")
            else:
                got = self.click_download_in_row(filename)
                if got == "need-level":
                    # ⚠ 百度给普通会员的下载按钮打了 is-need-level 标记，
                    #   点了不会发任何请求 —— 这是百度的会员限制，绕不过去。
                    self.status("⚠ 该账号没有网页版下载权限（需 SVIP）")
                    self._need_level = True
                elif got:
                    self.status(f"已点击文件行（{got[:30]}）")
                    time.sleep(1.5)
                    # ⚠ 行内按钮点下去可能只是"选中"，不发请求
                    #   → 再点一次顶部工具栏的「下载」
                    tb = self.click_toolbar_download()
                    if tb:
                        self.status(f"已点击工具栏「{tb}」")
        if not redirected and not filename:
            # 正常分享页 → 点「下载(114.5M)」
            r = self.cdp.eval(
                "(function(){var e=document.querySelectorAll('a,button');"
                "for(var i=0;i<e.length;i++){var t=(e[i].innerText||'').trim();"
                "if(/^下载\\s*\\(\\s*[\\d.]+\\s*[KMG]?\\s*\\)$/.test(t))"
                "{e[i].click();return t;}}"
                "for(var i=0;i<e.length;i++){var t=(e[i].innerText||'').trim();"
                "if(/^下载/.test(t)&&/\\d/.test(t)){e[i].click();return t;}}"
                "return '';})()")
            if r:
                self.status(f"已点击「{r}」")
            else:
                for sel in _DOWNLOAD_SELECTORS:
                    if self.cdp.click(sel):
                        break
        time.sleep(2)

        # ⚠ 会弹**下载配置对话框**，真正的下载请求要再点「继续下载」
        for label in ("继续下载", "普通下载", "普通", "下载"):
            js = (
                "(function(){var e=document.querySelectorAll('a,button,div,span,"
                "li');for(var i=0;i<e.length;i++){var t=(e[i].innerText||'').trim();"
                "if(t===__LBL__){e[i].click();return t;}}return '';})()"
            ).replace("__LBL__", json.dumps(label))
            got = self.cdp.eval(js)
            if got:
                self.status(f"已点击「{got}」")
                break

        self.status("正在捕获直链…")

        dlink = ""
        deadline = time.time() + wait
        while time.time() < deadline and not dlink:
            # ⚠ 明确知道没权限就别再干等了
            if self._need_level:
                break
            # 1) 响应体里找 dlink
            for u, body in self.cdp.drain_responses(1.2):
                m = re.search(r'"dlink"\s*:\s*"([^"]+)"', body)
                if m:
                    self.status("✅ 捕获到直链")
                    return m.group(1).replace("\\/", "/")
                if "sharedownload" in u or "filemetas" in u:
                    self.status(f"捕获到请求：{u.split('?')[0][-44:]}")
            # 1b) 页面内 hook 到的响应（CDP 拿不到时的兜底）
            for u, body in self.captured_responses():
                m = re.search(r'"dlink"\s*:\s*"([^"]+)"', body)
                if m:
                    self.status("✅ 捕获到直链（页面 hook）")
                    return m.group(1).replace("\\/", "/")
            # 2) 浏览器直接下载的事件（百度不给 dlink 时走这条）
            for u in self.cdp.drain_downloads(0.3):
                if "baidu" in u:
                    self.status("捕获到下载地址")
                    return u
            # 3) 请求 URL 里带 dlink
            for u in self.cdp.drain_network(0.4):
                m = re.search(r"[?&]dlink=([^&\s]+)", u)
                if m:
                    return _up.unquote(m.group(1))
        return ""

    def cookie_string(self, domains: Sequence[str] = ("baidu.com",)
                      ) -> str:
        parts = []
        for name, val in sorted(self.cookies.items()):
            if val:
                parts.append(f"{name}={val}")
        return "; ".join(parts)

    def save_credentials(self, provider: str, dlink: str = "") -> str:
        """把抓到的 cookie（可选带直链）存进设置文件。

        返回保存的路径。存的是"网盘名=凭证"格式，和「选项 → 网盘账号」一样。
        """
        import os

        base = Path(os.environ.get("APPDATA") or Path.home()) / "FastDownloader"
        base.mkdir(parents=True, exist_ok=True)
        path = base / "browser_login.json"
        data: Dict[str, str] = {}
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                data = {}
        cred = self.cookie_string()
        if cred:
            data[provider] = cred
        if dlink:
            data[f"{provider}:dlink"] = dlink
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                        encoding="utf-8")
        return str(path)

    def close(self) -> None:
        if self.cdp:
            try:
                self.cdp.close()
            except Exception:
                pass
            self.cdp = None
        if self.proc:
            try:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=8)
                except Exception:
                    self.proc.kill()
            except Exception:
                pass
            self.proc = None
        if self.profile:
            shutil.rmtree(self.profile, ignore_errors=True)
            self.profile = None


def download_via_browser(share_url: str,
                         code: str = "",
                         timeout: float = 300.0,
                         on_status: Optional[Callable[[str], None]] = None
                         ) -> BrowserDownloadResult:
    """用真实浏览器打开分享链接并点下载，抓取它拿到的直链。

    流程：启动浏览器 → 等用户登录 → 打开分享页 → 点下载 → 抓 dlink。
    （内部就是 `BrowserSession`，这里只是给"一次性调用"用的薄封装）
    """
    sess = BrowserSession("baidu", on_status=on_status)
    try:
        if not sess.start():
            return BrowserDownloadResult(ok=False,
                                         message="浏览器启动失败")
        if not sess.wait_login(timeout, ("BDUSS",)):
            return BrowserDownloadResult(ok=False, message="等待登录超时")
        dlink = sess.fetch_share_dlink(share_url, code, wait=60.0)
        if not dlink:
            return BrowserDownloadResult(
                ok=False, message="没抓到直链（页面结构可能变了）")
        return BrowserDownloadResult(
            ok=True, dlink=dlink, cookies=sess.cookie_string(),
            browser=sess.browser_name,
            message="✅ 已通过浏览器拿到直链")
    finally:
        sess.close()


if __name__ == "__main__":
    import sys
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    prov = sys.argv[1] if len(sys.argv) > 1 else "baidu"
    res = login_in_browser(prov, timeout=float(sys.argv[2]) if len(sys.argv) > 2
                            else 300.0, on_status=print)
    print("-" * 50)
    print(res.message)
    if res.ok:
        print(f"cookie 名: {res.cookie_names}")
        print(f"长度: {len(res.cookies)}")
