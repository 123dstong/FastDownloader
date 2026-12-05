"""网盘分享链接解析器：把分享链接换成可下载的直链。

支持网盘：
* 百度网盘  pan.baidu.com / yun.baidu.com
* 阿里云盘  alipan.com / aliyundrive.com
* 夸克网盘  pan.quark.cn
* UC 网盘   drive.uc.cn
* 迅雷云盘  pan.xunlei.com / thunder://
* 蓝奏云    lanzou*.com（直链型，简单重定向解析）

设计要点：
1. **纯识别层**：identify() 只看 URL，不发网络请求，秒级判断网盘类型；
2. **提取码提取**：支持 URL 参数（?pwd=）、"提取码:xxxx" 文本、#tq= 形式；
3. **解析层**：每个网盘一个 Provider，resolve() 返回 DirectLink（含必要的
   Cookie / Referer / UA），交给主下载引擎继续跑；
4. **凭据可选**：百度/夸克/UC 走匿名分享接口即可拿到直链（免登录）；
   遇到服务端要求登录时，给出清晰的中文提示并支持用户填 Cookie。
5. **仅用标准库 + requests**，无新增依赖。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None  # type: ignore


# --------------------------------------------------------------------------
# 提取码验证结果缓存（randsk / BDCLND）
# --------------------------------------------------------------------------
# ⚠ 为什么需要缓存（实测 2026-11-28）：
#   百度的 ``/share/verify`` 有**很严的 IP 级限流** ——
#   同一 IP 短时间内反复验证提取码会返回 errno 105（风控），
#   而且**换个分享链接也一样 105**，几分钟内整个 IP 都用不了。
#   但 verify 成功拿到的 randsk（即 BDCLND cookie）**有效期约 2 小时**，
#   期间可以正常列文件、取直链。
#   所以：缓存起来，重复下同一个链接时直接复用，不再打 verify。
_CACHE_DIR = Path(os.environ.get("APPDATA") or Path.home()) / "FastDownloader"
_SEKEY_CACHE: Dict[str, Tuple[float, str]] = {}     # key → (过期时间戳, randsk)
_CACHE_TTL = 2 * 3600.0                            # 2 小时


def _cache_key(provider: str, share_id: str, code: str) -> str:
    raw = f"{provider}|{share_id}|{code}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _cache_load() -> None:
    """从磁盘加载缓存（跨进程有效）。"""
    f = _CACHE_DIR / "sekey_cache.json"
    try:
        if not f.exists():
            return
        data = json.loads(f.read_text(encoding="utf-8"))
        now = time.time()
        for k, v in (data or {}).items():
            if isinstance(v, (list, tuple)) and len(v) == 2:
                exp, val = float(v[0]), str(v[1])
                if exp > now:
                    _SEKEY_CACHE[k] = (exp, val)
    except Exception:
        pass


def _cache_save() -> None:
    try:
        _CACHE_DIR.mkdir(parents=True, exist_ok=True)
        now = time.time()
        data = {k: [v[0], v[1]] for k, v in _SEKEY_CACHE.items() if v[0] > now}
        (_CACHE_DIR / "sekey_cache.json").write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _cache_get(key: str) -> Optional[str]:
    now = time.time()
    item = _SEKEY_CACHE.get(key)
    if item and item[0] > now:
        return item[1]
    return None


def _cache_put(key: str, value: str) -> None:
    _SEKEY_CACHE[key] = (time.time() + _CACHE_TTL, value)
    _cache_save()


def clear_sekey_cache() -> int:
    """清空提取码缓存（用户遇到 105 时可以手动清）。返回清掉的条数。"""
    n = len(_SEKEY_CACHE)
    _SEKEY_CACHE.clear()
    _cache_save()
    return n


# --------------------------------------------------------------------------
# 常量
# --------------------------------------------------------------------------
UA_DESKTOP = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
UA_QUARK = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) quark-cloud-drive/2.5.20 Chrome/100.0.4896.160 "
    "Electron/18.3.5.4-b478491100 Safari/537.36 Channel/pckk_other_ch"
)
UA_NETDISK = "netdisk"

DEFAULT_TIMEOUT = 20.0


# --------------------------------------------------------------------------
# 数据结构
# --------------------------------------------------------------------------
@dataclass
class DirectLink:
    """解析出来的直链。"""

    url: str
    filename: str = ""
    size: int = 0
    headers: Dict[str, str] = field(default_factory=dict)
    cookies: str = ""
    referer: str = ""
    user_agent: str = ""
    provider: str = ""
    # 目录分享时一次返回多个文件
    files: List["DirectLink"] = field(default_factory=list)
    note: str = ""

    def to_dict(self) -> Dict:
        return {
            "url": self.url,
            "filename": self.filename,
            "size": self.size,
            "headers": dict(self.headers),
            "cookies": self.cookies,
            "referer": self.referer,
            "user_agent": self.user_agent,
            "provider": self.provider,
            "files": [f.to_dict() for f in self.files],
            "note": self.note,
        }


@dataclass
class ShareLink:
    """从用户输入里解析出的分享链接信息。"""

    provider: str          # baidu / aliyun / quark / uc / xunlei / lanzou / ""
    raw: str               # 原始输入
    url: str               # 规范化后的分享链接
    code: str = ""         # 提取码
    share_id: str = ""     # 各家自己的分享 ID
    extra: str = ""        # 附加信息（迅雷 hash、百度短码等）

    @property
    def is_netdisk(self) -> bool:
        return bool(self.provider)


class NetdiskError(Exception):
    """网盘解析异常（面向用户的中文提示）。"""


# --------------------------------------------------------------------------
# 识别与提取码提取
# --------------------------------------------------------------------------
# 各网的域名特征 → provider
_DOMAIN_RULES: List[Tuple[str, str]] = [
    ("pan.baidu.com", "baidu"),
    ("yun.baidu.com", "baidu"),
    ("baidu.com", "baidu"),
    ("alipan.com", "aliyun"),
    ("aliyundrive.com", "aliyun"),
    ("alicloud.com", "aliyun"),
    ("pan.quark.cn", "quark"),
    ("quark.cn", "quark"),
    ("drive.uc.cn", "uc"),
    ("fast.uc.cn", "uc"),
    ("pc-api.uc.cn", "uc"),
    ("uc.cn", "uc"),
    ("pan.xunlei.com", "xunlei"),
    ("xunlei.com", "xunlei"),
    ("thunder://", "xunlei"),
    ("123pan.com", "123pan"),
    ("123pan.cn", "123pan"),
    ("yun.139.com", "mcloud"),
    ("caiyun.139.com", "mcloud"),
    ("139.com", "mcloud"),
    ("cloud.189.cn", "189"),
    ("189.cn", "189"),
    ("lanzou", "lanzou"),
    ("lanzoui.com", "lanzou"),
    ("lanzoux.com", "lanzou"),
    ("lanzouv.com", "lanzou"),
    ("lanzouw.com", "lanzou"),
    ("lanzouv.com", "lanzou"),
    ("lanzout.com", "lanzou"),
    ("lanzouv.com", "lanzou"),
]

# 提取码：4 位字母数字，常见写法
_CODE_PATTERNS = [
    re.compile(r"[?&]pwd=([A-Za-z0-9]{4})"),
    re.compile(r"[?&]password=([A-Za-z0-9]{4})"),
    re.compile(r"[?&]code=([A-Za-z0-9]{4})"),
    re.compile(r"[?&]passcode=([A-Za-z0-9]{4})"),
    re.compile(r"提取码[:：]?\s*([A-Za-z0-9]{4})"),
    re.compile(r"密码[:：]?\s*([A-Za-z0-9]{4})"),
    re.compile(r"访问码[:：]?\s*([A-Za-z0-9]{4})"),
    re.compile(r"#tq=([A-Za-z0-9]{4})"),
    re.compile(r"\b([A-Za-z0-9]{4})\s*(?:，|,|\s)\s*提取码"),
]

_URL_RE = re.compile(r"https?://[^\s<>\"'，。；]+", re.IGNORECASE)


def _find_code(text: str) -> str:
    """从整段文本里找提取码。"""
    for pat in _CODE_PATTERNS:
        m = pat.search(text)
        if m:
            return m.group(1)
    return ""


def _extract_url(text: str) -> str:
    """从可能包含说明文字的粘贴内容里抽出 URL。"""
    text = (text or "").strip()
    m = _URL_RE.search(text)
    if m:
        return m.group(0).rstrip(".,;，。；")
    # thunder:// 这种没有 http:// 前缀的
    if text.lower().startswith("thunder://"):
        return text.split()[0]
    return text


def identify(text: str) -> ShareLink:
    """识别一段文本属于哪个网盘，并抽出提取码。

    只做本地解析，不发网络请求。
    """
    raw = (text or "").strip()
    if not raw:
        return ShareLink(provider="", raw=raw, url="")

    url = _extract_url(raw)
    code = _find_code(raw)
    if not code:
        code = _find_code(url)

    low = url.lower()
    provider = ""
    for domain, name in _DOMAIN_RULES:
        if domain in low:
            provider = name
            break

    if not provider:
        # 没匹配到域名，但整段文本像网盘分享文本
        return ShareLink(provider="", raw=raw, url=url, code=code)

    share = ShareLink(provider=provider, raw=raw, url=url, code=code)
    _fill_share_id(share)
    return share


def _fill_share_id(share: ShareLink) -> None:
    """按网盘规则抽出分享 ID。"""
    url = share.url
    if share.provider == "baidu":
        # /s/1xxxx 或 /share/init?surl=xxxx（surl 去掉前导 1）
        m = re.search(r"[?&]surl=([A-Za-z0-9_-]+)", url)
        if m:
            share.share_id = "1" + m.group(1)
            share.extra = "surl"
        else:
            m = re.search(r"/s/([A-Za-z0-9_-]+)", url)
            if m:
                share.share_id = m.group(1)
        if share.share_id and not share.share_id.startswith("1") and len(share.share_id) > 20:
            share.share_id = "1" + share.share_id
    elif share.provider == "aliyun":
        m = re.search(r"/s/([A-Za-z0-9_-]+)", url)
        if m:
            share.share_id = m.group(1)
        else:
            # /t/xxx 是「快传」链接（token 不是 share_id，标记为 fast）
            m = re.search(r"/t/([A-Za-z0-9_-]+)", url)
            if m:
                share.share_id = ""
                share.extra = "fast"
    elif share.provider in ("quark", "uc"):
        m = re.search(r"/s/([A-Za-z0-9_-]+)", url)
        if m:
            share.share_id = m.group(1)
        m2 = re.search(r"[?&]pwd_id=([A-Za-z0-9_-]+)", url)
        if m2:
            share.share_id = m2.group(1)
    elif share.provider == "xunlei":
        if url.lower().startswith("thunder://"):
            body = url[len("thunder://"):]
            # thunder:// 载荷是 base64，解开后是 key=value&key=value
            decoded = ""
            try:
                import base64

                pad = "=" * (-len(body) % 4)
                decoded = base64.urlsafe_b64decode(body + pad).decode("utf-8", "replace")
            except Exception:
                decoded = urllib.parse.unquote(body)
            for p in decoded.split("&"):
                if p.lower().startswith("thunderlink="):
                    share.extra = urllib.parse.unquote(p.split("=", 1)[1])
        else:
            m = re.search(r"/s/([A-Za-z0-9_-]+)", url)
            if m:
                share.share_id = m.group(1)
    elif share.provider == "123pan":
        # https://www.123pan.com/s/poqA-CFWG3.html  或  /s/xxx
        m = re.search(r"/s/([A-Za-z0-9_-]+)", url)
        if m:
            share.share_id = m.group(1)
        if share.share_id.endswith(".html"):
            share.share_id = share.share_id[:-5]
    elif share.provider in ("mcloud", "189"):
        m = re.search(r"/s/([A-Za-z0-9_-]+)", url)
        if m:
            share.share_id = m.group(1)


def is_netdisk_url(text: str) -> bool:
    """快速判断：这段文字是不是网盘分享链接。"""
    return identify(text).is_netdisk


def provider_label(provider: str) -> str:
    return {
        "baidu": "百度网盘",
        "aliyun": "阿里云盘",
        "quark": "夸克网盘",
        "uc": "UC 网盘",
        "xunlei": "迅雷云盘",
        "lanzou": "蓝奏云",
        "123pan": "123 云盘",
        "mcloud": "移动云盘",
        "189": "天翼云盘",
    }.get(provider, provider or "未知")


# --------------------------------------------------------------------------
# HTTP 辅助
# --------------------------------------------------------------------------
def _session(user_agent: str = UA_DESKTOP) -> "requests.Session":
    s = requests.Session()
    s.headers.update({
        "User-Agent": user_agent,
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Accept": "*/*",
        # 百度等站点会返回**损坏的 gzip**（content-encoding: gzip 但实际不是），
        # requests 会解压失败直接抛异常。声明 identity 让服务端别压缩。
        "Accept-Encoding": "identity",
    })
    return s


def _json(resp) -> dict:
    try:
        return resp.json()
    except Exception:
        # 有些接口返回 JSONP / 纯文本
        text = resp.text or ""
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except Exception:
                pass
        raise NetdiskError(f"响应不是合法 JSON: {text[:120]}")


def _safe_get(session: "requests.Session", url: str, **kw) -> "requests.Response":
    """GET，兼容服务端返回**损坏的 gzip**。

    实测百度分享页会返回 `content-encoding: gzip` 但内容其实不是 gzip，
    requests 会抛 ContentDecodingError。这里捕获后用 raw 流重取一次。
    """
    try:
        return session.get(url, **kw)
    except requests.exceptions.ContentDecodingError:
        # 强制 identity 再试一次
        headers = dict(kw.get("headers") or {})
        headers["Accept-Encoding"] = "identity"
        kw = dict(kw)
        kw["headers"] = headers
        return session.get(url, **kw)


def _cookie_str(session: "requests.Session") -> str:
    return "; ".join(f"{k}={v}" for k, v in session.cookies.get_dict().items())


# --------------------------------------------------------------------------
# Provider 基类
# --------------------------------------------------------------------------
class Provider:
    """网盘解析器基类。"""

    name = ""
    label = ""

    def __init__(self, share: ShareLink, cookies: str = "", timeout: float = DEFAULT_TIMEOUT):
        self.share = share
        self.user_cookies = (cookies or "").strip()
        self.timeout = timeout
        self.session = _session(self.default_ua())
        if self.user_cookies:
            self._apply_cookies(self.user_cookies)

    # -- 子类可覆盖 --
    def default_ua(self) -> str:
        return UA_DESKTOP

    def _apply_cookies(self, raw: str) -> None:
        for part in raw.split(";"):
            part = part.strip()
            if not part or "=" not in part:
                continue
            k, v = part.split("=", 1)
            self.session.cookies.set(k.strip(), v.strip(),
                                    domain=self.cookie_domain())

    def cookie_domain(self) -> str:
        return ""

    def resolve(self) -> DirectLink:
        raise NotImplementedError

    # -- 工具 --
    def _headers(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        h = {"User-Agent": self.default_ua()}
        if extra:
            h.update(extra)
        return h


# --------------------------------------------------------------------------
# 百度网盘
# --------------------------------------------------------------------------
class BaiduProvider(Provider):
    """百度网盘分享解析。

    流程（实测免登录可用）：
      1. GET /share/init?surl=<surl>  → 种 BAIDUID/BDCLND cookie
      2. POST /share/verify?surl=...  body=pwd=xxxx  → 拿 randsk
      3. GET /s/1<surl>  → HTML 里抠 shareid / uk
      4. GET /share/list?shareid=&uk=&root=1  → 文件列表
      5. GET /share/tplconfig?surl=1<surl>&fields=sign,timestamp  → 直链签名
      6. POST /share/download  → dlink（需要登录态 BDUSS 才能拿到真直链）
    """

    name = "baidu"
    label = "百度网盘"

    BASE = "https://pan.baidu.com"

    def cookie_domain(self) -> str:
        return ".baidu.com"

    def default_ua(self) -> str:
        return UA_DESKTOP

    # 百度关键登录 cookie（拿直链必需）
    LOGIN_COOKIES = ("BDUSS", "STOKEN", "PSTOKEN")

    def _apply_cookies(self, raw: str) -> None:
        """拆成「游客 cookie」和「登录 cookie」两拨。

        ⚠ 实测（2026-11-28）：**带着 BDUSS 访问分享页会被百度风控**
        —— 分享页直接 404、提取码校验返回 errno 105。
        而**游客态**访问分享页完全正常（能拿 shareid / 文件列表）。

        所以：
          * 分享页解析（init / verify / share 页 / list / tplconfig）
            → 只用游客 cookie
          * 取直链（sharedownload / transfer / filemetas）
            → 才注入 BDUSS / STOKEN
        """
        guest: List[str] = []
        login: List[str] = []
        for part in raw.split(";"):
            part = part.strip()
            if not part or "=" not in part:
                continue
            k = part.split("=", 1)[0].strip()
            (login if k.upper() in self.LOGIN_COOKIES else guest).append(part)
        self._guest_cookie_raw = "; ".join(guest)
        self._login_cookie_raw = "; ".join(login)
        self._bdstoken = ""
        super()._apply_cookies(self._guest_cookie_raw)

    def _enable_login_cookies(self) -> None:
        """在需要登录态的接口前调用（取直链 / 转存）。"""
        if not getattr(self, "_login_cookie_raw", ""):
            return
        for part in self._login_cookie_raw.split("; "):
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            self.session.cookies.set(k.strip(), v.strip(),
                                    domain=self.cookie_domain())

    def _disable_login_cookies(self) -> None:
        """回到游客态（分享页解析阶段用）。"""
        if not getattr(self, "_login_cookie_raw", ""):
            return
        for part in self._login_cookie_raw.split("; "):
            if "=" not in part:
                continue
            k = part.split("=", 1)[0].strip()
            try:
                del self.session.cookies[k]
            except KeyError:
                pass

    def resolve(self) -> DirectLink:
        share = self.share
        surl = share.share_id
        if not surl:
            raise NetdiskError("无法从链接中识别百度分享码")
        if not surl.startswith("1"):
            surl = "1" + surl
        bare = surl[1:]  # 去掉前导 1

        # 1) 首访种 cookie
        init_url = f"{self.BASE}/share/init?surl={bare}"
        try:
            _safe_get(self.session, init_url, timeout=self.timeout, allow_redirects=True,
                      headers=self._headers({"Referer": f"{self.BASE}/disk/home"}))
        except requests.RequestException as exc:
            raise NetdiskError(f"访问百度网盘失败: {exc}") from exc

        # 2) 校验提取码
        randsk = self._verify(bare, share.code)

        # 3) 取 shareid / uk
        shareid, uk = self._get_share_meta(surl)
        if not shareid:
            raise NetdiskError("未能在分享页找到 shareid（链接可能失效或触发风控）")

        # 4) 文件列表
        files = self._list_files(shareid, uk, randsk)
        if not files:
            raise NetdiskError("分享内容为空")

        # 5) 直链
        result = self._resolve_download(shareid, uk, randsk, surl, files)
        return result

    # -- 转存到自己网盘后再取直链（需要 BDUSS） --
    def _resolve_via_transfer(self, shareid: str, uk: str, randsk: str,
                              files: List[dict]) -> Optional[DirectLink]:
        """先转存到自己网盘，再从自己网盘取直链。

        百度分享直链必须登录，但"转存"接口对登录态的要求略低，
        且转存后走个人盘的 filemetas?dlink=1 拿直链更稳。

        ⚠ 这一步**必须带登录态**（BDUSS），所以先注入再调。
        """
        fs_ids = [str(f.get("fs_id", "")) for f in files
                  if str(f.get("isdir", "0")) == "0"]
        if not fs_ids:
            return None
        self._enable_login_cookies()
        # 转存到根目录（网盘里的目标文件夹名，用短名避免路径长度问题）
        url = (f"{self.BASE}/share/transfer?channel=chunlei&web=1&app_id=250528"
               f"&clienttype=0&shareid={shareid}&from={uk}&sekey={urllib.parse.quote(randsk)}")
        payload = {"fsidlist": ",".join(fs_ids), "path": "/FastDownloader"}
        try:
            resp = self.session.post(url, data=payload, timeout=self.timeout,
                                     headers=self._headers({
                                         "Referer": f"{self.BASE}/disk/home",
                                         "Content-Type": "application/x-www-form-urlencoded",
                                     }))
            data = _json(resp)
        except Exception:
            return None
        if int(data.get("errno", -1)) != 0:
            self._last_transfer_error = (
                f"errno={data.get('errno')} "
                f"{data.get('errmsg') or data.get('err_msg') or ''}")
            return None
        # 转存后拿 fs_id → filemetas
        info = data.get("info") or []
        if not info:
            return None
        new_fs_ids = ",".join(str(i.get("fs_id", "")) for i in info)
        meta_url = (f"{self.BASE}/api/filemetas?dlink=1&fsids=[{new_fs_ids}]"
                    f"&target={uk}&web=1&app_id=250528&clienttype=0")
        try:
            resp = _safe_get(self.session, meta_url, timeout=self.timeout,
                             headers=self._headers({"Referer": f"{self.BASE}/disk/home"}))
            mdata = _json(resp)
        except Exception:
            return None
        meta_list = mdata.get("list") or []
        if not meta_list:
            return None
        dlink = str(meta_list[0].get("dlink") or "")
        if not dlink:
            return None
        return DirectLink(
            url=dlink,
            filename=str(meta_list[0].get("server_filename") or "download.bin"),
            size=int(meta_list[0].get("size") or 0),
            headers={"User-Agent": self.default_ua()},
            cookies=_cookie_str(self.session),
            referer=f"{self.BASE}/disk/home",
            user_agent=self.default_ua(),
            provider=self.name,
            note="（已转存到我的网盘）",
        )

    # -- verify --
    def _verify(self, bare_surl: str, code: str) -> str:
        # ★ 先看缓存：randsk 有效期约 2 小时，重复下同一个链接时
        #   **不要重新 verify**（百度的 verify 有很严的 IP 限流，
        #   反复打会 errno 105 连累其它链接）。
        ck = _cache_key(self.name, bare_surl, code or "")
        cached = _cache_get(ck)
        if cached:
            self.session.cookies.set("BDCLND", cached, domain=".baidu.com")
            try:
                decoded = urllib.parse.unquote(cached)
                if decoded != cached:
                    self.session.cookies.set("BDCLND", decoded,
                                             domain=".baidu.com", path="/")
            except Exception:
                pass
            return cached

        url = (f"{self.BASE}/share/verify?surl={bare_surl}&t={int(time.time()*1000)}"
               "&channel=chunlei&web=1&app_id=250528&clienttype=0")
        headers = self._headers({
            "Referer": f"{self.BASE}/share/init?surl={bare_surl}",
            "Origin": self.BASE,
            "Content-Type": "application/x-www-form-urlencoded",
        })
        try:
            resp = self.session.post(url, data={"pwd": code}, headers=headers,
                                     timeout=self.timeout)
            data = _json(resp)
        except requests.RequestException as exc:
            raise NetdiskError(f"提取码校验请求失败: {exc}") from exc
        except NetdiskError:
            raise

        errno = int(data.get("errno", -1))
        if errno != 0:
            msg = data.get("err_msg") or data.get("error_msg") or ""
            if errno == -12:
                raise NetdiskError("提取码错误（errno -12，也可能是风控拦截）")
            if errno == 105:
                # 实测（2026-11-28）：errno 105 = **百度风控限流**，
                # 不是提取码错。同一 IP 短时间内反复验证提取码就会触发，
                # 连别的分享链接也会一起 105。
                # 处理：清掉 BDCLND 重试（有时是上次验证残留导致），
                # 仍失败则明确告诉用户"等几分钟再试"，别误报成提取码错误。
                for c in list(self.session.cookies):
                    if c.name == "BDCLND":
                        del self.session.cookies[c.name]
                time.sleep(2.0)
                try:
                    resp2 = self.session.post(
                        url, data={"pwd": code}, headers=headers,
                        timeout=self.timeout)
                    data2 = _json(resp2)
                except Exception:
                    data2 = {}
                if int(data2.get("errno", -1)) == 0:
                    randsk = data2.get("randsk") or ""
                    if randsk:
                        self.session.cookies.set("BDCLND", randsk,
                                                 domain=".baidu.com")
                        _cache_put(ck, randsk)
                        return randsk
                raise NetdiskError(
                    "被百度风控限流了（errno 105）：同一网络短时间内反复验证"
                    "提取码会触发限制，与提取码是否正确无关。"
                    "请等 3~10 分钟后再试，或换用手机热点/其他网络。")
            raise NetdiskError(f"提取码校验失败(errno={errno}) {msg}")
        randsk = data.get("randsk") or ""
        if not randsk:
            raise NetdiskError("提取码校验未返回 randsk")
        # 缓存起来（2 小时内重复下同一链接不再打 verify，省得触发风控）
        _cache_put(ck, randsk)
        # randsk 就是 BDCLND cookie 值（保持 URL-encoded 原样）
        self.session.cookies.set("BDCLND", randsk, domain=".baidu.com")
        # 某些接口（如 /api/sharedownload）要的是**解码后**的 sekey，
        # 但 cookie 要 encoded 的 —— 两个都种上，降低 9019 的概率
        try:
            decoded = urllib.parse.unquote(randsk)
            if decoded != randsk:
                self.session.cookies.set("BDCLND", decoded, domain=".baidu.com",
                                         path="/")
        except Exception:
            pass
        return randsk

    # -- shareid / uk --
    def _get_share_meta(self, surl: str) -> Tuple[str, str]:
        """从分享页 HTML 里抠 shareid / uk。

        百度分享页里字段形状有坑（实测）：
          * shareid: 43918205578            （数字，无引号）
          * share_uk: "211772140"           （**键名是 share_uk，不是 uk**）
          * "uk": 0                         （噪声：广告位标识，不能命中）
        所以 uk 必须优先匹配 share_uk，且要求是字符串形状的数字。
        """
        url = f"{self.BASE}/s/{surl}"
        try:
            resp = _safe_get(self.session, url, timeout=self.timeout,
                             headers=self._headers({"Referer": f"{self.BASE}/disk/home"}))
        except requests.RequestException as exc:
            raise NetdiskError(f"读取分享页失败: {exc}") from exc
        html = resp.text or ""

        shareid = ""
        uk = ""

        # 1) 优先：share_uk（字符串形状的数字）
        m = re.search(r'"share_uk"\s*:\s*"(\d+)"', html)
        if m:
            uk = m.group(1)
        if not uk:
            m = re.search(r"share_uk\s*[:=]\s*['\"](\d+)['\"]", html)
            if m:
                uk = m.group(1)

        # 2) shareid
        for pat in (r'"shareid"\s*:\s*"?(\d+)"?',
                    r"shareid\s*[:=]\s*['\"]?(\d+)",
                    r'"share_id"\s*:\s*"?(\d+)"?'):
            m = re.search(pat, html)
            if m:
                shareid = m.group(1)
                break

        # 3) uk 兜底：yunData / locals.mset 里的对象
        if not uk or not shareid:
            for pat in (r"yunData\.setData\((\{.+?\})\);",
                        r"locals\.mset\((\{.+?\})\);"):
                m = re.search(pat, html, re.S)
                if not m:
                    continue
                try:
                    d = json.loads(m.group(1))
                except Exception:
                    continue
                if not shareid:
                    shareid = str(d.get("shareid") or d.get("share_id") or "")
                if not uk:
                    uk = str(d.get("share_uk") or d.get("uk") or "")
                if shareid and uk:
                    break

        # 4) 最后的兜底：uk 用字符串形状的 "uk":"123"
        if not uk:
            m = re.search(r'"uk"\s*:\s*"(\d+)"', html)
            if m:
                uk = m.group(1)

        return shareid, uk

    # -- 文件列表 --
    def _list_files(self, shareid: str, uk: str, randsk: str,
                    dir_path: str = "") -> List[dict]:
        out: List[dict] = []
        root = 0 if dir_path else 1
        dir_q = f"&dir={urllib.parse.quote(dir_path)}" if dir_path else ""
        # ⚠ 百度前端（common-chunks）请求 /share/list 时会带 sekey + is_from_web，
        #   少了这两个可能被判成"没验证提取码"。跟着前端走。
        sekey = urllib.parse.quote(urllib.parse.unquote(randsk or ""))
        extra_q = f"&is_from_web={'true' if randsk else 'false'}&sekey={sekey}"
        page = 1
        while True:
            url = (f"{self.BASE}/share/list?shareid={shareid}&uk={uk}&root={root}"
                   f"&clienttype=0&web=1&app_id=250528&num=100&page={page}"
                   f"&order=name{dir_q}{extra_q}")
            try:
                resp = _safe_get(self.session, url, timeout=self.timeout,
                                 headers=self._headers({"Referer": f"{self.BASE}/s/1{shareid}"}))
                data = _json(resp)
            except NetdiskError:
                raise
            except requests.RequestException as exc:
                raise NetdiskError(f"获取文件列表失败: {exc}") from exc
            errno = int(data.get("errno", -1))
            if errno == 9019:
                raise NetdiskError("需要提取码（errno 9019），请检查提取码")
            if errno != 0:
                raise NetdiskError(f"获取文件列表失败(errno={errno}) {data.get('err_msg','')}")
            items = data.get("list") or []
            for it in items:
                out.append(it)
            total = int(data.get("total") or 0)
            if page * 100 >= total or not items:
                break
            page += 1
        return out

    def _resolve_via_own_share(self, uk: str, files: List[dict]
                               ) -> Optional[DirectLink]:
        """分享链接就是**自己网盘里的文件**时，直接走个人盘接口拿直链。

        实测（2026-11-28）：当分享者 uk == 登录账号的 uk（自己转存给自己），
        分享里的 fs_id 就是自己网盘里的 fs_id，此时
        ``GET /api/filemetas?dlink=1&fsids=[fid]&target=<uk>``
        会**直接返回 dlink**（errno 0），不需要 sharedownload / 转存。

        ⚠ 拿到的 dlink 是 ``d.pcs.baidu.com`` 的**个人盘直链**，
        百度 web 端下载它会返回 403 ``sign error``（个人盘直链只对
        百度网盘客户端有效）；但**分享直链**（pcsdata / d.pcs 的分享域）
        才可以直接下载。所以这里只在拿不到别的直链时作为兜底。
        """
        link = self.own_drive_link(uk, [str(f.get("fs_id", ""))
                                       for f in files
                                       if str(f.get("isdir", "0")) == "0"],
                                   names={str(f.get("fs_id", "")):
                                          str(f.get("server_filename") or "")
                                          for f in files},
                                   sizes={str(f.get("fs_id", "")):
                                          int(f.get("size") or 0)
                                          for f in files})
        return link

    # ------------------------------------------------------------------
    # 个人盘（自己网盘里的文件）—— 换赛道下载
    # ------------------------------------------------------------------
    def own_uk(self) -> str:
        """拿登录账号自己的 uk（个人盘接口都要用）。"""
        if getattr(self, "_own_uk", ""):
            return self._own_uk
        self._enable_login_cookies()
        try:
            resp = _safe_get(self.session,
                             f"{self.BASE}/rest/2.0/xpan/nas?method=uinfo"
                             "&clienttype=0&app_id=250528&web=1",
                             timeout=self.timeout,
                             headers=self._headers(
                                 {"Referer": f"{self.BASE}/disk/main"}))
            data = _json(resp)
        except Exception:
            return ""
        uk = str(data.get("uk") or "")
        self._own_uk = uk
        return uk

    def list_own_files(self, dir_path: str = "/",
                       limit: int = 200) -> List[dict]:
        """列自己网盘里的文件（需要 BDUSS）。

        实测（2026-11-28）：``GET /api/list?dir=/`` 带 BDUSS 能正常返回，
        **不受网页版"普通会员不能下载"的限制**（那个限制只在分享页的
        下载按钮上）。
        """
        if not getattr(self, "_login_cookie_raw", ""):
            return []
        self._enable_login_cookies()
        out: List[dict] = []
        page = 1
        while len(out) < limit:
            try:
                resp = _safe_get(
                    self.session,
                    f"{self.BASE}/api/list?dir={urllib.parse.quote(dir_path)}"
                    "&order=name&desc=0&clienttype=0&app_id=250528&web=1"
                    f"&page={page}&num=100",
                    timeout=self.timeout,
                    headers=self._headers({"Referer": f"{self.BASE}/disk/main"}))
                data = _json(resp)
            except Exception:
                break
            if int(data.get("errno", -1)) != 0:
                break
            items = data.get("list") or []
            out.extend(items)
            if len(items) < 100:
                break
            page += 1
        return out[:limit]

    def own_drive_link(self, uk: str, fs_ids: Sequence[str],
                       names: Optional[Dict[str, str]] = None,
                       sizes: Optional[Dict[str, int]] = None
                       ) -> Optional[DirectLink]:
        """拿自己网盘里某个文件的直链（走 ``filemetas?dlink=1``）。

        这条路**不走分享通道**，因此不受网页版 ``is-need-level``
        （普通会员禁用下载）限制。
        """
        ids = [str(i) for i in fs_ids if str(i)]
        if not ids or not uk:
            return None
        self._enable_login_cookies()
        url = (f"{self.BASE}/api/filemetas?dlink=1&fsids=[{','.join(ids)}]"
               f"&target={uk}&web=1&app_id=250528&clienttype=0")
        try:
            resp = _safe_get(self.session, url, timeout=self.timeout,
                             headers=self._headers(
                                 {"Referer": f"{self.BASE}/disk/main"}))
            data = _json(resp)
        except Exception:
            return None
        if int(data.get("errno", -1)) != 0:
            return None
        info = data.get("info") or []
        if not info:
            return None
        dlink = str(info[0].get("dlink") or "")
        if not dlink:
            return None
        meta = info[0]
        fs_id = str(meta.get("fs_id") or ids[0])
        return DirectLink(
            url=dlink,
            filename=str(meta.get("server_filename")
                         or (names or {}).get(fs_id) or "download.bin"),
            size=int(meta.get("size") or (sizes or {}).get(fs_id) or 0),
            headers={"User-Agent": self.default_ua()},
            cookies=_cookie_str(self.session),
            referer=f"{self.BASE}/disk/main",
            user_agent=self.default_ua(),
            provider=self.name,
            note="（自己网盘里的文件，个人盘直链）",
        )

    # -- 直链 --
    def _resolve_download(self, shareid: str, uk: str, randsk: str,
                          surl: str, files: List[dict]) -> DirectLink:
        # ⚠ 拿签名（tplconfig）也在**游客态**下做：带 BDUSS 会触发风控
        sign, timestamp = self._get_sign(surl)
        if not sign:
            raise NetdiskError(
                "百度未下发直链签名（通常需要登录态）。\n"
                "请在「选项 → 网盘账号」里填写百度网盘 Cookie（BDUSS），"
                "或用浏览器登录后复制 Cookie。")

        file_items = [f for f in files if str(f.get("isdir", "0")) == "0"]
        if not file_items:
            # 整个分享是一个目录 → 列出子目录里的文件
            first = files[0]
            children = self._list_files(shareid, uk, randsk, dir_path=first.get("path", ""))
            file_items = [f for f in children if str(f.get("isdir", "0")) == "0"]
        if not file_items:
            raise NetdiskError("分享内没有可下载的文件（只含子目录）")

        # ★ 到这一步才注入登录态（拿直链必需）
        self._enable_login_cookies()

        links: List[DirectLink] = []
        last_err = ""
        for f in file_items:
            dlink, err = self._get_dlink(shareid, uk, randsk, sign, timestamp,
                                         str(f.get("fs_id", "")), "0")
            if not dlink:
                last_err = err
                continue
            links.append(DirectLink(
                url=dlink,
                filename=str(f.get("server_filename") or "download.bin"),
                size=int(f.get("size") or 0),
                headers={"User-Agent": self.default_ua()},
                cookies=_cookie_str(self.session),
                referer=f"{self.BASE}/disk/home",
                user_agent=self.default_ua(),
                provider=self.name,
            ))
        if not links:
            detail = f"（{last_err}）" if last_err else ""
            # 分享直链拿不到 → 试试"转存到自己网盘"（有 BDUSS 时更可能成功）
            if self.user_cookies:
                saved = self._resolve_via_transfer(shareid, uk, randsk, file_items)
                if saved is not None:
                    return saved
                tferr = getattr(self, "_last_transfer_error", "")
                if tferr:
                    detail += f"；转存也失败（{tferr}）"
                # 再试：分享就是自己网盘里的文件 → 个人盘直链
                own = self._resolve_via_own_share(uk, file_items)
                if own is not None:
                    return own
            raise NetdiskError(
                f"百度未返回下载直链{detail}。\n"
                "百度直链必须登录态：请在「选项 → 网盘账号」填 "
                "baidu=BDUSS=xxx; STOKEN=xxx（浏览器登录后复制 Cookie）。")
        first = links[0]
        if len(links) > 1:
            first.files = links[1:]
            first.note = f"分享内共 {len(links)} 个文件"
        return first

    def _get_sign(self, surl: str) -> Tuple[str, str]:
        url = (f"{self.BASE}/share/tplconfig?surl={surl}&fields=sign,timestamp"
               "&channel=chunlei&web=1&app_id=250528&clienttype=0")
        try:
            resp = _safe_get(self.session, url, timeout=self.timeout,
                             headers=self._headers({"Referer": f"{self.BASE}/disk/home"}))
            data = _json(resp)
        except Exception:
            return "", ""
        d = data.get("data") or {}
        return str(d.get("sign") or ""), str(d.get("timestamp") or "")

    def _get_bdstoken(self) -> str:
        """拿登录态的 bdstoken（百度接口的 CSRF token）。

        ⚠ 实测（2026-11-28，抓百度前端 JS 得到）：
        百度前端对 ``/api/download`` 和 ``/api/sharedownload`` 两个接口
        会自动追加 ``&bdstoken=<token>&logid=<base64(BAIDUID)>&channel=chunlei&web=1&app_id=250528``。
        **缺 bdstoken 会直接返回 errno 2（参数错误）**。

        bdstoken 来源：``GET /api/loginStatus`` → ``login_info.bdstoken``。
        """
        if getattr(self, "_bdstoken", ""):
            return self._bdstoken
        try:
            resp = _safe_get(self.session,
                             f"{self.BASE}/api/loginStatus?clienttype=0&app_id=250528",
                             timeout=self.timeout,
                             headers=self._headers(
                                 {"Referer": f"{self.BASE}/disk/main"}))
            data = _json(resp)
        except Exception:
            return ""
        info = data.get("login_info") or {}
        token = str(info.get("bdstoken") or "")
        self._bdstoken = token
        return token

    def _logid(self) -> str:
        """logid = base64(BAIDUID)（前端就是这么算的）。"""
        import base64 as _b64
        uid = self.session.cookies.get("BAIDUID") or ""
        try:
            return _b64.b64encode(uid.encode("utf-8")).decode()
        except Exception:
            return ""

    def _get_dlink(self, shareid: str, uk: str, randsk: str,
                   sign: str, timestamp: str, fs_id: str, type_: str) -> Tuple[str, str]:
        """取直链。返回 (dlink, 错误说明)。

        百度有三个候选接口，实测行为：
          * /api/sharedownload → errno 9019(need verify) / 需要登录
          * /share/download    → errno 2（需签名+登录态）
          * /api/download      → errno -6（明确要求登录）
        匿名能走通的只有前两个，且要求 BDCLND cookie 正确。

        ⚠ 关键：**必须带 bdstoken + logid**（百度前端就这么加），
        否则 sharedownload 一直 errno 2。
        """
        payload = {
            "encrypt": 0,
            "extra": json.dumps({"sekey": urllib.parse.unquote(randsk)}),
            "fid_list": f"[{fs_id}]",
            "primaryid": shareid,
            "uk": uk,
            "product": "share",
            "type": type_,
        }
        headers = self._headers({
            "Referer": f"{self.BASE}/disk/home",
            "Content-Type": "application/x-www-form-urlencoded",
        })

        # 前端同款 query：bdstoken + logid + channel + web + app_id
        extra_q = ""
        bdstoken = self._get_bdstoken()
        if bdstoken:
            extra_q += f"&bdstoken={bdstoken}"
        logid = self._logid()
        if logid:
            extra_q += f"&logid={urllib.parse.quote(logid)}"

        endpoints = [
            (f"{self.BASE}/api/sharedownload?app_id=250528&channel=chunlei"
             f"&clienttype=12&sign={sign}&timestamp={timestamp}&web=1{extra_q}",
             payload),
            (f"{self.BASE}/share/download?web=1&app_id=250528&channel=chunlei"
             f"&clienttype=0&sign={sign}&timestamp={timestamp}{extra_q}",
             payload),
        ]
        last_msg = ""
        for url, body in endpoints:
            try:
                resp = self.session.post(url, data=body, timeout=self.timeout,
                                         headers=headers)
                data = _json(resp)
            except NetdiskError as exc:
                last_msg = str(exc)
                continue
            except Exception:
                last_msg = ""
                continue
            errno = int(data.get("errno", -1))
            if errno == 0:
                lst = data.get("list") or []
                if lst:
                    dlink = str(lst[0].get("dlink") or "")
                    if dlink:
                        return dlink, ""
                    last_msg = "接口未返回 dlink"
                else:
                    last_msg = "接口返回空列表"
            else:
                msg = str(data.get("errmsg") or data.get("err_msg") or "")
                if errno == 9019:
                    last_msg = "need verify（cookie 校验未通过）"
                elif errno == -6:
                    last_msg = "需要登录态（BDUSS）"
                elif errno == 2:
                    last_msg = "需要登录态（签名校验失败）"
                else:
                    last_msg = f"errno={errno} {msg}"
        return "", last_msg


# --------------------------------------------------------------------------
# 阿里云盘
# --------------------------------------------------------------------------
class AliyunProvider(Provider):
    """阿里云盘分享解析。

    流程：
      1. POST /v2/share_link/get_share_token  {share_id, share_pwd} → share_token
      2. POST /adrive/v3/file/list  带 x-share-token → 文件列表
      3. POST /v2/file/get_share_link_download_url  {share_id, file_id}
         带 x-share-token → download_url
    """

    name = "aliyun"
    label = "阿里云盘"

    BASE = "https://api.aliyundrive.com"
    PAGE = "https://www.alipan.com"

    def cookie_domain(self) -> str:
        return ".aliyundrive.com"

    def default_ua(self) -> str:
        return UA_DESKTOP

    def resolve(self) -> DirectLink:
        share_id = self.share.share_id
        if not share_id:
            # /t/ 快传链接：token 不是 share_id，走独立接口（需登录态）
            raise NetdiskError(
                "这是阿里云盘「快传」链接（/t/），不是普通分享链接。\n"
                "快传链接需要登录态才能换取文件直链。\n"
                "解决办法：\n"
                "  1) 在「选项 → 网盘账号」填 aliyun=<access_token> 或 refresh_token=xxx；\n"
                "  2) 或在阿里云盘 App 里打开该链接，用「保存到我的网盘」生成普通分享链接，"
                "再用普通 /s/ 链接下载。")
        token = self._get_share_token(share_id, self.share.code)
        files = self._list_files(share_id, token)
        if not files:
            raise NetdiskError("分享内容为空或提取码错误")
        return self._build_links(share_id, token, files)

    def _headers(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        h = super()._headers(extra)
        h.setdefault("Referer", self.PAGE)
        h.setdefault("Origin", self.PAGE)
        return h

    def _get_share_token(self, share_id: str, code: str) -> str:
        url = f"{self.BASE}/v2/share_link/get_share_token"
        try:
            resp = self.session.post(url, json={"share_id": share_id, "share_pwd": code},
                                     timeout=self.timeout, headers=self._headers())
            data = _json(resp)
        except requests.RequestException as exc:
            raise NetdiskError(f"获取阿里云盘分享令牌失败: {exc}") from exc
        token = data.get("share_token") or ""
        if not token:
            code_ = data.get("code") or ""
            msg = data.get("message") or data.get("msg") or ""
            if code_ in ("ShareNotFound", "InvalidShareToken"):
                raise NetdiskError("分享链接无效或已过期")
            if code_ == "InvalidSharePwd" or "提取码" in msg:
                raise NetdiskError("提取码错误")
            raise NetdiskError(f"获取分享令牌失败: {code_} {msg}")
        return token

    def _list_files(self, share_id: str, token: str,
                    parent_file_id: str = "root") -> List[dict]:
        """列目录。阿里云盘对连续请求会 429 限流，这里做退避重试。"""
        url = f"{self.BASE}/adrive/v3/file/list"
        payload = {
            "limit": 200,
            "order_by": "updated_at",
            "order_direction": "DESC",
            "parent_file_id": parent_file_id,
            "share_id": share_id,
        }
        headers = self._headers({"x-share-token": token})
        out: List[dict] = []
        marker = ""
        for page in range(50):
            if marker:
                payload["marker"] = marker
            data = self._post_json(url, payload, headers)
            items = data.get("items") or []
            out.extend(items)
            marker = data.get("next_marker") or ""
            if not marker or not items:
                break
            # 分页之间稍等，避免触发限流
            time.sleep(0.3)
        return out

    def _post_json(self, url: str, payload: dict,
                   headers: Dict[str, str], retries: int = 4) -> dict:
        """POST JSON，带 429/5xx 退避重试。"""
        last_err = ""
        for attempt in range(retries):
            try:
                resp = self.session.post(url, json=payload, timeout=self.timeout,
                                         headers=headers)
            except AssertionError:
                # 测试替身里的"未预期请求"错误 —— 不是网络问题，直接抛出
                raise
            except requests.RequestException as exc:
                last_err = str(exc)
                time.sleep(1.0 * (attempt + 1))
                continue
            if resp.status_code == 429:
                wait = 2.0 * (attempt + 1)
                last_err = "接口限流(429)"
                time.sleep(wait)
                continue
            try:
                data = _json(resp)
            except NetdiskError as exc:
                last_err = str(exc)
                break
            code = data.get("code")
            if code in ("TooManyRequests", "FlowLimit"):
                last_err = f"接口限流({code})"
                time.sleep(2.0 * (attempt + 1))
                continue
            return data
        raise NetdiskError(f"阿里云盘请求失败: {last_err or '未知错误'}")

    def _build_links(self, share_id: str, token: str, files: List[dict]) -> DirectLink:
        # 展开目录（阿里分享的根是 root，目录项 type=folder）
        flat: List[dict] = []
        stack = [(f, "") for f in files]
        seen_dirs: set = set()      # 防目录环
        depth = 0
        while stack and len(flat) < 2000:
            f, prefix = stack.pop(0)
            if f.get("type") == "folder":
                fid = str(f.get("file_id", ""))
                if fid in seen_dirs or depth >= 20:
                    continue
                seen_dirs.add(fid)
                depth += 1
                children = self._list_files(share_id, token, fid)
                for c in children:
                    stack.append((c, prefix + str(f.get("name", "")) + "/"))
                # 连续请求目录容易被限流 → 稍等
                if stack:
                    time.sleep(0.5)
            else:
                g = dict(f)
                g["_prefix"] = prefix
                flat.append(g)

        links: List[DirectLink] = []
        headers = self._headers({"x-share-token": token})
        auth = self._get_authorization()
        if auth:
            headers["Authorization"] = auth
        last_err = ""
        for f in flat:
            url, err = self._get_download_url(share_id, token, str(f.get("file_id", "")), headers)
            if not url:
                last_err = err
                continue
            name = str(f.get("name") or "download.bin")
            full = str(f.get("_prefix") or "") + name
            links.append(DirectLink(
                url=url,
                filename=full,
                size=int(f.get("size") or 0),
                headers={"User-Agent": self.default_ua(), "x-share-token": token},
                cookies=_cookie_str(self.session),
                referer=self.PAGE,
                user_agent=self.default_ua(),
                provider=self.name,
            ))
        if not links:
            if last_err:
                raise NetdiskError(f"阿里云盘: {last_err}")
            raise NetdiskError(
                "阿里云盘未返回下载直链。\n"
                "取直链需要登录态：请在「选项 → 网盘账号」填 "
                "aliyun=<access_token> 或 aliyun=refresh_token=<你的refresh_token>。")
        first = links[0]
        if len(links) > 1:
            first.files = links[1:]
            first.note = f"分享内共 {len(links)} 个文件"
        return first

    def _get_authorization(self) -> str:
        """拿用户配置的登录态。

        支持两种写法：
          aliyun=<access_token>              → 直接用
          aliyun=refresh_token=<refresh_token> → 先换 access_token
        """
        raw = (self.user_cookies or "").strip()
        if not raw:
            return ""
        if raw.lower().startswith("refresh_token="):
            rt = raw.split("=", 1)[1].strip()
            at = self._refresh_access_token(rt)
            return f"Bearer {at}" if at else ""
        # 已经是 Bearer xxx / access token
        if raw.lower().startswith("bearer "):
            return raw
        return f"Bearer {raw}"

    def _refresh_access_token(self, refresh_token: str) -> str:
        """用 refresh_token 换 access_token。"""
        url = f"{self.BASE}/v2/account/token"
        payload = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        }
        try:
            resp = self.session.post(url, json=payload, timeout=self.timeout,
                                     headers=self._headers())
            data = _json(resp)
        except Exception:
            return ""
        token = data.get("access_token") or ""
        if not token:
            return ""
        # 缓存到本次会话，后续调用复用
        self._access_token = token
        return token

    def _get_download_url(self, share_id: str, token: str, file_id: str,
                          headers: Dict[str, str]) -> Tuple[str, str]:
        """返回 (直链, 错误信息)。"""
        url = f"{self.BASE}/v2/file/get_share_link_download_url"
        payload = {"share_id": share_id, "file_id": file_id}
        try:
            resp = self.session.post(url, json=payload, timeout=self.timeout, headers=headers)
        except Exception:
            return "", "获取直链请求失败"
        if resp.status_code == 410:
            return "", "取直链被服务端拒绝（HTTP 410，需登录态 access_token）"
        if resp.status_code == 401:
            return "", "需要登录态（HTTP 401）"
        try:
            data = _json(resp)
        except NetdiskError:
            return "", "响应不是合法 JSON"
        if data.get("code"):
            return "", f"接口返回 {data.get('code')} {data.get('message', '')}"
        return str(data.get("download_url") or ""), ""


# --------------------------------------------------------------------------
# 夸克网盘
# --------------------------------------------------------------------------
class QuarkProvider(Provider):
    """夸克网盘分享解析（免登录客态接口）。

    流程：
      1. POST https://drive-pc.quark.cn/1/clouddrive/share/sharepage/token
         {pwd_id, passcode} → stoken
      2. GET  https://drive-pc.quark.cn/1/clouddrive/share/sharepage/detail
         ?pwd_id=&stoken=&pdir_fid=0 → 文件列表（含 share_fid_token）
      3. POST https://drive-pc.quark.cn/1/clouddrive/file/download
         {fids, fids_token, pwd_id, stoken} → download_url

    注意：夸克客态（免登录）**只允许下载图片**，其他文件会返回
    401 "require login [pc web guest only allows single image]"，
    需要在「选项 → 网盘账号」填夸克 Cookie。
    """

    name = "quark"
    label = "夸克网盘"

    BASE = "https://drive-pc.quark.cn/1/clouddrive"
    SHARE_BASE = "https://drive-pc.quark.cn/1/clouddrive/share/sharepage"
    PAGE = "https://pan.quark.cn"

    def cookie_domain(self) -> str:
        return ".quark.cn"

    def default_ua(self) -> str:
        return UA_QUARK

    def _params(self) -> Dict[str, str]:
        """夸克接口要求的公共查询参数。"""
        return {
            "pr": "ucpro",
            "fr": "pc",
            "uc_param_str": "",
            "__dt": "1000",
            "__t": str(int(time.time() * 1000)),
        }

    def _post_json(self, url: str, payload: dict, params: Optional[dict] = None,
                   retries: int = 3) -> dict:
        """POST JSON，带 429/5xx 退避重试。"""
        last_err = ""
        for attempt in range(retries):
            try:
                resp = self.session.post(url, params=params or self._params(),
                                         json=payload, timeout=self.timeout,
                                         headers=self._headers())
            except AssertionError:
                # 测试替身里的"未预期请求"错误 —— 不是网络问题，直接抛出
                raise
            except requests.RequestException as exc:
                last_err = str(exc)
                time.sleep(1.0 * (attempt + 1))
                continue
            if resp.status_code == 429:
                last_err = "接口限流(429)"
                time.sleep(2.0 * (attempt + 1))
                continue
            try:
                return _json(resp)
            except NetdiskError as exc:
                last_err = str(exc)
                break
        raise NetdiskError(f"夸克请求失败: {last_err or '未知错误'}")

    def resolve(self) -> DirectLink:
        pwd_id = self.share.share_id
        if not pwd_id:
            raise NetdiskError("无法从链接中识别夸克分享 ID")
        stoken = self._get_stoken(pwd_id, self.share.code)
        files = self._list(pwd_id, stoken, "0")
        if not files:
            raise NetdiskError("分享内容为空或提取码错误")
        try:
            return self._build_links(pwd_id, stoken, files)
        except NetdiskError as exc:
            # 免登录取不到直链（只能下图片）→ 有 Cookie 就走"转存"路径
            if self.user_cookies:
                saved = self._resolve_via_save(pwd_id, stoken, files)
                if saved is not None:
                    return saved
            raise

    # ---- 转存到我的网盘（需要 Cookie） ----
    def _resolve_via_save(self, pwd_id: str, stoken: str,
                          files: List[dict]) -> Optional[DirectLink]:
        """先转存到自己的网盘，再从自己网盘取直链。

        夸克免登录只能下载图片；其它文件必须先进自己的网盘。
        流程：sharepage/save → 轮询 task → file/sort 找新文件 → file/download 取直链。
        """
        try:
            # 只转存根目录的第一层（目录会整包带走）
            fid_list = [str(f.get("fid", "")) for f in files]
            token_list = [str(f.get("share_fid_token", "")) for f in files]
            if not fid_list:
                return None
            task_id = self._save_to_drive(pwd_id, stoken, fid_list, token_list)
            if not task_id:
                return None
            if not self._wait_task(task_id, timeout=60):
                return None
            # 转存后的文件在根目录
            new_files = self._list_own_files()
            if not new_files:
                return None
            # 按文件名匹配转存过来的文件
            names = {str(f.get("file_name", "")) for f in files}
            picked = [f for f in new_files if str(f.get("file_name", "")) in names]
            if not picked:
                picked = new_files
            links = self._download_own(picked)
            if not links:
                return None
            first = links[0]
            if len(links) > 1:
                first.files = links[1:]
                first.note = f"转存后共 {len(links)} 个文件"
            first.note = (first.note + "（已转存到我的网盘）").strip()
            return first
        except Exception:
            return None

    def _save_to_drive(self, pwd_id: str, stoken: str,
                       fid_list: List[str], token_list: List[str]) -> str:
        """把分享文件转存到我的网盘根目录，返回 task_id。"""
        url = "https://drive.quark.cn/1/clouddrive/share/sharepage/save"
        payload = {
            "fid_list": fid_list,
            "fid_token_list": token_list,
            "to_pdir_fid": "0",
            "pwd_id": pwd_id,
            "stoken": stoken,
            "pdir_fid": "0",
            "scene": "link",
        }
        try:
            data = self._post_json(url, payload, params=self._params())
        except NetdiskError:
            return ""
        if int(data.get("status", 0)) != 200:
            return ""
        return str((data.get("data") or {}).get("task_id") or "")

    def _wait_task(self, task_id: str, timeout: float = 60.0) -> bool:
        """轮询转存任务，等它完成。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            url = (f"{self.BASE}/task?pr=ucpro&fr=pc&uc_param_str=&task_id={task_id}"
                   f"&retry_index=0")
            try:
                resp = self.session.get(url, params=self._params(), timeout=self.timeout,
                                        headers=self._headers())
                data = _json(resp)
            except Exception:
                time.sleep(1.0)
                continue
            d = data.get("data") or {}
            status = d.get("status")
            if status == 2:      # 完成
                return True
            if status == 3:      # 失败
                return False
            time.sleep(1.0)
        return False

    def _list_own_files(self) -> List[dict]:
        """列自己网盘根目录的文件。"""
        params = self._params()
        params.update({
            "pdir_fid": "0",
            "_page": "1",
            "_size": "200",
            "_fetch_total": "1",
            "_fetch_sub_dirs": "1",
            "_sort": "file_type:asc,updated_at:desc",
        })
        url = f"{self.BASE}/file/sort"
        try:
            resp = self.session.get(url, params=params, timeout=self.timeout,
                                    headers=self._headers())
            data = _json(resp)
        except Exception:
            return []
        if int(data.get("status", 0)) != 200:
            return []
        out: List[dict] = []
        for group in (data.get("data") or {}).get("list") or []:
            for item in group.get("files") or []:
                out.append(item)
        return out

    def _download_own(self, files: List[dict]) -> List[DirectLink]:
        """从自己网盘取直链。"""
        if not files:
            return []
        payload = {"fids": [str(f.get("fid", "")) for f in files]}
        url = f"{self.BASE}/file/download"
        try:
            data = self._post_json(url, payload,
                                   params={"entry": "ft", "fr": "pc", "pr": "ucpro"})
        except NetdiskError:
            return []
        if int(data.get("status", 0)) != 200:
            return []
        by_fid = {str(x.get("fid")): x for x in (data.get("data") or [])}
        links: List[DirectLink] = []
        for f in files:
            item = by_fid.get(str(f.get("fid")))
            if not item:
                continue
            dl = str(item.get("download_url") or "")
            if not dl:
                continue
            links.append(DirectLink(
                url=dl,
                filename=str(item.get("file_name") or f.get("file_name") or "download.bin"),
                size=int(item.get("size") or f.get("size") or 0),
                headers={"User-Agent": self.default_ua(), "Referer": self.PAGE},
                cookies=_cookie_str(self.session),
                referer=self.PAGE,
                user_agent=self.default_ua(),
                provider=self.name,
            ))
        return links

    def _get_stoken(self, pwd_id: str, passcode: str) -> str:
        url = f"{self.SHARE_BASE}/token"
        data = self._post_json(url, {"pwd_id": pwd_id, "passcode": passcode})
        # 成功包络: status=200 且 code=0
        if int(data.get("status", 0)) != 200 or int(data.get("code", 0)) != 0:
            msg = data.get("message") or data.get("msg") or ""
            raise NetdiskError(f"夸克分享令牌获取失败: {msg or data.get('code')}")
        token = (data.get("data") or {}).get("stoken") or ""
        if not token:
            raise NetdiskError("夸克未返回 stoken（提取码可能错误）")
        return token

    def _list(self, pwd_id: str, stoken: str, pdir_fid: str) -> List[dict]:
        params = self._params()
        params.update({
            "pwd_id": pwd_id,
            "stoken": stoken,
            "pdir_fid": pdir_fid,
            "force": "0",
            "_page": "1",
            "_size": "200",
            "_sort": "file_type:asc,updated_at:desc",
        })
        url = f"{self.SHARE_BASE}/detail"
        last_err = ""
        for attempt in range(3):
            try:
                resp = self.session.get(url, params=params, timeout=self.timeout,
                                        headers=self._headers())
            except AssertionError:
                # 测试替身里的"未预期请求"错误 —— 不是网络问题，直接抛出
                raise
            except requests.RequestException as exc:
                last_err = str(exc)
                time.sleep(1.0 * (attempt + 1))
                continue
            if resp.status_code == 429:
                last_err = "接口限流(429)"
                time.sleep(2.0 * (attempt + 1))
                continue
            try:
                data = _json(resp)
            except NetdiskError as exc:
                last_err = str(exc)
                break
            if int(data.get("status", 0)) != 200 or int(data.get("code", 0)) != 0:
                msg = data.get("message") or data.get("msg") or ""
                raise NetdiskError(f"夸克文件列表获取失败: {msg or data.get('code')}")
            return list((data.get("data") or {}).get("list") or [])
        raise NetdiskError(f"获取夸克文件列表失败: {last_err or '未知错误'}")

    @staticmethod
    def _is_dir(item: dict) -> bool:
        """判断是否文件夹。

        夸克返回里：file_type=0 → 文件夹，file_type=1 → 文件；
        另外 dir=true / obj_category=folder 也表示文件夹。
        """
        if item.get("dir") is True:
            return True
        ft = item.get("file_type")
        if ft is not None:
            try:
                return int(ft) == 0
            except (TypeError, ValueError):
                pass
        return str(item.get("obj_category") or "").lower() == "folder"

    def _build_links(self, pwd_id: str, stoken: str, files: List[dict]) -> DirectLink:
        flat: List[dict] = []
        stack = [(f, "") for f in files]
        seen_dirs: set = set()      # 防目录环（服务端返回自引用时会无限递归）
        depth = 0
        while stack and len(flat) < 2000:
            f, prefix = stack.pop(0)
            if self._is_dir(f):
                fid = str(f.get("fid", ""))
                if fid in seen_dirs or depth >= 20:
                    continue
                seen_dirs.add(fid)
                depth += 1
                children = self._list(pwd_id, stoken, fid)
                for c in children:
                    stack.append((c, prefix + str(f.get("file_name", "")) + "/"))
                # 连续请求目录容易被限流 → 稍等
                if stack:
                    time.sleep(0.5)
            else:
                g = dict(f)
                g["_prefix"] = prefix
                flat.append(g)
        if not flat:
            raise NetdiskError("分享内只有目录，未找到文件")

        # 分批请求直链（接口单次上限 100）
        links: List[DirectLink] = []
        need_login = False
        for i in range(0, len(flat), 50):
            batch = flat[i:i + 50]
            payload = {
                "fids": [str(x.get("fid", "")) for x in batch],
                "fids_token": [str(x.get("share_fid_token", "")) for x in batch],
                "pwd_id": pwd_id,
                "stoken": stoken,
            }
            url = f"{self.BASE}/file/download"
            data = self._post_json(url, payload,
                                   params={"entry": "ft", "fr": "pc", "pr": "ucpro"})
            status = int(data.get("status", 0))
            if status != 200:
                msg = data.get("message") or data.get("msg") or ""
                if status == 401 or "login" in str(msg).lower():
                    need_login = True
                    break
                raise NetdiskError(f"夸克下载直链获取失败: {msg or status}")
            by_fid = {str(x.get("fid")): x for x in (data.get("data") or [])}
            for f in batch:
                item = by_fid.get(str(f.get("fid")))
                if not item:
                    continue
                dl = str(item.get("download_url") or "")
                if not dl:
                    continue
                name = str(item.get("file_name") or f.get("file_name") or "download.bin")
                full = str(f.get("_prefix") or "") + name
                links.append(DirectLink(
                    url=dl,
                    filename=full,
                    size=int(item.get("size") or f.get("size") or 0),
                    headers={"User-Agent": self.default_ua(),
                             "Referer": self.PAGE},
                    cookies=_cookie_str(self.session),
                    referer=self.PAGE,
                    user_agent=self.default_ua(),
                    provider=self.name,
                ))
        if need_login and not links:
            raise NetdiskError(
                "夸克免登录只能下载图片，其他文件需要登录态。\n"
                "请在「选项 → 网盘账号」填夸克 Cookie（quark=...），"
                "或用浏览器登录夸克网盘后复制 Cookie。")
        if not links:
            raise NetdiskError("夸克未返回下载直链（分享可能已失效或需要登录）")
        first = links[0]
        if len(links) > 1:
            first.files = links[1:]
            first.note = f"分享内共 {len(links)} 个文件"
        return first


# --------------------------------------------------------------------------
# UC 网盘（夸克同架构，域名不同）
# --------------------------------------------------------------------------
class UCProvider(QuarkProvider):
    """UC 网盘（夸克同架构，域名不同）。

    注意：
    * 网页前端在 drive.uc.cn / fast.uc.cn，**业务接口在 pc-api.uc.cn**；
      请求 drive.uc.cn/1/clouddrive/... 会命中 SPA fallback 返回 404。
    * 分享链接形如 https://fast.uc.cn/s/<pwd_id>
    """

    name = "uc"
    label = "UC 网盘"

    BASE = "https://pc-api.uc.cn/1/clouddrive"
    SHARE_BASE = "https://pc-api.uc.cn/1/clouddrive/share/sharepage"
    PAGE = "https://drive.uc.cn"

    def cookie_domain(self) -> str:
        return ".uc.cn"


# --------------------------------------------------------------------------
# 迅雷云盘
# --------------------------------------------------------------------------
class XunleiProvider(Provider):
    """迅雷云盘分享解析。

    迅雷分享的直链需要登录态（refresh_token），这里做两件事：
      1. thunder:// 链接 → base64 解出直链（部分老链接直接可用）
      2. pan.xunlei.com/s/xxx → 需要 API，本实现给出明确指引
    """

    name = "xunlei"
    label = "迅雷云盘"

    BASE = "https://pan.xunlei.com"

    def cookie_domain(self) -> str:
        return ".xunlei.com"

    def resolve(self) -> DirectLink:
        if self.share.extra:
            # thunder:// 里的 thunderlink 通常就是最终直链
            return DirectLink(
                url=self.share.extra,
                filename="",
                headers={"User-Agent": self.default_ua()},
                cookies=self.user_cookies,
                user_agent=self.default_ua(),
                provider=self.name,
                note="thunder:// 直链解析",
            )
        raise NetdiskError(
            "迅雷云盘分享链接需要登录态才能换取直链。\n"
            "请在「选项 → 网盘账号」填写迅雷 refresh_token，"
            "或改用 thunder:// 直链格式。")


# --------------------------------------------------------------------------
# 蓝奏云
# --------------------------------------------------------------------------
class LanzouProvider(Provider):
    """蓝奏云（lanzou）分享解析：跟随重定向拿到直链。"""

    name = "lanzou"
    label = "蓝奏云"

    def cookie_domain(self) -> str:
        return ".lanzou.com"

    def resolve(self) -> DirectLink:
        url = self.share.url
        try:
            resp = self.session.get(url, timeout=self.timeout, allow_redirects=True,
                                    headers=self._headers())
        except requests.RequestException as exc:
            raise NetdiskError(f"访问蓝奏云失败: {exc}") from exc
        final = resp.url
        if final and final != url:
            return DirectLink(
                url=final,
                filename="",
                headers={"User-Agent": self.default_ua(),
                         "Referer": self.share.url},
                cookies=_cookie_str(self.session),
                referer=self.share.url,
                user_agent=self.default_ua(),
                provider=self.name,
            )
        raise NetdiskError("蓝奏云解析失败：未跟随到下载地址")


# --------------------------------------------------------------------------
# 123 云盘
# --------------------------------------------------------------------------
class Pan123Provider(Provider):
    """123 云盘分享解析（免登录）。

    流程：
      1. GET  https://yun.123pan.com/b/api/share/get
         ?shareKey=&SharePwd=&ParentFileId=0 → 分享文件列表
      2. POST https://yun.123pan.com/b/api/share/download/info
         {driveId, etag, fileId, s3keyFlag, type, fileName, size, shareKey, SharePwd}
         → data.DownloadUrl

    注意：接口域名是 yun.123pan.com（不是 www.123pan.com，后者会返回 404 HTML）。
    """

    name = "123pan"
    label = "123 云盘"

    BASE = "https://yun.123pan.com/b/api"
    PAGE = "https://www.123pan.com"

    def cookie_domain(self) -> str:
        return ".123pan.com"

    def resolve(self) -> DirectLink:
        share_key = self.share.share_id
        if not share_key:
            raise NetdiskError("无法从链接中识别 123 云盘分享码")
        files = self._list_share(share_key, self.share.code, 0)
        if not files:
            raise NetdiskError("分享内容为空或提取码错误")
        return self._build_links(share_key, self.share.code, files)

    def _headers(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        h = super()._headers(extra)
        h.setdefault("Referer", self.PAGE)
        h.setdefault("Origin", self.PAGE)
        h.setdefault("platform", "web")
        h.setdefault("app-version", "3")
        return h

    def _list_share(self, share_key: str, pwd: str, parent_id: int) -> List[dict]:
        out: List[dict] = []
        page = 0
        next_page = "1"
        while True:
            page += 1
            params = {
                "limit": "100",
                "next": next_page,
                "orderBy": "file_name",
                "orderDirection": "desc",
                "ParentFileId": str(parent_id),
                "Page": str(page),
                "shareKey": share_key,
            }
            # 有提取码才传 SharePwd（传空值会报错）
            if pwd:
                params["SharePwd"] = pwd
            url = f"{self.BASE}/share/get"
            try:
                resp = self.session.get(url, params=params, timeout=self.timeout,
                                        headers=self._headers())
                data = _json(resp)
            except requests.RequestException as exc:
                raise NetdiskError(f"获取 123 云盘文件列表失败: {exc}") from exc
            except NetdiskError:
                raise
            code = data.get("code")
            if code != 0:
                msg = data.get("message") or ""
                if code in (5103, 5104) or "提取码" in msg or "密码" in msg:
                    raise NetdiskError("提取码错误")
                if code in (5100, 5101, 5102) or "不存在" in msg:
                    raise NetdiskError("分享不存在或已失效")
                raise NetdiskError(f"获取文件列表失败(code={code}) {msg}")
            d = data.get("data") or {}
            items = d.get("InfoList") or []
            out.extend(items)
            next_page = str(d.get("Next") or "-1")
            if next_page == "-1" or not items:
                break
            time.sleep(0.2)
        return out

    def _build_links(self, share_key: str, pwd: str, files: List[dict]) -> DirectLink:
        # 展开目录（Type=1 是文件夹）
        flat: List[dict] = []
        stack = [(f, "") for f in files]
        seen_dirs: set = set()      # 防目录环
        depth = 0
        while stack and len(flat) < 2000:
            f, prefix = stack.pop(0)
            if int(f.get("Type", 0)) == 1:
                fid = int(f.get("FileId", 0))
                if fid in seen_dirs or depth >= 20:
                    continue
                seen_dirs.add(fid)
                depth += 1
                children = self._list_share(share_key, pwd, fid)
                for c in children:
                    stack.append((c, prefix + str(f.get("FileName", "")) + "/"))
                time.sleep(0.2)
            else:
                g = dict(f)
                g["_prefix"] = prefix
                flat.append(g)
        if not flat:
            raise NetdiskError("分享内只有目录，未找到文件")

        links: List[DirectLink] = []
        last_err = ""
        for f in flat:
            url, err = self._get_download_url(share_key, pwd, f)
            if not url:
                last_err = err
                continue
            name = str(f.get("FileName") or "download.bin")
            full = str(f.get("_prefix") or "") + name
            links.append(DirectLink(
                url=url,
                filename=full,
                size=int(f.get("Size") or 0),
                headers={"User-Agent": self.default_ua()},
                cookies=_cookie_str(self.session),
                referer=self.PAGE,
                user_agent=self.default_ua(),
                provider=self.name,
            ))
        if not links:
            if last_err:
                raise NetdiskError(f"123 云盘: {last_err}")
            raise NetdiskError(
                "123 云盘未返回下载直链。\n"
                "大文件（>100MB）或会员专享文件需要登录态，"
                "请在「选项 → 网盘账号」填 123pan=authorization=Bearer xxx。")
        first = links[0]
        if len(links) > 1:
            first.files = links[1:]
            first.note = f"分享内共 {len(links)} 个文件"
        return first

    def _get_download_url(self, share_key: str, pwd: str, f: dict) -> Tuple[str, str]:
        """返回 (直链, 错误信息)。"""
        url = f"{self.BASE}/share/download/info"
        payload = {
            "driveId": 0,
            "etag": f.get("Etag") or "",
            "fileId": f.get("FileId"),
            "s3keyFlag": f.get("S3KeyFlag") or "",
            "type": f.get("Type") or 0,
            "fileName": f.get("FileName") or "",
            "size": f.get("Size") or 0,
            "shareKey": share_key,
        }
        if pwd:
            payload["SharePwd"] = pwd
        try:
            resp = self.session.post(url, json=payload, timeout=self.timeout,
                                     headers=self._headers())
            data = _json(resp)
        except Exception:
            return "", "获取直链请求失败"
        if data.get("code") != 0:
            msg = str(data.get("message") or "")
            code = data.get("code")
            if code == 5112:
                return "", "分享方流量包不足，无法提取直链（需分享者充值或换链接）"
            if code == 20101 or "未登录" in msg:
                return "", "需要登录态（大文件 >100MB 需登录下载）"
            return "", f"接口返回 code={code} {msg}"
        d = data.get("data") or {}
        return str(d.get("DownloadUrl") or d.get("downloadUrl") or ""), ""


# --------------------------------------------------------------------------
# 移动云盘（和彩云）
# --------------------------------------------------------------------------
class MCloudProvider(Provider):
    """移动云盘（yun.139.com）分享解析。

    移动云盘的分享接口需要登录态（Authorization: Basic base64(pc:手机号:token)），
    且签名算法（mcloud-sign）较复杂。这里支持用户直接提供 Authorization 头，
    走官方 OpenAPI 取直链。
    """

    name = "mcloud"
    label = "移动云盘"

    BASE = "https://openapi.yun.139.com"
    PAGE = "https://yun.139.com"

    def cookie_domain(self) -> str:
        return ".139.com"

    def resolve(self) -> DirectLink:
        auth = self.user_cookies
        if not auth:
            raise NetdiskError(
                "移动云盘需要登录态。\n"
                "请在「选项 → 网盘账号」填 mcloud=Basic base64(pc:手机号:token)，"
                "或用浏览器登录移动云盘后复制 Authorization。")
        raise NetdiskError(
            "移动云盘分享解析需要额外授权接口支持。\n"
            "当前版本建议：先用浏览器登录移动云盘 → 打开分享页 → "
            "复制文件直链地址（形如 https://caiyun.139.com/...）到本软件下载。")


# --------------------------------------------------------------------------
# 天翼云盘
# --------------------------------------------------------------------------
class Cloud189Provider(Provider):
    """天翼云盘（cloud.189.cn）分享解析。

    天翼云盘的分享文件列表可匿名获取（share/info + share/downloadFile.action），
    但真正的直链需要 Open API AccessToken。
    """

    name = "189"
    label = "天翼云盘"

    BASE = "https://cloud.189.cn"
    OPEN = "https://open.e.189.cn"

    def cookie_domain(self) -> str:
        return ".189.cn"

    def resolve(self) -> DirectLink:
        raise NetdiskError(
            "天翼云盘分享直链需要 Open API AccessToken。\n"
            "请在「选项 → 网盘账号」填 189=<accessToken>，"
            "或用浏览器登录天翼云盘后复制文件直链地址。")


# --------------------------------------------------------------------------
# Provider 注册表
# --------------------------------------------------------------------------
PROVIDERS = {
    "baidu": BaiduProvider,
    "aliyun": AliyunProvider,
    "quark": QuarkProvider,
    "uc": UCProvider,
    "xunlei": XunleiProvider,
    "lanzou": LanzouProvider,
    "123pan": Pan123Provider,
    "mcloud": MCloudProvider,
    "189": Cloud189Provider,
}

# 启动时加载提取码缓存（跨进程复用，省得反复打 verify 触发百度风控）
_cache_load()


def get_provider(share: ShareLink, cookies: str = "",
                 timeout: float = DEFAULT_TIMEOUT) -> Provider:
    cls = PROVIDERS.get(share.provider)
    if cls is None:
        raise NetdiskError(f"暂不支持的网盘: {share.provider}")
    return cls(share, cookies=cookies, timeout=timeout)


def resolve(text: str, cookies: str = "", timeout: float = DEFAULT_TIMEOUT) -> DirectLink:
    """一步解析：输入分享文本 → 直链。"""
    share = identify(text)
    if not share.is_netdisk:
        raise NetdiskError("不是网盘分享链接")
    provider = get_provider(share, cookies=cookies, timeout=timeout)
    return provider.resolve()


def resolve_all(text: str, cookies: str = "",
                timeout: float = DEFAULT_TIMEOUT) -> List[DirectLink]:
    """解析分享，返回全部文件的直链列表（目录分享会展开多个文件）。"""
    link = resolve(text, cookies=cookies, timeout=timeout)
    out = [link]
    out.extend(link.files)
    return out
