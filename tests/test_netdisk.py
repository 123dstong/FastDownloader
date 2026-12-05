"""网盘链接识别与解析单元测试。

全部离线：用假响应替换 HTTP，不发真实网络请求。

运行: python -m unittest discover -s tests -v
"""
import json
import sys
import unittest
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import netdisk  # noqa: E402
from models import AppSettings, DownloadTask  # noqa: E402


class FakeResponse:
    """最小化的 requests.Response 替身。"""

    def __init__(self, payload=None, text="", status_code=200, headers=None, url=""):
        self._payload = payload
        self.text = text if text else (json.dumps(payload) if payload is not None else "")
        self.status_code = status_code
        self.headers = headers or {}
        self.url = url
        self.cookies = {}

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeSession:
    """按 (method, url 前缀) 路由的假 Session。"""

    def __init__(self, routes=None):
        self.routes = routes or {}
        self.calls = []
        self.cookies = _FakeCookieJar()
        self.headers = {}

    def _match(self, method, url):
        for (m, prefix), handler in self.routes.items():
            if m == method and url.startswith(prefix):
                return handler
        return None

    def get(self, url, **kw):
        self.calls.append(("GET", url, kw))
        h = self._match("GET", url)
        if h is None:
            raise AssertionError(f"未预期的 GET: {url}")
        return h(url, kw) if callable(h) else h

    def post(self, url, **kw):
        self.calls.append(("POST", url, kw))
        h = self._match("POST", url)
        if h is None:
            raise AssertionError(f"未预期的 POST: {url}")
        return h(url, kw) if callable(h) else h


class _FakeCookieJar(dict):
    def get_dict(self):
        return dict(self)

    def set(self, k, v, domain=None, **kw):
        self[k] = v

    def setdefault(self, k, v=None):
        return self.setdefault(k, v)


# --------------------------------------------------------------------------
# 识别层
# --------------------------------------------------------------------------
class TestIdentify(unittest.TestCase):
    def test_baidu_share_link(self):
        s = netdisk.identify("https://pan.baidu.com/s/13fTBd5tvk-6a7TdxsTaS_w?pwd=nsdp")
        self.assertEqual(s.provider, "baidu")
        self.assertEqual(s.code, "nsdp")
        self.assertEqual(s.share_id, "13fTBd5tvk-6a7TdxsTaS_w")

    def test_baidu_surl_form(self):
        s = netdisk.identify("https://pan.baidu.com/share/init?surl=3fTBd5tvk-6a7TdxsTaS_w")
        self.assertEqual(s.provider, "baidu")
        self.assertEqual(s.share_id, "13fTBd5tvk-6a7TdxsTaS_w")

    def test_aliyun(self):
        s = netdisk.identify("https://www.alipan.com/s/xSQHFWc92Xk")
        self.assertEqual(s.provider, "aliyun")
        self.assertEqual(s.share_id, "xSQHFWc92Xk")

    def test_quark(self):
        s = netdisk.identify("https://pan.quark.cn/s/74a64097ae98")
        self.assertEqual(s.provider, "quark")
        self.assertEqual(s.share_id, "74a64097ae98")

    def test_uc(self):
        s = netdisk.identify("https://drive.uc.cn/s/abc123")
        self.assertEqual(s.provider, "uc")
        self.assertEqual(s.share_id, "abc123")

    def test_xunlei_web(self):
        s = netdisk.identify("https://pan.xunlei.com/s/VOjz2RRQfMj3uN_UfI6lBnpgA1?pwd=k8iu")
        self.assertEqual(s.provider, "xunlei")
        self.assertEqual(s.code, "k8iu")

    def test_xunlei_thunder(self):
        # base64("thunderlink=http://file.com/a.txt")
        import base64
        payload = base64.urlsafe_b64encode(
            b"thunderlink=http://file.com/a.txt").decode()
        s = netdisk.identify(f"thunder://{payload}")
        self.assertEqual(s.provider, "xunlei")
        self.assertEqual(s.extra, "http://file.com/a.txt")

    def test_lanzou(self):
        s = netdisk.identify("https://wwa.lanzoux.com/i1abcd")
        self.assertEqual(s.provider, "lanzou")

    def test_plain_url_not_netdisk(self):
        s = netdisk.identify("https://example.com/file.zip")
        self.assertEqual(s.provider, "")
        self.assertFalse(s.is_netdisk)

    def test_empty(self):
        s = netdisk.identify("")
        self.assertFalse(s.is_netdisk)

    # -- 提取码的各种写法 --
    def test_code_from_text(self):
        s = netdisk.identify("百度网盘链接 https://pan.baidu.com/s/1abcdefg 提取码: 8888")
        self.assertEqual(s.provider, "baidu")
        self.assertEqual(s.code, "8888")

    def test_code_from_fullwidth_colon(self):
        s = netdisk.identify("https://pan.baidu.com/s/1abcdefg 提取码：abcd")
        self.assertEqual(s.code, "abcd")

    def test_code_from_hash_tq(self):
        s = netdisk.identify("https://pan.baidu.com/s/1abcdefg#tq=xy12")
        self.assertEqual(s.code, "xy12")

    def test_code_from_password_param(self):
        s = netdisk.identify("https://pan.quark.cn/s/abc123?password=qq11")
        self.assertEqual(s.code, "qq11")

    def test_code_from_passcode_param(self):
        s = netdisk.identify("https://pan.quark.cn/s/abc123?passcode=zz22")
        self.assertEqual(s.code, "zz22")

    def test_url_extracted_from_surrounding_text(self):
        text = "这个资源不错 https://pan.baidu.com/s/1abcdefg?pwd=1234 大家自取"
        s = netdisk.identify(text)
        self.assertEqual(s.provider, "baidu")
        self.assertTrue(s.url.startswith("https://pan.baidu.com/s/"))
        self.assertEqual(s.code, "1234")

    def test_is_netdisk_url_helper(self):
        self.assertTrue(netdisk.is_netdisk_url("https://pan.quark.cn/s/abc"))
        self.assertFalse(netdisk.is_netdisk_url("https://example.com/a.zip"))

    def test_provider_label(self):
        self.assertEqual(netdisk.provider_label("baidu"), "百度网盘")
        self.assertEqual(netdisk.provider_label("quark"), "夸克网盘")
        self.assertEqual(netdisk.provider_label("nope"), "nope")


# --------------------------------------------------------------------------
# 夸克解析（离线模拟）
# --------------------------------------------------------------------------
class TestQuarkResolve(unittest.TestCase):
    def _make_provider(self, routes):
        p = netdisk.QuarkProvider(netdisk.identify("https://pan.quark.cn/s/abc123"))
        p.session = FakeSession(routes)
        return p

    def test_resolve_single_file(self):
        routes = {
            ("POST", "https://drive-pc.quark.cn/1/clouddrive/share/sharepage/token"):
                FakeResponse({"status": 200, "code": 0, "message": "ok",
                              "data": {"stoken": "ST_123"}}),
            ("GET", "https://drive-pc.quark.cn/1/clouddrive/share/sharepage/detail"):
                FakeResponse({"status": 200, "code": 0, "message": "ok", "data": {"list": [
                    {"fid": "F1", "file_name": "movie.mp4", "size": 1024,
                     "share_fid_token": "SFT1", "file_type": 1},
                ]}}),
            ("POST", "https://drive-pc.quark.cn/1/clouddrive/file/download"):
                FakeResponse({"status": 200, "code": 0, "data": [
                    {"fid": "F1", "file_name": "movie.mp4", "size": 1024,
                     "download_url": "https://cdn.quark.cn/movie.mp4?sign=x"},
                ]}),
        }
        p = self._make_provider(routes)
        link = p.resolve()
        self.assertEqual(link.provider, "quark")
        self.assertEqual(link.filename, "movie.mp4")
        self.assertEqual(link.size, 1024)
        self.assertEqual(link.url, "https://cdn.quark.cn/movie.mp4?sign=x")
        self.assertEqual(link.referer, "https://pan.quark.cn")

    def test_resolve_folder_multiple_files(self):
        routes = {
            ("POST", "https://drive-pc.quark.cn/1/clouddrive/share/sharepage/token"):
                FakeResponse({"status": 200, "code": 0, "data": {"stoken": "ST"}}),
            ("GET", "https://drive-pc.quark.cn/1/clouddrive/share/sharepage/detail"):
                # 根目录只有文件夹
                FakeResponse({"status": 200, "code": 0, "data": {"list": [
                    {"fid": "D1", "file_name": "合集", "file_type": 0},
                ]}}),
            ("POST", "https://drive-pc.quark.cn/1/clouddrive/file/download"):
                FakeResponse({"status": 200, "code": 0, "data": [
                    {"fid": "F1", "file_name": "a.mp4", "size": 10,
                     "download_url": "https://cdn/a.mp4"},
                    {"fid": "F2", "file_name": "b.mp4", "size": 20,
                     "download_url": "https://cdn/b.mp4"},
                ]}),
        }
        p = self._make_provider(routes)
        # 让 detail 对子目录返回文件（按 query 参数匹配）
        orig = routes[("GET", "https://drive-pc.quark.cn/1/clouddrive/share/sharepage/detail")]

        def detail(url, kw):
            if kw.get("params", {}).get("pdir_fid") == "D1":
                return FakeResponse({"status": 200, "code": 0, "data": {"list": [
                    {"fid": "F1", "file_name": "a.mp4", "size": 10, "share_fid_token": "T1", "file_type": 1},
                    {"fid": "F2", "file_name": "b.mp4", "size": 20, "share_fid_token": "T2", "file_type": 1},
                ]}})
            return orig

        routes[("GET", "https://drive-pc.quark.cn/1/clouddrive/share/sharepage/detail")] = detail
        link = p.resolve()
        self.assertEqual(link.filename, "合集/a.mp4")
        self.assertEqual(len(link.files), 1)
        self.assertEqual(link.files[0].filename, "合集/b.mp4")
        self.assertIn("2 个文件", link.note)

    def test_directory_cycle_does_not_hang(self):
        """服务端返回自引用目录时不能无限递归（历史 bug）。"""
        routes = {
            ("POST", "https://drive-pc.quark.cn/1/clouddrive/share/sharepage/token"):
                FakeResponse({"status": 200, "code": 0, "data": {"stoken": "ST"}}),
            ("GET", "https://drive-pc.quark.cn/1/clouddrive/share/sharepage/detail"):
                # 永远返回同一个目录（自引用）
                FakeResponse({"status": 200, "code": 0, "data": {"list": [
                    {"fid": "D1", "file_name": "环", "file_type": 0},
                ]}}),
        }
        p = self._make_provider(routes)
        with self.assertRaises(netdisk.NetdiskError) as ctx:
            p.resolve()
        self.assertIn("目录", str(ctx.exception))

    def test_wrong_code_raises(self):
        routes = {
            ("POST", "https://drive-pc.quark.cn/1/clouddrive/share/sharepage/token"):
                FakeResponse({"status": 200, "code": 41008, "message": "stoken invalid"}),
        }
        p = self._make_provider(routes)
        with self.assertRaises(netdisk.NetdiskError) as ctx:
            p.resolve()
        self.assertIn("令牌", str(ctx.exception))

    def test_needs_login_gives_hint(self):
        """夸克免登录只能下图片，其他文件返回 401 → 提示填 Cookie。"""
        routes = {
            ("POST", "https://drive-pc.quark.cn/1/clouddrive/share/sharepage/token"):
                FakeResponse({"status": 200, "code": 0, "data": {"stoken": "ST"}}),
            ("GET", "https://drive-pc.quark.cn/1/clouddrive/share/sharepage/detail"):
                FakeResponse({"status": 200, "code": 0, "data": {"list": [
                    {"fid": "F1", "file_name": "big.mp4", "size": 100,
                     "share_fid_token": "T1", "file_type": 1},
                ]}}),
            ("POST", "https://drive-pc.quark.cn/1/clouddrive/file/download"):
                FakeResponse({"status": 401, "code": 31001,
                              "message": "require login [pc web guest only allows single image]"}),
        }
        p = self._make_provider(routes)
        with self.assertRaises(netdisk.NetdiskError) as ctx:
            p.resolve()
        self.assertIn("Cookie", str(ctx.exception))


# --------------------------------------------------------------------------
# 阿里云盘解析
# --------------------------------------------------------------------------
class TestAliyunResolve(unittest.TestCase):
    def _make_provider(self, routes, code=""):
        p = netdisk.AliyunProvider(netdisk.identify("https://www.alipan.com/s/abc123"))
        p.share.code = code
        p.session = FakeSession(routes)
        return p

    def test_resolve(self):
        routes = {
            ("POST", "https://api.aliyundrive.com/v2/share_link/get_share_token"):
                FakeResponse({"share_token": "TK", "expires_in": 1800}),
            ("POST", "https://api.aliyundrive.com/adrive/v3/file/list"):
                FakeResponse({"items": [
                    {"file_id": "F1", "name": "doc.pdf", "size": 100, "type": "file"},
                ]}),
            ("POST", "https://api.aliyundrive.com/v2/file/get_share_link_download_url"):
                FakeResponse({"download_url": "https://cdn.aliyundrive.com/doc.pdf"}),
        }
        p = self._make_provider(routes)
        link = p.resolve()
        self.assertEqual(link.provider, "aliyun")
        self.assertEqual(link.filename, "doc.pdf")
        self.assertEqual(link.url, "https://cdn.aliyundrive.com/doc.pdf")
        self.assertEqual(link.headers.get("x-share-token"), "TK")

    def test_invalid_code(self):
        routes = {
            ("POST", "https://api.aliyundrive.com/v2/share_link/get_share_token"):
                FakeResponse({"code": "InvalidSharePwd", "message": "提取码错误"}),
        }
        p = self._make_provider(routes)
        with self.assertRaises(netdisk.NetdiskError) as ctx:
            p.resolve()
        self.assertIn("提取码", str(ctx.exception))

    def test_no_download_url_raises_hint(self):
        routes = {
            ("POST", "https://api.aliyundrive.com/v2/share_link/get_share_token"):
                FakeResponse({"share_token": "TK"}),
            ("POST", "https://api.aliyundrive.com/adrive/v3/file/list"):
                FakeResponse({"items": [
                    {"file_id": "F1", "name": "big.mp4", "size": 10, "type": "file"},
                ]}),
            ("POST", "https://api.aliyundrive.com/v2/file/get_share_link_download_url"):
                FakeResponse({"code": "NotFound"}),
        }
        p = self._make_provider(routes)
        with self.assertRaises(netdisk.NetdiskError) as ctx:
            p.resolve()
        # 错误信息要说明是取直链失败
        msg = str(ctx.exception)
        self.assertIn("阿里云盘", msg)
        self.assertIn("NotFound", msg)


# --------------------------------------------------------------------------
# 百度网盘解析
# --------------------------------------------------------------------------
class TestBaiduResolve(unittest.TestCase):
    def _make_provider(self, routes, code="nsdp"):
        p = netdisk.BaiduProvider(netdisk.identify("https://pan.baidu.com/s/13fTBd5tvk-6a7TdxsTaS_w?pwd=nsdp"))
        p.share.code = code
        p.session = FakeSession(routes)
        return p

    def test_resolve(self):
        routes = {
            ("GET", "https://pan.baidu.com/share/init"):
                FakeResponse(text=""),
            ("POST", "https://pan.baidu.com/share/verify"):
                FakeResponse({"errno": 0, "randsk": "RAND%2FSK"}),
            ("GET", "https://pan.baidu.com/s/"):
                FakeResponse(text='var d={shareid:"16364495271",uk:"1227964813",sign:"SIG",timestamp:"TS"};'),
            ("GET", "https://pan.baidu.com/share/list"):
                FakeResponse({"errno": 0, "list": [
                    {"fs_id": "892549727248113", "server_filename": "guide.pdf",
                     "size": "1082476", "isdir": "0", "path": "/g/guide.pdf"},
                ], "total": 1}),
            ("GET", "https://pan.baidu.com/share/tplconfig"):
                FakeResponse({"data": {"sign": "SIG", "timestamp": "TS"}}),
            ("POST", "https://pan.baidu.com/api/sharedownload"):
                FakeResponse({"errno": 0, "list": [
                    {"dlink": "https://d.pcs.baidu.com/file?fid=892"},
                ]}),
        }
        p = self._make_provider(routes)
        link = p.resolve()
        self.assertEqual(link.provider, "baidu")
        self.assertEqual(link.filename, "guide.pdf")
        self.assertEqual(link.size, 1082476)
        self.assertEqual(link.url, "https://d.pcs.baidu.com/file?fid=892")

    def test_wrong_code(self):
        routes = {
            ("GET", "https://pan.baidu.com/share/init"): FakeResponse(text=""),
            ("POST", "https://pan.baidu.com/share/verify"):
                FakeResponse({"errno": -12, "err_msg": "验证码错误"}),
        }
        p = self._make_provider(routes, code="xxxx")
        with self.assertRaises(netdisk.NetdiskError) as ctx:
            p.resolve()
        self.assertIn("提取码", str(ctx.exception))

    def test_sekey_cache_avoids_second_verify(self):
        """★ 缓存命中时**不再打 /share/verify**（百度 verify 有严 IP 限流）。"""
        netdisk._SEKEY_CACHE.clear()
        # 分享码去掉前导 "1" 后的 bare_surl（_verify 用的就是它）
        bare = "3fTBd5tvk-6a7TdxsTaS_w"
        key = netdisk._cache_key("baidu", bare, "nsdp")
        netdisk._cache_put(key, "CACHED%2FRANDSK")

        routes = {
            ("GET", "https://pan.baidu.com/share/init"): FakeResponse(text=""),
            # 故意**不提供** verify 路由 —— 如果代码去打 verify 就会失败
            ("GET", "https://pan.baidu.com/s/"):
                FakeResponse(text='var d={shareid:"123",uk:"456"};'),
            ("GET", "https://pan.baidu.com/share/list"):
                FakeResponse({"errno": 0, "list": [
                    {"fs_id": "1", "server_filename": "x.bin", "size": "1",
                     "isdir": "0"},
                ]}),
            ("GET", "https://pan.baidu.com/share/tplconfig"):
                FakeResponse({"data": {"sign": "SIG", "timestamp": "TS"}}),
            ("POST", "https://pan.baidu.com/api/sharedownload"):
                FakeResponse({"errno": 0, "list": [
                    {"dlink": "https://d.pcs.baidu.com/file?fid=892"},
                ]}),
        }
        p = self._make_provider(routes)
        link = p.resolve()
        self.assertEqual(link.url, "https://d.pcs.baidu.com/file?fid=892")
        # 缓存用上了：session 里有 BDCLND（cookie jar 可能是解码后的形式）
        bdclnd = p.session.cookies.get("BDCLND") or ""
        self.assertIn("CACHED", bdclnd)
        self.assertIn("RANDSK", urllib.parse.unquote(bdclnd))
        netdisk._SEKEY_CACHE.clear()

    def test_cache_key_is_stable_and_scoped(self):
        a = netdisk._cache_key("baidu", "s1", "c1")
        b = netdisk._cache_key("baidu", "s1", "c1")
        c = netdisk._cache_key("baidu", "s2", "c1")
        d = netdisk._cache_key("baidu", "s1", "c2")
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertNotEqual(a, d)

    def test_cache_expires(self):
        netdisk._SEKEY_CACHE.clear()
        key = netdisk._cache_key("baidu", "exp", "p")
        netdisk._SEKEY_CACHE[key] = (netdisk.time.time() - 1, "OLD")
        self.assertIsNone(netdisk._cache_get(key))
        netdisk._SEKEY_CACHE.clear()

    def test_errno105_reports_risk_control_not_wrong_code(self):
        """errno 105 = 百度风控限流，**不是**提取码错误 —— 提示语要说清楚。

        实测（2026-11-28）：同一 IP 短时间反复验证提取码会 105，
        连别的分享链接也会一起 105。
        """
        routes = {
            ("GET", "https://pan.baidu.com/share/init"): FakeResponse(text=""),
            ("POST", "https://pan.baidu.com/share/verify"):
                FakeResponse({"errno": 105, "show_msg": "链接出错"}),
        }
        p = self._make_provider(routes, code="e8ya")
        with self.assertRaises(netdisk.NetdiskError) as ctx:
            p.resolve()
        msg = str(ctx.exception)
        self.assertIn("风控", msg)
        self.assertIn("105", msg)

    def test_login_cookies_not_used_during_share_parsing(self):
        """关键：分享页解析阶段**不能**带 BDUSS（会被百度风控）。"""
        cred = "BAIDUID=abc; BDUSS=secret; STOKEN=st; PSTM=1"
        share = netdisk.identify("https://pan.baidu.com/s/13fTBd5tvk-6a7TdxsTaS_w")
        p = netdisk.BaiduProvider(share, cookies=cred)
        # 解析阶段：session 里只有游客 cookie
        self.assertIsNone(p.session.cookies.get("BDUSS"))
        self.assertIsNone(p.session.cookies.get("STOKEN"))
        self.assertEqual(p.session.cookies.get("BAIDUID"), "abc")
        # 注入登录态后才有
        p._enable_login_cookies()
        self.assertEqual(p.session.cookies.get("BDUSS"), "secret")
        self.assertEqual(p.session.cookies.get("STOKEN"), "st")
        # 摘掉后恢复游客态
        p._disable_login_cookies()
        self.assertIsNone(p.session.cookies.get("BDUSS"))
        self.assertEqual(p.session.cookies.get("BAIDUID"), "abc")

    def test_dlink_request_has_login_cookies(self):
        """取直链时必须带 BDUSS（否则拿不到 dlink）。"""
        routes = {
            ("GET", "https://pan.baidu.com/share/init"): FakeResponse(text=""),
            ("POST", "https://pan.baidu.com/share/verify"):
                FakeResponse({"errno": 0, "randsk": "R"}),
            ("GET", "https://pan.baidu.com/s/"):
                FakeResponse(text='var d={shareid:"123",uk:"456"};'),
            ("GET", "https://pan.baidu.com/share/list"):
                FakeResponse({"errno": 0, "list": [
                    {"fs_id": "1", "server_filename": "x.bin", "size": "1",
                     "isdir": "0"},
                ]}),
            ("GET", "https://pan.baidu.com/share/tplconfig"):
                FakeResponse({"data": {"sign": "SIG", "timestamp": "TS"}}),
            ("POST", "https://pan.baidu.com/api/sharedownload"):
                FakeResponse({"errno": 0, "list": [
                    {"dlink": "https://d.pcs.baidu.com/file?fid=892"},
                ]}),
        }
        p = self._make_provider(routes)
        p.user_cookies = "BAIDUID=abc; BDUSS=secret"
        p._apply_cookies(p.user_cookies)
        p.session = FakeSession(routes)
        link = p.resolve()
        self.assertEqual(link.url, "https://d.pcs.baidu.com/file?fid=892")
        # 拿到直链时 cookie 里必须带 BDUSS
        self.assertIn("BDUSS=secret", link.cookies)

    def test_missing_sign_gives_login_hint(self):
        routes = {
            ("GET", "https://pan.baidu.com/share/init"): FakeResponse(text=""),
            ("POST", "https://pan.baidu.com/share/verify"):
                FakeResponse({"errno": 0, "randsk": "R"}),
            ("GET", "https://pan.baidu.com/s/"):
                FakeResponse(text='var d={shareid:"123",uk:"456"};'),
            ("GET", "https://pan.baidu.com/share/list"):
                FakeResponse({"errno": 0, "list": [
                    {"fs_id": "1", "server_filename": "x.bin", "size": "1", "isdir": "0"},
                ]}),
            ("GET", "https://pan.baidu.com/share/tplconfig"):
                FakeResponse({"data": {}}),
        }
        p = self._make_provider(routes)
        with self.assertRaises(netdisk.NetdiskError) as ctx:
            p.resolve()
        self.assertIn("登录态", str(ctx.exception))

    def test_need_verify_errno(self):
        routes = {
            ("GET", "https://pan.baidu.com/share/init"): FakeResponse(text=""),
            ("POST", "https://pan.baidu.com/share/verify"):
                FakeResponse({"errno": 0, "randsk": "R"}),
            ("GET", "https://pan.baidu.com/s/"):
                FakeResponse(text='var d={shareid:"123",uk:"456"};'),
            ("GET", "https://pan.baidu.com/share/list"):
                FakeResponse({"errno": 9019, "err_msg": "need verify"}),
        }
        p = self._make_provider(routes)
        with self.assertRaises(netdisk.NetdiskError) as ctx:
            p.resolve()
        self.assertIn("提取码", str(ctx.exception))

    def test_broken_gzip_is_retried(self):
        """百度分享页会返回损坏的 gzip → 要能自动重试（历史 bug）。

        现象：ContentDecodingError: Received response with content-encoding:
        gzip, but failed to decode it。
        """
        import requests as _rq

        class BrokenGzipSession(FakeSession):
            def __init__(self, routes):
                super().__init__(routes)
                self.first_get = True

            def get(self, url, **kw):
                if url.startswith("https://pan.baidu.com/s/"):
                    if self.first_get:
                        self.first_get = False
                        raise _rq.exceptions.ContentDecodingError(
                            "Received response with content-encoding: gzip, "
                            "but failed to decode it.")
                return super().get(url, **kw)

        routes = {
            ("GET", "https://pan.baidu.com/share/init"): FakeResponse(text=""),
            ("POST", "https://pan.baidu.com/share/verify"):
                FakeResponse({"errno": 0, "randsk": "R"}),
            ("GET", "https://pan.baidu.com/s/"):
                FakeResponse(text='var d={shareid:"123",uk:"456"};'),
        }
        p = self._make_provider(routes)
        p.session = BrokenGzipSession(routes)
        # _get_share_meta 应该能自动重试成功
        sid, uk = p._get_share_meta("1abc")
        self.assertEqual(sid, "123")

    def test_share_uk_not_plain_uk(self):
        """分享页里 uk 的键名是 share_uk；"uk":0 是噪声不能命中（历史 bug）。"""
        html = ('{"shareid":43918205578,"share_uk":"211772140","uk":0,'
                '"file_list":[1]}')
        routes = {
            ("GET", "https://pan.baidu.com/s/"): FakeResponse(text=html),
        }
        p = self._make_provider(routes)
        sid, uk = p._get_share_meta("1abc")
        self.assertEqual(sid, "43918205578")
        self.assertEqual(uk, "211772140")   # 不是噪声里的 0


# --------------------------------------------------------------------------
# 迅雷 / 蓝奏
# --------------------------------------------------------------------------
class TestOtherProviders(unittest.TestCase):
    def test_xunlei_thunder_direct(self):
        import base64
        payload = base64.urlsafe_b64encode(
            b"thunderlink=http://file.com/a.txt").decode()
        p = netdisk.XunleiProvider(netdisk.identify(f"thunder://{payload}"))
        p.session = FakeSession()
        link = p.resolve()
        self.assertEqual(link.url, "http://file.com/a.txt")

    def test_xunlei_web_needs_token(self):
        p = netdisk.XunleiProvider(netdisk.identify("https://pan.xunlei.com/s/abc"))
        with self.assertRaises(netdisk.NetdiskError) as ctx:
            p.resolve()
        self.assertIn("refresh_token", str(ctx.exception))

    def test_lanzou_redirect(self):
        p = netdisk.LanzouProvider(netdisk.identify("https://wwa.lanzoux.com/i1abc"))
        p.session = FakeSession({
            ("GET", "https://wwa.lanzoux.com/i1abc"):
                FakeResponse(text="", url="https://cdn.lanzou.com/real.mp4"),
        })
        link = p.resolve()
        self.assertEqual(link.url, "https://cdn.lanzou.com/real.mp4")
        self.assertEqual(link.referer, "https://wwa.lanzoux.com/i1abc")


# --------------------------------------------------------------------------
# Provider 注册表
# --------------------------------------------------------------------------
class TestRegistry(unittest.TestCase):
    def test_all_providers_registered(self):
        samples = {
            "baidu": "https://pan.baidu.com/s/1abcdefg",
            "aliyun": "https://www.alipan.com/s/abcdefg",
            "quark": "https://pan.quark.cn/s/abcdefg",
            "uc": "https://drive.uc.cn/s/abcdefg",
            "xunlei": "https://pan.xunlei.com/s/abcdefg",
            "lanzou": "https://wwa.lanzoux.com/i1abcdefg",
        }
        for name, url in samples.items():
            self.assertIn(name, netdisk.PROVIDERS)
            p = netdisk.get_provider(netdisk.identify(url))
            self.assertEqual(p.name, name)

    def test_unknown_provider_raises(self):
        with self.assertRaises(netdisk.NetdiskError):
            netdisk.get_provider(netdisk.identify("https://example.com/a"))

    def test_resolve_rejects_non_netdisk(self):
        with self.assertRaises(netdisk.NetdiskError):
            netdisk.resolve("https://example.com/file.zip")

    def test_resolve_all_flattens(self):
        routes = {
            ("POST", "https://drive-pc.quark.cn/1/clouddrive/share/sharepage/token"):
                FakeResponse({"status": 200, "code": 0, "data": {"stoken": "ST"}}),
            ("GET", "https://drive-pc.quark.cn/1/clouddrive/share/sharepage/detail"):
                FakeResponse({"status": 200, "code": 0, "data": {"list": [
                    {"fid": "F1", "file_name": "a.mp4", "size": 1, "share_fid_token": "T", "file_type": 1},
                    {"fid": "F2", "file_name": "b.mp4", "size": 2, "share_fid_token": "T", "file_type": 1},
                ]}}),
            ("POST", "https://drive-pc.quark.cn/1/clouddrive/file/download"):
                FakeResponse({"status": 200, "code": 0, "data": [
                    {"fid": "F1", "file_name": "a.mp4", "size": 1, "download_url": "u1"},
                    {"fid": "F2", "file_name": "b.mp4", "size": 2, "download_url": "u2"},
                ]}),
        }
        p = netdisk.QuarkProvider(netdisk.identify("https://pan.quark.cn/s/abc"))
        p.session = FakeSession(routes)
        link = p.resolve()
        self.assertEqual(len([link] + link.files), 2)


# --------------------------------------------------------------------------
# 设置与任务模型
# --------------------------------------------------------------------------
class TestSettingsAndTask(unittest.TestCase):
    def test_netdisk_cookie_lookup(self):
        s = AppSettings()
        s.netdisk_cookies = (
            "# 注释行\n"
            "baidu=BDUSS=abc; STOKEN=def\n"
            "quark=__puus=xyz\n"
        )
        self.assertEqual(s.netdisk_cookie_for("baidu"), "BDUSS=abc; STOKEN=def")
        self.assertEqual(s.netdisk_cookie_for("quark"), "__puus=xyz")
        self.assertEqual(s.netdisk_cookie_for("uc"), "")
        self.assertEqual(s.netdisk_cookie_for("BAIDU"), "BDUSS=abc; STOKEN=def")

    def test_netdisk_cookie_empty(self):
        s = AppSettings()
        self.assertEqual(s.netdisk_cookie_for("baidu"), "")

    def test_task_roundtrip(self):
        t = DownloadTask(url="https://pan.baidu.com/s/1abc", netdisk="baidu",
                         share_code="8888", share_url="https://pan.baidu.com/s/1abc?pwd=8888")
        data = t.to_dict()
        t2 = DownloadTask.from_dict(data)
        self.assertEqual(t2.netdisk, "baidu")
        self.assertEqual(t2.share_code, "8888")
        self.assertEqual(t2.share_url, "https://pan.baidu.com/s/1abc?pwd=8888")

    def test_settings_roundtrip(self):
        s = AppSettings()
        s.netdisk_cookies = "baidu=BDUSS=1"
        s.netdisk_timeout = 45
        s2 = AppSettings.from_dict(s.to_dict())
        self.assertEqual(s2.netdisk_cookies, "baidu=BDUSS=1")
        self.assertEqual(s2.netdisk_timeout, 45)

    def test_timeout_clamped(self):
        s = AppSettings()
        s.netdisk_timeout = 9999
        s.clamp()
        self.assertLessEqual(s.netdisk_timeout, 120)


if __name__ == "__main__":
    unittest.main()
