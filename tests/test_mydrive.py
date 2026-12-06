"""「我的网盘」模块单元测试（mydrive.py / mydrive_window.py）。

不联网：用假的 session 验证参数拼装与响应解析。
"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import mydrive  # noqa: E402


class FakeResponse:
    def __init__(self, status=200, headers=None, json_data=None, text=""):
        self.status_code = status
        self.headers = headers or {}
        self._json = json_data
        self.text = text

    def json(self):
        if self._json is None:
            raise ValueError("not json")
        return self._json


class FakeSession:
    def __init__(self, responses=None):
        self.headers = {}
        self.cookies = _FakeCookies()
        self.responses = responses or {}
        self.calls = []

    def _match(self, url):
        for key, resp in self.responses.items():
            if key in url:
                return resp
        return None

    def get(self, url, **kw):
        self.calls.append(("GET", url, kw))
        return self._match(url) or FakeResponse(404, text="not found")

    def post(self, url, **kw):
        self.calls.append(("POST", url, kw))
        return self._match(url) or FakeResponse(404, text="not found")


class _FakeCookies:
    def __init__(self):
        self._d = {}

    def set(self, k, v, domain=None, path=None):
        self._d[k] = v

    def get(self, k, default=None):
        return self._d.get(k, default)

    def get_dict(self):
        return dict(self._d)


def _mk(responses=None):
    md = mydrive.MyDrive("baidu", "BDUSS=x; STOKEN=y; BAIDUID=z")
    md.session = FakeSession(responses)
    md.session.headers = {"User-Agent": "netdisk-test"}
    return md


class TestHumanSize(unittest.TestCase):
    def test_units(self):
        self.assertEqual(mydrive.human_size_netdisk(0), "0 B")
        self.assertEqual(mydrive.human_size_netdisk(512), "512 B")
        self.assertEqual(mydrive.human_size_netdisk(1024), "1.0 KB")
        self.assertEqual(mydrive.human_size_netdisk(1024 * 1024), "1.0 MB")
        self.assertEqual(mydrive.human_size_netdisk(1024 ** 3), "1.0 GB")


class TestDriveFile(unittest.TestCase):
    def test_label(self):
        f = mydrive.DriveFile("baidu", "1", "a.zip", 1024)
        self.assertIn("a.zip", f.label())
        self.assertIn("KB", f.label())


class TestBaiduList(unittest.TestCase):
    def test_list_files(self):
        md = _mk({"api/list": FakeResponse(json_data={
            "errno": 0,
            "list": [
                {"fs_id": "1", "server_filename": "d", "isdir": "1", "size": 0},
                {"fs_id": "2", "server_filename": "f.zip", "isdir": "0",
                 "size": 100, "path": "/f.zip"},
            ]})})
        files = md.list_files()
        self.assertEqual(len(files), 2)
        self.assertTrue(files[0].is_dir)
        self.assertFalse(files[1].is_dir)
        self.assertEqual(files[1].path, "/f.zip")

    def test_list_no_credentials_returns_empty(self):
        md = mydrive.MyDrive("baidu", "")
        self.assertEqual(md.list_files(), [])

    def test_errno_nonzero_stops(self):
        md = _mk({"api/list": FakeResponse(json_data={"errno": -6})})
        self.assertEqual(md.list_files(), [])


class TestBaiduLink(unittest.TestCase):
    def test_rest_link_parses_location(self):
        loc = ("https://qdall01.baidupcs.com/file/abc?bkt=x&fid=1"
               "&sta_dx=100&sta_cs=1&expires=8h&sign=s")
        md = _mk({"pcs.baidu.com/rest": FakeResponse(status=302,
                                                    headers={"Location": loc})})
        f = mydrive.DriveFile("baidu", "1038187981132723", "Typora.zip",
                              120062136, path="/Typora.zip")
        link = md.get_link(f)
        self.assertIsNotNone(link)
        self.assertEqual(link["url"], loc)
        self.assertEqual(link["filename"], "Typora.zip")
        self.assertEqual(link["size"], 120062136)
        self.assertTrue(link["accelerated"])       # sta_cs=1
        self.assertEqual(link["expires"], 8 * 3600)
        self.assertGreater(link["quota"], 0)

    def test_rest_link_without_accelerated(self):
        loc = ("https://qdall01.baidupcs.com/file/abc?sta_cs=0&sign=s")
        md = _mk({"pcs.baidu.com/rest": FakeResponse(status=302,
                                                    headers={"Location": loc})})
        f = mydrive.DriveFile("baidu", "1", "x", 10, path="/x")
        link = md.get_link(f)
        self.assertIsNotNone(link)
        self.assertFalse(link["accelerated"])

    def test_no_location_returns_none(self):
        md = _mk({"pcs.baidu.com/rest": FakeResponse(status=400)})
        f = mydrive.DriveFile("baidu", "1", "x", 10, path="/x")
        self.assertIsNone(md.get_link(f))

    def test_url_uses_encoded_path_and_app_id(self):
        loc = "https://qdall01.baidupcs.com/file/x?sta_cs=0"
        md = _mk({"pcs.baidu.com/rest": FakeResponse(status=302,
                                                    headers={"Location": loc})})
        f = mydrive.DriveFile("baidu", "1", "a b.zip", 10, path="/a b.zip")
        md.get_link(f)
        url = md.session.calls[0][1]
        self.assertIn("app_id=498065", url)
        self.assertIn("method=download", url)
        # 空格必须编码（斜杠保留）
        self.assertIn("/a%20b.zip", url)
        self.assertNotIn(" ", url)


class TestAliyun(unittest.TestCase):
    def test_list_uses_bearer(self):
        md = mydrive.MyDrive("aliyun", "refresh_token=rt")
        md.session = FakeSession({"myfile/list": FakeResponse(json_data={
            "items": [{"file_id": "f1", "name": "x.zip", "size": 5,
                       "type": "file"}]})})
        md.session.headers = {"User-Agent": "ua"}
        # 直接给 access_token，避免联网换 token
        md.cookies = "access_token=AT"
        files = md.list_files()
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].name, "x.zip")

    def test_link_uses_download_url(self):
        md = mydrive.MyDrive("aliyun", "access_token=AT")
        md.session = FakeSession({"get_download_url": FakeResponse(json_data={
            "download_url": "https://cdn.aliyundrive.com/x"})})
        md.session.headers = {"User-Agent": "ua"}
        f = mydrive.DriveFile("aliyun", "f1", "x.zip", 10)
        link = md.get_link(f)
        self.assertIsNotNone(link)
        self.assertEqual(link["url"], "https://cdn.aliyundrive.com/x")
        self.assertIn("Authorization", link["headers"])


class TestQuark123(unittest.TestCase):
    def test_quark_requires_pus(self):
        md = mydrive.MyDrive("quark", "")
        self.assertEqual(md.list_files(), [])
        self.assertIsNone(md.get_link(mydrive.DriveFile("quark", "f", "x")))

    def test_123pan_requires_authorization(self):
        md = mydrive.MyDrive("123pan", "")
        self.assertEqual(md.list_files(), [])
        self.assertIsNone(md.get_link(mydrive.DriveFile("123pan", "f", "x")))


class TestUserAgent(unittest.TestCase):
    def test_baidu_uses_client_ua(self):
        md = mydrive.MyDrive("baidu", "BDUSS=x")
        self.assertIn("netdisk", md.session.headers["User-Agent"])

    def test_others_use_browser_ua(self):
        md = mydrive.MyDrive("aliyun", "access_token=x")
        self.assertIn("Mozilla", md.session.headers["User-Agent"])

    def test_identity_encoding_always(self):
        """百度返回损坏的 gzip，必须声明 identity。"""
        for p in ("baidu", "aliyun", "quark", "123pan"):
            md = mydrive.MyDrive(p, "BDUSS=x")
            self.assertEqual(md.session.headers["Accept-Encoding"], "identity")


class TestUnsupported(unittest.TestCase):
    def test_unknown_provider_raises(self):
        md = mydrive.MyDrive("mcloud", "BDUSS=x")
        with self.assertRaises(NotImplementedError):
            md.list_files()


class TestGuiLayout(unittest.TestCase):
    """界面布局回归测试 —— 按钮被挤出窗口的问题（用户实际遇到过）。"""

    @classmethod
    def setUpClass(cls):
        import tkinter as tk
        from downloader import Engine
        import gui
        # ⚠ 没有显示器（CI runner / 无 GUI 的服务器）就跳过 GUI 测试：
        #   tk.Tk() 会失败，且在非主线程被 GC 会报
        #   "RuntimeError: main thread is not in main loop"。
        try:
            cls.root = tk.Tk()
        except Exception as exc:
            raise unittest.SkipTest(f"无 GUI 环境，跳过：{exc}")
        cls.root.withdraw()
        cls.engine = Engine()
        cls.app = gui.MainWindow(cls.engine)
        cls.app.update_idletasks()
        cls.app.update()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.app.destroy()
            cls.root.destroy()
        except Exception:
            pass

    def test_toolbar_fits_in_window(self):
        """工具栏所有元素都要在窗口可视宽度内。"""
        win_w = self.app.winfo_width()
        self.assertGreater(win_w, 1000)
        bar = None
        for child in self.app.winfo_children():
            if child.winfo_class() == "Frame":
                for c in child.winfo_children():
                    if c.winfo_class() == "Frame":
                        bar = c
                        break
            if bar is not None:
                break
        self.assertIsNotNone(bar, "找不到工具栏")
        for w in bar.winfo_children():
            if w.winfo_class() in ("TButton", "Button", "Entry", "Label"):
                right = w.winfo_x() + w.winfo_width()
                self.assertLessEqual(
                    right, win_w,
                    f"工具栏元素被挤出窗口: {w} 右边距={right} 窗口宽={win_w}")

    def test_settings_window_wide_enough(self):
        """选项窗口要够宽 —— 网盘账号页签有一排按钮。"""
        import gui
        sd = gui.SettingsDialog(self.app, self.engine)
        sd.update_idletasks()
        sd.update()
        try:
            self.assertGreaterEqual(sd.winfo_width(), 680)
            for i in range(sd.tabs.index("end")):
                if "网盘账号" in str(sd.tabs.tab(i, "text")):
                    sd.tabs.select(i)
                    break
            sd.update_idletasks()
            sd.update()
            tab = sd.tabs.nametowidget(sd.tabs.select())
            sd_w = sd.winfo_width()
            found = []

            def walk(w):
                for c in w.winfo_children():
                    if c.winfo_class() in ("TButton", "Button"):
                        found.append((str(c.cget("text")),
                                      c.winfo_rootx() - sd.winfo_rootx()
                                      + c.winfo_width()))
                    walk(c)

            walk(tab)
            self.assertGreaterEqual(len(found), 4, "网盘账号页签按钮太少")
            for text, right in found:
                self.assertLessEqual(
                    right, sd_w,
                    f"选项窗口按钮被截断: {text} 右边距={right} 窗口宽={sd_w}")
        finally:
            sd.destroy()

    def test_mydrive_window_uses_getattr_fallback(self):
        """我的网盘窗口读凭证要用 getattr 兜底（旧 settings 会崩）。"""
        import mydrive_window
        src = Path(mydrive_window.__file__).read_text(encoding="utf-8")
        self.assertIn('getattr(self.engine.settings, "netdisk_cookies"',
                      src)


if __name__ == "__main__":
    unittest.main()
