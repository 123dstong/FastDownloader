"""浏览器登录窗口（CDP）单元测试。

只测纯逻辑部分（不真的启动浏览器、不真的联网）：
  * WebSocket 帧编码
  * cookie 收集与筛选
  * 浏览器查找
"""
import base64
import json
import os
import shutil
import struct
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import login_window as lw  # noqa: E402


class TestWebSocketFrames(unittest.TestCase):
    """WebSocket 客户端的收发帧实现。"""

    def _make_server(self):
        """起一个假 WebSocket 服务端，回显文本。"""
        import socket
        import threading

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        received = []

        def serve():
            conn, _ = srv.accept()
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                data += chunk
            # 握手
            conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\n"
                         b"Upgrade: websocket\r\n"
                         b"Connection: Upgrade\r\n\r\n")
            # 收一帧（客户端发的是掩码帧）
            hdr = conn.recv(2)
            b1 = hdr[1]
            length = b1 & 0x7F
            masked = bool(b1 & 0x80)
            if length == 126:
                length = struct.unpack(">H", conn.recv(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", conn.recv(8))[0]
            mask = conn.recv(4) if masked else b""
            payload = conn.recv(length) if length else b""
            if masked:
                payload = bytes(b ^ mask[i % 4]
                                for i, b in enumerate(payload))
            received.append(payload.decode())

            # 回一帧（不掩码，服务端 → 客户端不加掩码）
            body = json.dumps({"echo": received[-1]}).encode()
            out = bytearray([0x81])
            n = len(body)
            if n < 126:
                out.append(n)
            else:
                out.append(126)
                out += struct.pack(">H", n)
            out += body
            conn.sendall(bytes(out))
            time.sleep(0.2)
            conn.close()

        t = threading.Thread(target=serve, daemon=True)
        t.start()
        return srv, port, received

    def test_send_and_recv(self):
        import time
        srv, port, received = self._make_server()
        try:
            ws = lw.WebSocket(f"ws://127.0.0.1:{port}/devtools/page/X")
            ws.send("hello")
            msg = json.loads(ws.recv())
            self.assertEqual(received[0], "hello")
            self.assertEqual(msg["echo"], "hello")
            ws.close()
        finally:
            srv.close()

    def test_large_message_uses_extended_length(self):
        """>125 字节要走 126 扩展长度。"""
        import threading
        import socket

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        def serve():
            conn, _ = srv.accept()
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                data += chunk
            conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\n\r\n")
            # 发一个 300 字节的文本帧
            body = b"x" * 300
            out = bytearray([0x81, 126]) + struct.pack(">H", 300) + body
            conn.sendall(bytes(out))
            time.sleep(0.2)
            conn.close()

        threading.Thread(target=serve, daemon=True).start()
        try:
            ws = lw.WebSocket(f"ws://127.0.0.1:{port}/x")
            got = ws.recv()
            self.assertEqual(len(got), 300)
            ws.close()
        finally:
            srv.close()

    def test_rejects_non_ws_url(self):
        with self.assertRaises(ValueError):
            lw.WebSocket("http://127.0.0.1:1/x")


class TestCollect(unittest.TestCase):
    """从 CDP cookie 列表里筛网盘相关 cookie。"""

    def test_filters_by_domain(self):
        cookies = [
            {"domain": ".baidu.com", "name": "BDUSS", "value": "real"},
            {"domain": "pan.baidu.com", "name": "STOKEN", "value": "st"},
            {"domain": ".google.com", "name": "SID", "value": "x"},
            {"domain": ".uc.cn", "name": "__pus", "value": "u"},
        ]
        text, names = lw._collect(cookies, ("baidu.com",), ("BDUSS", "STOKEN"))
        self.assertIn("BDUSS=real", text)
        self.assertIn("STOKEN=st", text)
        self.assertNotIn("SID", text)
        self.assertEqual(names[0], "BDUSS")       # 关键 cookie 排前面

    def test_important_keys_first(self):
        cookies = [
            {"domain": ".quark.cn", "name": "x", "value": "1"},
            {"domain": ".quark.cn", "name": "__pus", "value": "p"},
        ]
        text, names = lw._collect(cookies, ("quark.cn",), ("__pus",))
        self.assertEqual(names[0], "__pus")
        self.assertTrue(text.startswith("__pus=p"))

    def test_empty_values_skipped(self):
        cookies = [{"domain": ".baidu.com", "name": "BDUSS", "value": ""}]
        text, names = lw._collect(cookies, ("baidu.com",), ("BDUSS",))
        self.assertEqual(names, [])

    def test_subdomain_matched(self):
        cookies = [{"domain": "pcsdata.baidu.com", "name": "BDUSS",
                    "value": "v"}]
        text, _ = lw._collect(cookies, ("baidu.com",), ("BDUSS",))
        self.assertIn("BDUSS=v", text)


class TestSites(unittest.TestCase):
    def test_all_sites_have_required_fields(self):
        for prov, info in lw.SITES.items():
            self.assertIn("label", info, prov)
            self.assertIn("login", info, prov)
            self.assertIn("keys", info, prov)
            self.assertIn("domains", info, prov)
            self.assertTrue(str(info["login"]).startswith("https://"), prov)

    def test_baidu_has_bduss(self):
        self.assertIn("BDUSS", lw.SITES["baidu"]["keys"])

    def test_quark_has_pus(self):
        self.assertIn("__pus", lw.SITES["quark"]["keys"])


class TestBrowserSession(unittest.TestCase):
    """BrowserSession（登录 → 分享页 → 点下载 → 抓直链）。"""

    def test_cookie_string(self):
        s = lw.BrowserSession("baidu")
        s.cookies = {"BDUSS": "v1", "STOKEN": "v2", "EMPTY": ""}
        out = s.cookie_string()
        self.assertIn("BDUSS=v1", out)
        self.assertIn("STOKEN=v2", out)
        self.assertNotIn("EMPTY", out)

    def test_close_is_safe_when_not_started(self):
        s = lw.BrowserSession("baidu")
        s.close()                      # 不应抛异常
        s.close()

    def test_start_without_browser_returns_false(self):
        saved = lw.find_browser
        lw.find_browser = lambda: None
        try:
            s = lw.BrowserSession("baidu")
            self.assertFalse(s.start())
            s.close()
        finally:
            lw.find_browser = saved

    def test_status_callback_errors_are_swallowed(self):
        def bad(_msg):
            raise RuntimeError("boom")
        s = lw.BrowserSession("baidu", on_status=bad)
        s.status("x")                  # 不应抛

    def test_click_js_has_no_percent_format_bug(self):
        """JS 里有 % 字符 —— 用 % 格式化会炸（回归测试）。"""
        calls = []

        class FakeCDP:
            def eval(self, expr):
                calls.append(expr)
                return ""

        s = lw.BrowserSession("baidu")
        s.cdp = FakeCDP()
        s.click_download_in_row("100%.zip")
        s.click_toolbar_download()
        self.assertEqual(len(calls), 2)
        for js in calls:
            # 不能有裸的 %s / %d 之类占位符残留
            self.assertNotIn("%s", js)
            self.assertNotIn("%d", js)
        # 文件名要正确注入
        self.assertIn("100%.zip", calls[0])

    def test_wait_file_row_uses_known_selector(self):
        """选择器要用实测的百度 v20 类名。"""
        calls = []

        class FakeCDP:
            def eval(self, expr):
                calls.append(expr)
                return "1"

        s = lw.BrowserSession("baidu")
        s.cdp = FakeCDP()
        self.assertTrue(s.wait_file_row("Typora.zip", timeout=2))
        self.assertIn("wp-s-pan-list__file-name", calls[0])

    def test_wait_file_row_returns_false_on_timeout(self):
        class FakeCDP:
            def eval(self, expr):
                return "0"

        s = lw.BrowserSession("baidu")
        s.cdp = FakeCDP()
        self.assertFalse(s.wait_file_row("nope.zip", timeout=1.2))

    def test_install_response_hook(self):
        calls = []

        class FakeCDP:
            def eval(self, expr):
                calls.append(expr)
                return "hooked"

        s = lw.BrowserSession("baidu")
        s.cdp = FakeCDP()
        self.assertTrue(s.install_response_hook())
        self.assertIn("__captured", calls[0])

    def test_captured_responses_parses(self):
        class FakeCDP:
            def eval(self, expr):
                return ('[{"u":"https://x/api/a","b":"{\\"dlink\\":\\"D\\"}"}]')

        s = lw.BrowserSession("baidu")
        s.cdp = FakeCDP()
        got = s.captured_responses()
        self.assertEqual(len(got), 1)
        self.assertIn("dlink", got[0][1])

    def test_captured_responses_handles_bad_json(self):
        class FakeCDP:
            def eval(self, expr):
                return "not json"

        s = lw.BrowserSession("baidu")
        s.cdp = FakeCDP()
        self.assertEqual(s.captured_responses(), [])

    def test_save_credentials(self):
        import json
        import os
        import tempfile

        tmp = tempfile.mkdtemp(prefix="fd_save_")
        old = os.environ.get("APPDATA")
        os.environ["APPDATA"] = tmp
        try:
            s = lw.BrowserSession("baidu")
            s.cookies = {"BDUSS": "v1", "STOKEN": "v2"}
            p = s.save_credentials("baidu", "https://d.pcs.baidu.com/x")
            data = json.loads(Path(p).read_text(encoding="utf-8"))
            self.assertIn("BDUSS=v1", data["baidu"])
            self.assertIn("baidu:dlink", data)
        finally:
            if old is None:
                os.environ.pop("APPDATA", None)
            else:
                os.environ["APPDATA"] = old
            shutil.rmtree(tmp, ignore_errors=True)

    def test_goto_root_files_clicks_my_files(self):
        calls = []

        class FakeCDP:
            def eval(self, expr):
                calls.append(expr)
                return "我的文件"

        s = lw.BrowserSession("baidu")
        s.cdp = FakeCDP()
        self.assertTrue(s.goto_root_files())
        self.assertIn("我的文件", calls[0])

    def test_search_file_injects_name(self):
        calls = []

        class FakeCDP:
            def eval(self, expr):
                calls.append(expr)
                return "searched:Typora.zip"

        s = lw.BrowserSession("baidu")
        s.cdp = FakeCDP()
        self.assertTrue(s.search_file("Typora.zip"))
        self.assertIn("Typora.zip", calls[0])
        self.assertNotIn("%s", calls[0])

    def test_click_selector_js_no_percent_bug(self):
        calls = []

        class FakeCDP:
            def call(self, method, params=None, timeout=25):
                calls.append(params)
                return {"result": {"value": True}}

        cdp = lw.CDP.__new__(lw.CDP)
        cdp.call = FakeCDP().call
        self.assertTrue(cdp.click("a[href*='download']"))
        self.assertNotIn("%s", calls[0]["expression"])

    def test_eval_awaits_promise(self):
        """Promise 表达式必须带 awaitPromise，否则 Runtime.evaluate 返回 {}。"""
        calls = []

        class FakeCDP:
            def call(self, method, params=None, timeout=25):
                calls.append(params)
                return {"result": {"value": "OK:xyz"}}

        cdp = lw.CDP.__new__(lw.CDP)
        cdp.call = FakeCDP().call
        r = cdp.eval("fetch('/x').then(function(r){return r.text();})")
        self.assertEqual(r, "OK:xyz")
        self.assertTrue(calls[0]["awaitPromise"])

    def test_eval_awaits_new_promise(self):
        """`new Promise(...)` / `$.ajax` 也要 await。"""
        calls = []

        class FakeCDP:
            def call(self, method, params=None, timeout=25):
                calls.append(params)
                return {"result": {"value": "OK"}}

        cdp = lw.CDP.__new__(lw.CDP)
        cdp.call = FakeCDP().call
        cdp.eval("new Promise(function(resolve){resolve(1);})")
        self.assertTrue(calls[0]["awaitPromise"])
        cdp.eval("$.ajax({url:'/x'})")
        self.assertTrue(calls[1]["awaitPromise"])

    def test_eval_sync_no_await(self):
        calls = []

        class FakeCDP:
            def call(self, method, params=None, timeout=25):
                calls.append(params)
                return {"result": {"value": 42}}

        cdp = lw.CDP.__new__(lw.CDP)
        cdp.call = FakeCDP().call
        self.assertEqual(cdp.eval("1+41"), 42)
        self.assertFalse(calls[0]["awaitPromise"])


class TestDownloadResult(unittest.TestCase):
    def test_defaults(self):
        r = lw.BrowserDownloadResult()
        self.assertFalse(r.ok)
        self.assertEqual(r.dlink, "")


class TestBrowserFind(unittest.TestCase):
    def test_find_browser_returns_none_or_tuple(self):
        r = lw.find_browser()
        self.assertTrue(r is None or (isinstance(r[0], str)
                                      and Path(r[1]).exists()))

    def test_free_port(self):
        p = lw._free_port()
        self.assertTrue(0 < p < 65536)

    def test_unknown_provider(self):
        res = lw.login_in_browser("nonexistent_provider", timeout=1)
        self.assertFalse(res.ok)
        self.assertIn("不支持", res.message)


class TestLoginResult(unittest.TestCase):
    def test_defaults(self):
        r = lw.LoginResult(provider="baidu")
        self.assertFalse(r.ok)
        self.assertEqual(r.cookies, "")
        self.assertEqual(r.cookie_names, [])


if __name__ == "__main__":
    unittest.main()
