"""从本机浏览器**自动**读取网盘 Cookie —— 用户全程不需要复制粘贴任何东西。

背景：
    网盘直链大多要登录态，而登录态藏在浏览器 Cookie 里。之前的做法是让用户
    自己去 F12 → Application → 复制 Cookie，既麻烦又容易漏掉 HttpOnly 项。

本模块的做法：
    1. 扫描本机已安装的 Chromium 系浏览器（Chrome / Edge / Brave / Opera /
       360 / QQ / 搜狗 / Vivaldi …）
    2. 把它的 `Cookies` SQLite 库**复制到临时目录**（避开文件锁）
    3. 用 Windows DPAPI 解开 `Local State` 里的 AES-256-GCM 密钥
    4. 解密 `v10`/`v11` 加密的 cookie 值
    5. 按域名筛出网盘相关的 cookie，拼成可直接填进「选项 → 网盘账号」的格式

    **全程不读取、不打印任何 cookie 明文**（只在内存里拼成凭证串）。

⚠ 一个绕不过去的系统限制（实测结论）：
    Chrome/Edge **运行时**会以独占方式打开 `Cookies` 文件，任何进程都读不到
    （WinError 32 只读也不行、CopyFile 也不行、Volume Shadow 才能绕过）。
    所以：**浏览器必须先退出**才能读。本模块会检测到"正在运行"并给出
    一键关闭浏览器的入口，而不是让用户去猜为什么读不到。

用法:
    from browser_cookies import scan_all, format_settings_lines
    for r in scan_all():
        print(r.browser, r.status, list(r.providers))
    lines = format_settings_lines(scan_all())   # → "baidu=BDUSS=...\nquark=..."
"""
from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wt
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

__all__ = [
    "BrowserInfo", "ScanResult", "detect_browsers", "scan_all", "scan_one",
    "format_settings_lines", "close_browser", "NETDISK_RULES",
]

_CREATE_NO_WINDOW = 0x08000000

# ---------------------------------------------------------------------------
# 网盘域名规则（长的排前面，匹配时是「等于或以 .domain 结尾」）
# ---------------------------------------------------------------------------
NETDISK_RULES: List[Tuple[str, str]] = [
    ("pan.baidu.com", "baidu"), ("baidu.com", "baidu"),
    ("aliyundrive.com", "aliyun"), ("alipan.com", "aliyun"),
    ("pan.quark.cn", "quark"), ("quark.cn", "quark"),
    ("drive.uc.cn", "uc"), ("uc.cn", "uc"),
    ("123pan.com", "123pan"), ("123865.com", "123pan"),
    ("cloud.189.cn", "189"), ("189.cn", "189"),
    ("yun.139.com", "mcloud"), ("139.com", "mcloud"),
    ("pan.xunlei.com", "xunlei"), ("xunlei.com", "xunlei"),
    ("lanzou.com", "lanzou"), ("lanzoux.com", "lanzou"),
    ("lanzoui.com", "lanzou"), ("lanzoub.com", "lanzou"),
    ("lanzn.com", "lanzou"),
    ("ctfile.com", "ctfile"),
]

# ---------------------------------------------------------------------------
# 浏览器清单
# ---------------------------------------------------------------------------
_LOCAL = os.environ.get("LOCALAPPDATA", "")
_APPDATA = os.environ.get("APPDATA", "")

# 网盘**客户端**（不是浏览器）—— 它们的 cookie 库是明文，比浏览器更好读
# 百度网盘客户端：%APPDATA%\baidunetdisk\Network\Cookies（Chromium 内核，明文）
NETDISK_CLIENTS: List[Tuple[str, List[str], List[str]]] = [
    ("百度网盘客户端", ["BaiduNetdisk.exe", "BaiduNetdiskRender.exe"],
     [_APPDATA + r"\baidunetdisk"]),
    ("百度网盘客户端(旧版)", ["BaiduNetdisk.exe"],
     [_APPDATA + r"\baidu\BaiduNetdisk"]),
]


@dataclass
class BrowserInfo:
    name: str
    procs: List[str]                     # 进程名（用于检测是否在运行）
    user_data: Optional[Path] = None      # Chromium User Data 目录
    cookies_file: Optional[Path] = None   # 实际的 Cookies 文件
    kind: str = "chromium"                # chromium / chromium_raw_key（搜狗等）

    @property
    def installed(self) -> bool:
        return self.cookies_file is not None and self.cookies_file.exists()


def _find_cookies(user_data: Optional[Path]) -> Optional[Path]:
    """Chromium 的 Cookies 可能在 Default/ 或 Default/Network/ 下。"""
    if not user_data or not user_data.exists():
        return None
    profiles: List[Path] = []
    default = user_data / "Default"
    if default.exists():
        profiles.append(default)
    # 其它 profile（Profile 1 / Guest Profile …）
    for d in sorted(user_data.iterdir()):
        if d.is_dir() and d != default and d.name not in (
                "System Profile", "Crashpad", "ShaderCache", "GrShaderCache",
                "BrowserMetrics", "Safe Browsing", "component_crx_cache",
                "Extensions", "Local Storage", "Session Storage",
                "IndexedDB", "File System", "Service Worker", "GPUCache"):
            profiles.append(d)
    for p in profiles:
        for rel in ("Network/Cookies", "Cookies"):
            f = p / rel
            if f.exists():
                return f
    return None


def _find_sogou_cookies(root: Optional[Path]) -> Optional[Path]:
    """搜狗高速浏览器：用户数据在 %APPDATA%\\SogouExplorer\\Webkit。

    结构与 Chromium 不同：
        Webkit\\Local State
        Webkit\\Default\\Cookies
        Webkit\\Profile 4294967295\\Cookies   ← 搜狗的"用户2"
    """
    if not root or not root.exists():
        return None
    webkit = root / "Webkit"
    if not webkit.exists():
        webkit = root
    # 先 Default，再其它 profile
    for p in sorted(webkit.iterdir()):
        if p.is_dir() and (p / "Cookies").exists():
            return p / "Cookies"
    if (webkit / "Cookies").exists():
        return webkit / "Cookies"
    return None


def _candidates() -> List[Tuple[str, List[str], List[str]]]:
    """(显示名, 进程名, User Data 候选路径)。"""
    return [
        ("Chrome", ["chrome.exe"],
         [_LOCAL + r"\Google\Chrome\User Data"]),
        ("Chrome Beta", ["chrome.exe"],
         [_LOCAL + r"\Google\Chrome Beta\User Data"]),
        ("Edge", ["msedge.exe"],
         [_LOCAL + r"\Microsoft\Edge\User Data"]),
        ("Brave", ["brave.exe"],
         [_LOCAL + r"\BraveSoftware\Brave-Browser\User Data"]),
        ("Opera", ["opera.exe"],
         [_APPDATA + r"\Opera Software\Opera Stable"]),
        ("Opera GX", ["opera.exe"],
         [_APPDATA + r"\Opera Software\Opera GX Stable"]),
        ("Vivaldi", ["vivaldi.exe"],
         [_LOCAL + r"\Vivaldi\User Data"]),
        ("360 极速浏览器", ["360chrome.exe", "360chromeX.exe"],
         [_LOCAL + r"\360Chrome\Chrome\User Data",
          _LOCAL + r"\360ChromeX\User Data"]),
        ("360 安全浏览器", ["360se.exe"],
         [_APPDATA + r"\360se6\User Data",
          _LOCAL + r"\360se6\User Data"]),
        ("QQ 浏览器", ["qqbrowser.exe"],
         [_LOCAL + r"\Tencent\QQBrowser\User Data",
          _APPDATA + r"\Tencent\QQBrowser\User Data"]),
        ("搜狗浏览器", ["sogouexplorer.exe", "SogouExplorer.exe"],
         [_APPDATA + r"\SogouExplorer\Webkit",
          _LOCAL + r"\SogouExplorer\Webkit",
          _APPDATA + r"\SogouExplorer\User Data",
          _LOCAL + r"\SogouExplorer\User Data"]),
    ]


def detect_browsers() -> List[BrowserInfo]:
    """扫描本机已安装的浏览器（只找 Cookies 文件，不读内容）。"""
    out: List[BrowserInfo] = []
    for name, procs, paths in _candidates():
        info = BrowserInfo(name=name, procs=list(procs))
        is_sogou = "搜狗" in name
        for p in paths:
            if not p:
                continue
            path = Path(p)
            if is_sogou:
                f = _find_sogou_cookies(path)
                if f:
                    # 搜狗的 Local State 在 Webkit/ 下（Cookies 所在目录的上一级）
                    info.user_data = f.parent.parent
                    info.cookies_file = f
                    info.kind = "chromium_raw_key"
                    break
                continue
            f = _find_cookies(path)
            if f:
                info.user_data = Path(p)
                info.cookies_file = f
                break
        out.append(info)

    # 网盘客户端（cookie 明文，比浏览器好读）
    for name, procs, paths in NETDISK_CLIENTS:
        info = BrowserInfo(name=name, procs=list(procs), kind="plaintext")
        for p in paths:
            if not p:
                continue
            f = _find_client_cookies(Path(p))
            if f:
                info.user_data = Path(p)
                info.cookies_file = f
                break
        out.append(info)
    return out


def _find_client_cookies(root: Path) -> Optional[Path]:
    """找网盘客户端的 Cookie 库。

    百度网盘客户端（Chromium 内核）：``<root>/Network/Cookies``
    —— 里面的值是**明文**，不需要解密。
    """
    if not root or not root.exists():
        return None
    for rel in (r"Network\Cookies", "Cookies", r"browsercache\Network\Cookies"):
        f = root / rel
        if f.exists():
            return f
    return None


# ---------------------------------------------------------------------------
# 进程检测
# ---------------------------------------------------------------------------
def _running(names: Sequence[str]) -> bool:
    """检测进程是否在跑（不引入 psutil 依赖）。

    Windows 用 ``tasklist``；其它平台用 ``ps``（macOS/Linux 都有）。
    """
    targets = set(names)
    if not targets:
        return False
    if IS_WINDOWS:
        for n in targets:
            try:
                r = subprocess.run(
                    ["tasklist", "/FI", f"IMAGENAME eq {n}", "/NH"],
                    capture_output=True, text=True, encoding="utf-8",
                    errors="replace", creationflags=_CREATE_NO_WINDOW,
                    timeout=15)
                if n.lower() in (r.stdout or "").lower():
                    return True
            except Exception:
                continue
        return False

    # POSIX：ps -eo comm=
    try:
        r = subprocess.run(["ps", "-eo", "comm="], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=15)
        procs = {line.strip().lower() for line in (r.stdout or "").splitlines()
                 if line.strip()}
    except Exception:
        return False
    return any(n.lower() in procs for n in targets)


def browser_running(info: BrowserInfo) -> bool:
    return _running(info.procs)


def close_browser(names: Sequence[str], settle: float = 2.0) -> int:
    """关闭浏览器：先优雅发关闭消息，2 秒后没退出再强制结束。

    实测：纯优雅关闭（不带 /F）对 Chrome 经常无效（后台进程会把它拉起来），
    所以这里做「先礼后兵」两步。返回真正关掉的浏览器个数。
    """
    import time
    targets = sorted(set(names))
    if not targets:
        return 0
    # 只统计「原本在跑」的，避免把不存在的进程也算成"关掉了"
    initial = [n for n in targets if _running([n])]
    if not initial:
        return 0
    for n in targets:
        if not IS_WINDOWS:
            continue        # 非 Windows 不主动杀进程（由用户自己关）
        try:
            subprocess.run(["taskkill", "/IM", n, "/T"],
                           capture_output=True, creationflags=_CREATE_NO_WINDOW,
                           timeout=20)
        except Exception:
            continue
    if settle:
        time.sleep(settle)
    closed = 0
    for n in initial:
        if _running([n]):
            if IS_WINDOWS:
                try:
                    subprocess.run(["taskkill", "/F", "/IM", n, "/T"],
                                   capture_output=True,
                                   creationflags=_CREATE_NO_WINDOW, timeout=20)
                except Exception:
                    continue
        if not _running([n]):
            closed += 1
    return closed


# ---------------------------------------------------------------------------
# DPAPI / AES-GCM 解密
# ---------------------------------------------------------------------------
# ⚠ DPAPI 是 **Windows 专有**。非 Windows（Linux/macOS）上整个
#   「读浏览器 Cookie」功能不可用 —— 相关调用要优雅降级，
#   不能在 import 阶段就炸掉（否则 CI 在 Ubuntu 上直接 collection error）。
IS_WINDOWS = sys.platform.startswith("win")

if IS_WINDOWS:
    import ctypes.wintypes as wt

    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wt.DWORD), ("lpData", ctypes.c_void_p)]
else:                                   # pragma: no cover - 仅占位
    wt = None

    class _DATA_BLOB(ctypes.Structure):  # type: ignore[no-redef]
        _fields_ = [("cbData", ctypes.c_uint), ("lpData", ctypes.c_void_p)]


def _dpapi(data: bytes) -> bytes:
    """Windows DPAPI 解密（纯 ctypes，不依赖 pywin32）。

    非 Windows 平台直接抛 RuntimeError（调用方应先判 IS_WINDOWS）。
    """
    if not IS_WINDOWS:
        raise RuntimeError("DPAPI 只在 Windows 上可用")
    crypt32 = ctypes.windll.crypt32
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB), ctypes.c_void_p,
        ctypes.POINTER(_DATA_BLOB), ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_uint, ctypes.POINTER(_DATA_BLOB)]
    crypt32.CryptUnprotectData.restype = wt.BOOL
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.c_void_p))
    blob_out = _DATA_BLOB()
    if not crypt32.CryptUnprotectData(ctypes.byref(blob_in), None, None, None,
                                      None, 0, ctypes.byref(blob_out)):
        raise OSError("CryptUnprotectData failed (err=%d)"
                      % ctypes.GetLastError())
    try:
        return ctypes.string_at(blob_out.lpData, blob_out.cbData)
    finally:
        free = ctypes.windll.kernel32.LocalFree
        free.argtypes = [ctypes.c_void_p]
        free.restype = ctypes.c_void_p
        free(blob_out.lpData)


def chrome_aes_key(user_data: Path, raw_key: bool = True) -> bytes:
    """从 `Local State` 取出 AES-256-GCM 密钥（v10/v11 cookie 用）。

    ⚠ 派生方式（实测 2026-11，Windows）：
        `Local State` → `os_crypt.encrypted_key` → base64 解码 → 去掉
        `DPAPI` 前缀 → **Windows DPAPI 解密** → 得到的 32 字节**直接**
        就是 AES key，**不做任何哈希派生**。
        （Chrome 605 条 / 搜狗 392 条 cookie 全部实测通过）

        ⚠ 别和另一个 SHA-256 搞混：cookie 明文里带的
        `sha256(host_key)` 前缀是**明文自带**的校验前缀，
        跟 key 派生无关（见 `decrypt_value`）。

    参数 `raw_key` 保留是为了将来遇到别的派生方式时能切换；
    默认 True = 实测正确的行为。
    """
    ls = user_data / "Local State"
    if not ls.exists():
        raise FileNotFoundError("Local State 不存在")
    cfg = json.loads(ls.read_text(encoding="utf-8"))
    enc = (cfg.get("os_crypt") or {}).get("encrypted_key")
    if not enc:
        raise ValueError("Local State 里没有 os_crypt.encrypted_key")
    raw = base64.b64decode(enc)
    if raw.startswith(b"DPAPI"):
        raw = raw[5:]
    key = _dpapi(raw)
    if raw_key:
        return key
    return hashlib.sha256(key).digest()


def has_app_bound_key(user_data: Path) -> bool:
    """Chrome 127+ 的 App-Bound Encryption（v20 cookie）标记。"""
    try:
        cfg = json.loads((user_data / "Local State").read_text(encoding="utf-8"))
        return bool((cfg.get("os_crypt") or {}).get("app_bound_encrypted_key"))
    except Exception:
        return False


def crypto_available() -> bool:
    """解密依赖（cryptography）是否可用 —— 缺了要在界面上明说，别静默失败。"""
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: F401
        return True
    except Exception:
        return False


def decrypt_value(key: bytes, encrypted: bytes, plain: str, host: str = "",
                  gcm: Optional[object] = None) -> Tuple[Optional[str], str]:
    """解一条 cookie。

    返回 (明文 or None, 状态)：
        "ok" / "plain" / "abe"（v20 无法本地解）/ "fail"

    ⚠ 实测（2026-11，Chrome/Windows，603 条样本 100% 命中）：
        解出来的明文结构是  ``sha256(host_key) + cookie值``
        —— 前 32 字节是域名的 SHA-256，**不是 cookie 值的一部分**。

        这个规则是**自校验**的：前 32 字节正好等于 sha256(host) 才剥，
        对不上就原样返回（标准 Chrome 是没有这个前缀的，两种情况都覆盖）。

    明文用 **latin-1** 解码：cookie 值本质是字节，latin-1 能无损往返，
    保证放得进 HTTP Cookie 头（用 utf-8 解码遇到二进制会产生 U+FFFD，
    进头时直接 UnicodeEncodeError: 'latin-1' codec can't encode）。
    """
    if encrypted:
        pref = encrypted[:3]
        if pref in (b"v10", b"v11"):
            try:
                if gcm is None:
                    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
                    gcm = AESGCM(key)
                raw = gcm.decrypt(encrypted[3:15], encrypted[15:], None)
            except Exception:
                return None, "fail"
            # 前 32 字节是 sha256(host) 的按自校验规则剥掉
            if host and len(raw) >= 32 and \
                    raw[:32] == hashlib.sha256(
                        host.encode("utf-8", "replace")).digest():
                raw = raw[32:]
            return raw.decode("latin-1"), "ok"
        if pref == b"v20":
            return None, "abe"          # Chrome 127+ ABE，本地解不了
        return None, "fail"
    if plain:
        return plain, "plain"
    return None, "fail"


# ---------------------------------------------------------------------------
# 读 Cookie 库
# ---------------------------------------------------------------------------
def _copy_db(src: Path, dst: Path, retries: int = 6, delay: float = 0.4) -> bool:
    """把 Cookies 拷到临时目录（SQLite 文件可能被浏览器占着）。

    实测：浏览器**运行时**整个文件是独占锁，怎么拷都失败 —— 那是系统级限制，
    只能靠"先关浏览器"。这里做有限次重试以覆盖瞬时锁。
    """
    import time
    for i in range(retries):
        try:
            shutil.copy2(src, dst)
            return True
        except PermissionError:
            if i == retries - 1:
                return False
            time.sleep(delay)
        except OSError:
            if i == retries - 1:
                return False
            time.sleep(delay)
    return False


def _can_copy(src: Optional[Path]) -> bool:
    """试探 Cookie 库现在能不能复制（判断是否被独占锁）。

    浏览器运行时：Chrome/Edge 会锁死（拷不了），搜狗等不锁（能拷）。
    """
    if src is None:
        return False
    tmp = Path(tempfile.mkdtemp(prefix="tdm_probe_"))
    dst = tmp / "C"
    try:
        return _copy_db(src, dst, retries=1)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@dataclass
class ScanResult:
    browser: str
    status: str = "ok"                   # ok/locked/not_installed/no_key/...
    detail: str = ""
    running: bool = False
    providers: Dict[str, str] = field(default_factory=dict)
    cookie_count: int = 0
    abe: bool = False                    # 是否带 App-Bound Encryption

    @property
    def ok(self) -> bool:
        return self.status == "ok" and bool(self.providers)


def _host_provider(host: str) -> Optional[str]:
    h = (host or "").lower().lstrip(".")
    for rule, prov in NETDISK_RULES:
        if h == rule or h.endswith("." + rule):
            return prov
    return None


def read_rows(db: Path) -> List[Tuple[str, str, bytes, str]]:
    """读出 (host_key, name, encrypted_value, value)。"""
    con = sqlite3.connect(str(db))
    try:
        con.text_factory = bytes          # BLOB/TEXT 都当字节，避免 UTF-8 报错
        rows = con.execute(
            "SELECT host_key, name, encrypted_value, value FROM cookies"
        ).fetchall()
    finally:
        con.close()
    out = []
    for hk, nm, ev, val in rows:
        out.append((hk.decode("utf-8", "replace"),
                    nm.decode("utf-8", "replace"),
                    ev or b"",
                    val.decode("utf-8", "replace") if isinstance(val, bytes)
                    else (val or "")))
    return out


def extract_providers(rows: List[Tuple[str, str, bytes, str]],
                       key: Optional[bytes],
                       providers: Optional[Sequence[str]] = None
                       ) -> Tuple[Dict[str, str], int, int]:
    """把 cookie 行聚合成 {provider: "k=v; k2=v2"}。

    返回 (结果, 解密失败数, ABE 条数)。
    """
    buckets: Dict[str, Dict[str, str]] = {}
    fails = abe = 0
    for host, name, enc, plain in rows:
        prov = _host_provider(host)
        if not prov:
            continue
        if providers and prov not in providers:
            continue
        val = None
        if enc:
            if key is None:
                fails += 1
                continue
            val, st = decrypt_value(key, enc, plain, host=host)
            if st == "abe":
                abe += 1
                continue
            if st == "fail":
                fails += 1
                continue
        elif plain:
            val = plain
        if val is None:
            continue
        buckets.setdefault(prov, {})[name] = val
    # 合并同一 provider 下不同 host 的 cookie
    return {k: "; ".join(f"{n}={v}" for n, v in sorted(c.items()))
            for k, c in sorted(buckets.items())}, fails, abe


def scan_one(info: BrowserInfo,
             providers: Optional[Sequence[str]] = None,
             force_read: bool = False) -> ScanResult:
    """扫描单个浏览器。"""
    r = ScanResult(browser=info.name)
    if not info.installed:
        r.status = "not_installed"
        r.detail = "未安装"
        return r

    if not crypto_available():
        r.status = "no_dep"
        r.detail = "缺少解密依赖 cryptography（pip install cryptography）"
        return r

    r.running = browser_running(info)
    if r.running and not force_read:
        # 浏览器在运行时，Cookie 库**通常**被独占锁住；但搜狗等浏览器
        # 不锁库，可以直接读 —— 所以先试着拷一份，拷成功就继续。
        if not _can_copy(info.cookies_file):
            r.status = "locked"
            r.detail = "浏览器正在运行，Cookie 库被独占，需先退出"
            return r

    assert info.user_data is not None and info.cookies_file is not None
    plaintext = (info.kind == "plaintext")
    if not plaintext:
        r.abe = has_app_bound_key(info.user_data)

    tmp = Path(tempfile.mkdtemp(prefix="tdm_ck_"))
    db = tmp / "Cookies"
    try:
        if not _copy_db(info.cookies_file, db):
            r.status = "locked"
            r.detail = "Cookie 库被占用（浏览器未完全退出，或被安全软件锁住）"
            return r

        if plaintext:
            # 网盘客户端：cookie 值是明文，不需要 key
            key = None
        else:
            try:
                # 实测所有 Chromium 系（含搜狗）都是 DPAPI 原样当 key
                key = chrome_aes_key(info.user_data, raw_key=True)
            except Exception as e:
                r.status = "no_key"
                r.detail = f"解不开 Local State 密钥: {e}"
                return r

        try:
            rows = read_rows(db)
        except Exception as e:
            r.status = "no_key"
            r.detail = f"读 Cookie 库失败: {e}"
            return r
        r.cookie_count = len(rows)

        provs, fails, abe = extract_providers(rows, key, providers)
        r.providers = provs
        if abe and not provs:
            r.status = "abe"
            r.detail = (f"这个浏览器的 cookie 用了 Chrome 127+ 的 "
                        f"App-Bound Encryption（v20），本地无法解密；"
                        f"请改用 Chrome/旧版，或手动粘贴 Cookie")
            return r
        if not provs:
            r.status = "no_netdisk"
            r.detail = (f"读到 {len(rows)} 条 cookie，但没有网盘相关的"
                        + (f"（{fails} 条解密失败）" if fails else ""))
            return r
        r.status = "ok"
        parts = []
        if fails:
            parts.append(f"{fails} 条解密失败")
        if abe:
            parts.append(f"{abe} 条为 v20 跳过")
        r.detail = "、".join(parts)
        return r
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def scan_all(providers: Optional[Sequence[str]] = None,
             include_locked: bool = True) -> List[ScanResult]:
    """扫描全部浏览器。默认把"被锁"的也返回（好在界面上提示）。"""
    out: List[ScanResult] = []
    for info in detect_browsers():
        if not info.installed:
            continue                       # 没装的不打扰用户
        res = scan_one(info, providers=providers)
        if res.status == "locked" and not include_locked:
            continue
        out.append(res)
    return out


def format_settings_lines(results: List[ScanResult]) -> str:
    """把扫描结果拼成「选项 → 网盘账号」的文本格式（每行 provider=凭证）。

    ⚠ 多个来源要**合并**而不是取第一个 —— 例如：
        百度网盘客户端提供 `BDUSS`（登录态，能拿直链），
        浏览器提供 `BDCLND`/`BAIDUID` 等（分享页解析需要）。
        缺一个就可能取不到直链，所以要把各来源的 cookie 拼到一行里。

    同名 cookie 的优先级：带登录态的（BDUSS/STOKEN/__pus 等关键 cookie）
    优先于游客态的；否则先来的赢。
    """
    merged: Dict[str, Dict[str, str]] = {}
    order: List[str] = []
    # 关键 cookie：出现即视为"高价值"，排序时靠前
    important = ("BDUSS", "STOKEN", "PSTOKEN", "__pus", "access_token",
                 "refresh_token", "authorization")
    for r in results:
        for prov, cookie in r.providers.items():
            if prov not in merged:
                merged[prov] = {}
                order.append(prov)
            for part in cookie.split("; "):
                name, _, val = part.partition("=")
                if not name:
                    continue
                old = merged[prov].get(name)
                if old is None:
                    merged[prov][name] = val
                elif name in important and name not in old:
                    merged[prov][name] = val
    lines = []
    for prov in sorted(merged):
        pairs = [f"{n}={v}" for n, v in merged[prov].items() if v]
        if pairs:
            lines.append(f"{prov}=" + "; ".join(pairs))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 命令行自检
# ---------------------------------------------------------------------------
def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    print("浏览器 Cookie 自动读取自检")
    print("=" * 66)
    browsers = detect_browsers()
    installed = [b for b in browsers if b.installed]
    print(f"已安装的浏览器: {[b.name for b in installed] or '（无）'}")
    results = scan_all()
    if not results:
        print("没找到任何带 Cookie 库的浏览器")
        return 0
    print()
    for r in results:
        mark = {"ok": "✅", "locked": "🔒", "not_installed": "✗",
                "no_netdisk": "·", "no_key": "⚠", "abe": "⚠"}.get(r.status, "?")
        print(f"  {mark} {r.browser:14} {r.status:14} "
              f"running={int(r.running)} cookies={r.cookie_count} "
              f"providers={list(r.providers)}")
        if r.detail:
            print(f"      {r.detail}")
    lines = format_settings_lines(results)
    print()
    if lines:
        print("可直接粘进「选项 → 网盘账号」的行（凭证内容已隐去）:")
        for ln in lines.splitlines():
            k, _, v = ln.partition("=")
            print(f"  {k}=<{len(v)} 字符已隐去>")
    else:
        print("（没有可用的网盘凭证）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
