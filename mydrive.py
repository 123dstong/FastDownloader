"""我的网盘 —— 列出**自己网盘**里的文件并下载（换赛道，绕开分享通道的限制）。

为什么要有这个：
  * 百度等网盘对**分享链接**的 web 下载做了会员限制
    （实测：下载按钮 class 带 ``is-need-level``，普通会员点了没反应），
    但**个人盘**的文件列表接口（``/api/list``）用 BDUSS 是能正常列的；
  * 分享文件还需要"提取码 → 校验 → 转存"一整套流程，
    而自己的文件**直接就有 fs_id**，省掉所有中间环节；
  * 拿到直链后就能交给本软件的**原生多线程引擎**（``rawhttp.py``）
    做分段加速。

各家支持情况（实测）：

| 网盘 | 列自己网盘 | 取直链 | 说明 |
|---|---|---|---|
| 百度网盘 | ✅ `/api/list` | ⚠ `/api/filemetas?dlink=1` 能拿 dlink，但**普通会员下载 403** | 需 SVIP 才真正可下 |
| 阿里云盘 | ✅ `/v2/myfile/list` 等 | ✅ 直链不限速 | 需 access_token / refresh_token |
| 夸克 / UC | ✅ | ✅ 会员放开 | 需 `__pus` |
| 123 云盘 | ✅ | ✅ | 需 authorization |
"""
from __future__ import annotations

import json
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None  # type: ignore


@dataclass
class DriveFile:
    """自己网盘里的一个文件。"""

    provider: str
    fs_id: str
    name: str
    size: int = 0
    is_dir: bool = False
    path: str = ""
    extra: Dict[str, str] = field(default_factory=dict)

    def label(self) -> str:
        return f"{self.name}  ({human_size_netdisk(self.size)})"


def human_size_netdisk(size: int) -> str:
    """人类可读大小（放在 DriveFile 之后，避免前向引用）。"""
    n = float(size or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{int(n)} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} TB"


class MyDrive:
    """某个网盘的「我的网盘」访问器。"""

    def __init__(self, provider: str, cookies: str = "",
                 timeout: float = 25.0):
        self.provider = provider
        self.cookies = (cookies or "").strip()
        self.timeout = timeout
        self.session = requests.Session() if requests else None
        if self.session is not None:
            self.session.headers.update({
                "User-Agent": self._user_agent(),
                "Accept-Language": "zh-CN,zh;q=0.9",
                # ⚠ 百度返回**损坏的 gzip**（声明 gzip 但内容不是），
                #   不声明 identity 会抛 ContentDecodingError
                "Accept-Encoding": "identity",
            })
            self._apply_cookies(self.cookies)

    # ------------------------------------------------------------------
    def _apply_cookies(self, raw: str) -> None:
        if not self.session:
            return
        domain = {
            "baidu": ".baidu.com",
            "aliyun": ".aliyundrive.com",
            "quark": ".quark.cn",
            "uc": ".uc.cn",
            "123pan": ".123pan.com",
        }.get(self.provider, "")
        for part in raw.split(";"):
            part = part.strip()
            if not part or "=" not in part:
                continue
            k, v = part.split("=", 1)
            k, v = k.strip(), v.strip()
            if self.provider == "aliyun" and k.lower() in (
                    "access_token", "refresh_token"):
                continue
            if domain:
                self.session.cookies.set(k, v, domain=domain)

    def _user_agent(self) -> str:
        """百度用**客户端 UA** 更稳（web UA 会被限速/拒绝）。

        实测（2026-11-28）：``netdisk;6.7.1.9;PC;PC-Windows;10.0.17763;
        WindowsBaiduYunGuanJia`` 拿到的直链下载正常，浏览器 UA 则经常 403。
        """
        if self.provider == "baidu":
            return ("netdisk;6.7.1.9;PC;PC-Windows;10.0.17763;"
                    "WindowsBaiduYunGuanJia")
        return ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36")

    def _raw_values(self) -> Dict[str, str]:
        kv: Dict[str, str] = {}
        for part in self.cookies.split(";"):
            part = part.strip()
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            kv[k.strip()] = v.strip()
        return kv

    # ------------------------------------------------------------------
    def list_files(self, dir_path: str = "/",
                   limit: int = 300) -> List[DriveFile]:
        """列出自己网盘里的文件。"""
        if self.provider == "baidu":
            return self._list_baidu(dir_path, limit)
        if self.provider == "aliyun":
            return self._list_aliyun(dir_path, limit)
        if self.provider in ("quark", "uc"):
            return self._list_quark(dir_path, limit)
        if self.provider == "123pan":
            return self._list_123pan(dir_path, limit)
        raise NotImplementedError(f"暂不支持列 {self.provider} 的个人网盘")

    def get_link(self, file: DriveFile) -> Optional[dict]:
        """拿文件的直链（返回 {"url","headers","cookies","referer","user_agent"}）。"""
        if self.provider == "baidu":
            return self._link_baidu(file)
        if self.provider == "aliyun":
            return self._link_aliyun(file)
        if self.provider in ("quark", "uc"):
            return self._link_quark(file)
        if self.provider == "123pan":
            return self._link_123pan(file)
        return None

    # ------------------------------------------------------------------
    # 百度
    # ------------------------------------------------------------------
    def _list_baidu(self, dir_path: str, limit: int) -> List[DriveFile]:
        out: List[DriveFile] = []
        page = 1
        while len(out) < limit:
            try:
                r = self.session.get(
                    "https://pan.baidu.com/api/list"
                    f"?dir={urllib.parse.quote(dir_path)}"
                    "&order=name&desc=0&clienttype=0&app_id=250528&web=1"
                    f"&page={page}&num=100",
                    headers={"Referer": "https://pan.baidu.com/disk/main"},
                    timeout=self.timeout)
                data = r.json()
            except Exception:
                break
            if int(data.get("errno", -1)) != 0:
                break
            items = data.get("list") or []
            for it in items:
                out.append(DriveFile(
                    provider="baidu",
                    fs_id=str(it.get("fs_id") or ""),
                    name=str(it.get("server_filename") or ""),
                    size=int(it.get("size") or 0),
                    is_dir=str(it.get("isdir", "0")) == "1",
                    path=str(it.get("path") or ""),
                ))
            if len(items) < 100:
                break
            page += 1
        return out[:limit]

    def _link_baidu(self, file: DriveFile) -> Optional[dict]:
        """拿百度自己网盘里某文件的直链。

        ✅ **已验证可用**（2026-11-28）的正确接口（来自油猴脚本
        syhyz1990/baiduyun 的逆向）：

        ``GET /rest/2.0/pcs/file?method=download&path=<绝对路径>
             &random=<随机>&app_id=498065``

        → 返回 **302**，``Location`` 就是**带全部提速参数**的真实直链：

        ``https://qdall01.baidupcs.com/file/<md5>?bkt=..&fid=..&time=..
          &sign=..&size=..&sta_dx=..&sta_cs=..&csl=..&tsl=..&expires=8h&...``

        关键点：
          * 不需要 ``sign``/``yunData``（那些是分享页用的，且新版已没 yunData）
          * 直链**有效期 8 小时**、**可复用**、**支持并发 Range**
          * 单条直链的流量配额约 **21 MB**（超了会断），长文件要分段多次取直链
          * ⚠ 必须 ``Accept-Encoding: identity`` —— 百度返回**损坏的 gzip**
          * 用**客户端 UA** 更稳：``netdisk;6.7.1.9;PC;PC-Windows;...``

        之前 403 的原因：用的是 ``/api/filemetas`` 的 dlink（**没有 sta_* 参数**），
        那个直链 web 端不放行。
        """
        link = self._link_baidu_via_page(file)
        if link:
            return link
        return self._link_baidu_rest(file)

    def _link_baidu_rest(self, file: DriveFile) -> Optional[dict]:
        """REST 接口拿直链（302 → Location）。"""
        path = file.path or ("/" + file.name)
        url = ("https://pcs.baidu.com/rest/2.0/pcs/file?method=download"
               f"&path={urllib.parse.quote(path)}"
               f"&random={time.time()}&app_id=498065")
        try:
            r = self.session.get(url, timeout=self.timeout,
                                 allow_redirects=False)
        except Exception:
            return None
        loc = str(r.headers.get("Location") or "")
        if not loc:
            return None
        ua = self.session.headers["User-Agent"]
        # sta_cs = 服务端下发的「客户端加速通道」状态：
        #   0 → 未开启下载提速（会被限速到 ~0.08 MB/s）
        #   1 → 已开启（官方免费提速，走 P2P 通道）
        sta_cs = ""
        try:
            q = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)
            sta_cs = (q.get("sta_cs") or [""])[0]
        except Exception:
            pass
        return {
            "url": loc,
            "headers": {"User-Agent": ua},
            "cookies": self._cookie_header(),
            "referer": "https://pan.baidu.com/disk/main",
            "user_agent": ua,
            "filename": file.name,
            "size": file.size,
            # 直链有效期 8 小时、单条配额 ~21MB
            "expires": 8 * 3600,
            "quota": 21 * 1024 * 1024,
            "sta_cs": sta_cs,
            "accelerated": sta_cs == "1",
        }

    # 页面上下文（由 login_window.BrowserSession 注入）
    page_session = None          # type: ignore

    def _link_baidu_via_page(self, file: DriveFile) -> Optional[dict]:
        """借浏览器页面算 sign 并调 /api/download，拿 302 的 Location。"""
        sess = getattr(self, "page_session", None)
        if sess is None:
            return None
        cdp = getattr(sess, "cdp", None)
        if cdp is None:
            return None
        import json as _json
        import urllib.parse as _up

        # 1) 在页面里算 sign / timestamp / logid / bdstoken
        js = (
            "(function(){try{"
            "var y=window.yunData||(window.unsafeWindow&&window.unsafeWindow.yunData);"
            "if(!y)return 'NO_YUNDATA';"
            "var f;try{f=new Function('return '+y.sign2)();}"
            "catch(e){return 'SIGNFN_ERR:'+e.message;}"
            "var b64=function(s){return window.btoa(unescape(encodeURIComponent(s)));};"
            "var uid='';try{uid=window.tools&&window.tools.getCookie"
            "?window.tools.getCookie('BAIDUID'):"
            "((document.cookie.match(/BAIDUID=([^;]+)/)||[])[1]||'');}catch(e){}"
            "return JSON.stringify({sign:b64(f(y.sign5,y.sign1)),"
            "timestamp:y.timestamp||Math.floor(Date.now()/1000),"
            "logid:b64(uid||''),bdstoken:y.MYBDSTOKEN||''});"
            "}catch(e){return 'ERR:'+e.message;}})()"
        )
        raw = str(cdp.eval(js) or "")
        if raw.startswith(("ERR", "NO_", "SIGNFN")):
            return None
        try:
            p = _json.loads(raw)
        except Exception:
            return None

        # 2) 在页面里发请求（自动带 cookie），拿 302 的 Location
        fidlist = f"[{file.fs_id}]"
        url = ("https://pan.baidu.com/api/download"
               f"?sign={_up.quote(str(p.get('sign') or ''))}"
               f"&timestamp={p.get('timestamp')}"
               f"&fidlist={_up.quote(fidlist)}"
               f"&type=dlink&channel=chunlei&web=1&app_id=498065"
               f"&bdstoken={_up.quote(str(p.get('bdstoken') or ''))}"
               f"&logid={_up.quote(str(p.get('logid') or ''))}&clienttype=0")
        js2 = (
            "new Promise(function(resolve){"
            "var x=new XMLHttpRequest();"
            "x.open('GET',__U__,true);"
            "x.onload=function(){resolve(JSON.stringify({status:x.status,"
            "url:x.responseURL,text:(x.responseText||'').slice(0,300)}));};"
            "x.onerror=function(){resolve('XHR_ERR');};"
            "x.ontimeout=function(){resolve('XHR_TIMEOUT');};"
            "x.timeout=20000;x.send();})"
        ).replace("__U__", _json.dumps(url))
        res = str(cdp.eval(js2) or "")
        if not res or res.startswith(("XHR", "ERR")):
            return None
        try:
            info = _json.loads(res)
        except Exception:
            return None
        real = str(info.get("url") or "")
        if not real or real.endswith("/api/download"):
            # 没跟着 302 走（可能被拦），退回用 Location 从 text 里找
            m = re.search(r'"(?:dlink|url|location)"\s*:\s*"(https?://[^"]+)"',
                          str(info.get("text") or ""))
            if m:
                real = m.group(1)
            else:
                return None
        ua = self.session.headers["User-Agent"]
        return {
            "url": real,
            "headers": {"User-Agent": ua},
            "cookies": self._cookie_header(),
            "referer": "https://pan.baidu.com/disk/main",
            "user_agent": ua,
            "filename": file.name,
            "size": file.size,
        }

    def _baidu_uk(self) -> str:
        if getattr(self, "_uk", ""):
            return self._uk
        try:
            r = self.session.get(
                "https://pan.baidu.com/rest/2.0/xpan/nas?method=uinfo"
                "&clienttype=0&app_id=250528&web=1",
                headers={"Referer": "https://pan.baidu.com/disk/main"},
                timeout=self.timeout)
            uk = str(r.json().get("uk") or "")
        except Exception:
            uk = ""
        self._uk = uk
        return uk

    def _cookie_header(self) -> str:
        if not self.session:
            return ""
        return "; ".join(f"{k}={v}" for k, v in
                         self.session.cookies.get_dict().items())

    # ------------------------------------------------------------------
    # 阿里云盘
    # ------------------------------------------------------------------
    def _aliyun_auth(self) -> str:
        kv = self._raw_values()
        tok = kv.get("access_token") or ""
        if not tok:
            rt = kv.get("refresh_token") or ""
            if rt:
                tok = self._aliyun_refresh(rt)
        if tok:
            self.session.headers["Authorization"] = f"Bearer {tok}"
        return tok

    def _aliyun_refresh(self, refresh_token: str) -> str:
        try:
            r = requests.post(
                "https://auth.aliyundrive.com/v2/account/token",
                data={"grant_type": "refresh_token",
                      "refresh_token": refresh_token},
                headers={"Content-Type": "application/json"},
                timeout=self.timeout)
            data = r.json()
            return str(data.get("access_token") or "")
        except Exception:
            return ""

    def _list_aliyun(self, dir_path: str, limit: int) -> List[DriveFile]:
        tok = self._aliyun_auth()
        if not tok:
            return []
        out: List[DriveFile] = []
        page = 1
        while len(out) < limit:
            try:
                r = self.session.post(
                    "https://api.aliyundrive.com/v2/myfile/list",
                    params={"page_token": "", "page_size": 200,
                            "order_by": "name", "order_direction": "ASC"},
                    json={"drive_id": "", "parent_file_id": dir_path,
                          "category": "", "type": "ALL"},
                    timeout=self.timeout)
                data = r.json()
            except Exception:
                break
            items = data.get("items") or []
            for it in items:
                out.append(DriveFile(
                    provider="aliyun",
                    fs_id=str(it.get("file_id") or ""),
                    name=str(it.get("name") or ""),
                    size=int(it.get("size") or 0),
                    is_dir=it.get("type") == "folder",
                    path=str(it.get("path") or ""),
                    extra={"parent_file_id": str(it.get("parent_file_id") or "")},
                ))
            pt = str(data.get("next_page_token") or "")
            if not items or not pt:
                break
            page += 1
        return out[:limit]

    def _link_aliyun(self, file: DriveFile) -> Optional[dict]:
        tok = self._aliyun_auth()
        if not tok or not file.fs_id:
            return None
        try:
            r = self.session.post(
                "https://api.aliyundrive.com/v2/file/get_download_url",
                json={"drive_id": "", "file_id": file.fs_id},
                timeout=self.timeout)
            data = r.json()
        except Exception:
            return None
        url = str(data.get("download_url") or "")
        if not url:
            return None
        ua = self.session.headers["User-Agent"]
        return {
            "url": url,
            "headers": {"User-Agent": ua,
                        "Authorization": f"Bearer {tok}"},
            "cookies": "",
            "referer": "https://www.aliyundrive.com/",
            "user_agent": ua,
            "filename": file.name,
            "size": file.size,
        }

    # ------------------------------------------------------------------
    # 夸克 / UC
    # ------------------------------------------------------------------
    def _list_quark(self, dir_path: str, limit: int) -> List[DriveFile]:
        kv = self._raw_values()
        pus = kv.get("__pus") or ""
        if not pus:
            return []
        host = ("drive-pc.quark.cn" if self.provider == "quark"
                else "pc-api.uc.cn")
        out: List[DriveFile] = []
        page = 1
        while len(out) < limit:
            try:
                r = self.session.get(
                    f"https://{host}/1/clouddrive/file/sort"
                    f"?pdir_fid={urllib.parse.quote(dir_path)}"
                    f"&pdir_root=all&_page={page}&_size=100"
                    "&_fetch_total=1&_fetch_banner=1&_fetch_share=0"
                    "&_fetch_task=1&_fetch_finish=1&_sort=file_type:asc,"
                    "updated_at:asc&_page_size=100",
                    headers={"Cookie": f"__pus={pus}",
                             "Referer": "https://pan.quark.cn/"},
                    timeout=self.timeout)
                data = r.json()
            except Exception:
                break
            if int(data.get("status", -1)) != 200:
                break
            items = (data.get("data") or {}).get("list") or []
            for it in items:
                out.append(DriveFile(
                    provider=self.provider,
                    fs_id=str(it.get("fid") or ""),
                    name=str(it.get("file_name") or ""),
                    size=int(it.get("size") or 0),
                    is_dir=it.get("dir") is True,
                    path=str(it.get("pdir_fid") or dir_path),
                ))
            if len(items) < 100:
                break
            page += 1
        return out[:limit]

    def _link_quark(self, file: DriveFile) -> Optional[dict]:
        kv = self._raw_values()
        pus = kv.get("__pus") or ""
        if not pus or not file.fs_id:
            return None
        host = ("drive-pc.quark.cn" if self.provider == "quark"
                else "pc-api.uc.cn")
        try:
            r = self.session.get(
                f"https://{host}/1/clouddrive/file/download?fids=[{file.fs_id}]",
                headers={"Cookie": f"__pus={pus}",
                         "Referer": "https://pan.quark.cn/"},
                timeout=self.timeout)
            data = r.json()
        except Exception:
            return None
        items = data.get("data") or []
        if not items:
            return None
        url = str(items[0].get("download_url") or "")
        if not url:
            return None
        ua = self.session.headers["User-Agent"]
        return {
            "url": url,
            "headers": {"User-Agent": ua},
            "cookies": f"__pus={pus}",
            "referer": "https://pan.quark.cn/",
            "user_agent": ua,
            "filename": file.name,
            "size": file.size,
        }

    # ------------------------------------------------------------------
    # 123 云盘
    # ------------------------------------------------------------------
    def _list_123pan(self, dir_path: str, limit: int) -> List[DriveFile]:
        auth = self._raw_values().get("authorization") or ""
        if not auth:
            return []
        out: List[DriveFile] = []
        page = 1
        while len(out) < limit:
            try:
                r = self.session.get(
                    "https://www.123pan.com/api/v2/file/list",
                    params={"parent_file_id": dir_path, "page": page,
                            "limit": 100, "search_key": "", "order_by": "file_name",
                            "order_direction": "asc"},
                    headers={"Authorization": auth,
                             "Referer": "https://www.123pan.com/"},
                    timeout=self.timeout)
                data = r.json()
            except Exception:
                break
            if int(data.get("code", -1)) not in (0, 200):
                break
            items = (data.get("data") or {}).get("list") or []
            for it in items:
                out.append(DriveFile(
                    provider="123pan",
                    fs_id=str(it.get("fileId") or it.get("id") or ""),
                    name=str(it.get("name") or ""),
                    size=int(it.get("size") or 0),
                    is_dir=it.get("isDir") is True,
                    path=str(it.get("parentFileId") or dir_path),
                ))
            if len(items) < 100:
                break
            page += 1
        return out[:limit]

    def _link_123pan(self, file: DriveFile) -> Optional[dict]:
        auth = self._raw_values().get("authorization") or ""
        if not auth or not file.fs_id:
            return None
        try:
            r = self.session.get(
                "https://www.123pan.com/api/v2/file/get_download_url",
                params={"file_id": file.fs_id},
                headers={"Authorization": auth,
                         "Referer": "https://www.123pan.com/"},
                timeout=self.timeout)
            data = r.json()
        except Exception:
            return None
        url = str(data.get("data") or "")
        if not url:
            return None
        ua = self.session.headers["User-Agent"]
        return {
            "url": url,
            "headers": {"User-Agent": ua},
            "cookies": "",
            "referer": "https://www.123pan.com/",
            "user_agent": ua,
            "filename": file.name,
            "size": file.size,
        }


if __name__ == "__main__":
    import sys
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    prov = sys.argv[1] if len(sys.argv) > 1 else "baidu"
    cred = sys.argv[2] if len(sys.argv) > 2 else ""
    md = MyDrive(prov, cred)
    fs = md.list_files()
    print(f"{prov}: {len(fs)} 个文件")
    for f in fs[:20]:
        print(f"  {'[D]' if f.is_dir else '   '} {f.label()}  id={f.fs_id}")
