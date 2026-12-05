"""浏览器 Cookie 导入工具的单元测试。

运行: python -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import netdisk_cookies as nc  # noqa: E402


class TestParseCookieText(unittest.TestCase):
    def test_standard(self):
        c = nc.parse_cookie_text("a=1; b=2; c=3")
        self.assertEqual(c, {"a": "1", "b": "2", "c": "3"})

    def test_multiline(self):
        c = nc.parse_cookie_text("a=1\nb=2\n")
        self.assertEqual(c, {"a": "1", "b": "2"})

    def test_json(self):
        c = nc.parse_cookie_text('{"a": "1", "b": "2"}')
        self.assertEqual(c, {"a": "1", "b": "2"})

    def test_curl_command(self):
        text = ('curl "https://x.com" -H "Cookie: a=1; b=2" '
                '-H "User-Agent: Mozilla"')
        c = nc.parse_cookie_text(text)
        self.assertEqual(c.get("a"), "1")
        self.assertEqual(c.get("b"), "2")
        self.assertNotIn("User-Agent", c)

    def test_quoted_values(self):
        c = nc.parse_cookie_text('"a"="1"; "b"="2"')
        self.assertEqual(c, {"a": "1", "b": "2"})

    def test_empty(self):
        self.assertEqual(nc.parse_cookie_text(""), {})
        self.assertEqual(nc.parse_cookie_text("   "), {})

    def test_garbage_ignored(self):
        c = nc.parse_cookie_text("noequals; a=1; =bad")
        self.assertEqual(c, {"a": "1"})

    def test_value_contains_equals(self):
        c = nc.parse_cookie_text("a=b=c")
        self.assertEqual(c, {"a": "b=c"})


class TestDetectProvider(unittest.TestCase):
    def test_by_domain(self):
        self.assertEqual(nc.detect_provider("https://pan.quark.cn/s/x"), "quark")
        self.assertEqual(nc.detect_provider("https://pan.baidu.com/s/x"), "baidu")
        self.assertEqual(nc.detect_provider("https://www.alipan.com/s/x"), "aliyun")
        self.assertEqual(nc.detect_provider("https://www.123pan.com/s/x"), "123pan")

    def test_unknown(self):
        self.assertEqual(nc.detect_provider("hello world"), "")


class TestImportCookies(unittest.TestCase):
    def test_quark_with_pus(self):
        text = ("https://pan.quark.cn/ __pus=REALPUS; __puus=GUEST; "
                "__kps=KP; b-user-id=UID")
        res = nc.import_cookies(text)
        self.assertIn("quark", res)
        self.assertIn("__pus=REALPUS", res["quark"])

    def test_quark_guest_only_detected_as_quark(self):
        """只有 __puus（游客）也要能认出是夸克，但诊断要提示缺 __pus。"""
        text = "__puus=GUEST; __kps=KP; b-user-id=UID; ctoken=CT"
        res = nc.import_cookies(text)
        self.assertIn("quark", res)
        diag = nc.diagnose("quark", nc.parse_cookie_text(text))
        self.assertIn("__pus", diag)
        self.assertIn("HttpOnly", diag)

    def test_baidu(self):
        text = "BDUSS=xxx; STOKEN=yyy; BAIDUID=zzz"
        res = nc.import_cookies(text)
        self.assertIn("baidu", res)
        self.assertIn("BDUSS=xxx", res["baidu"])

    def test_format_for_settings(self):
        res = nc.import_cookies("BDUSS=xxx")
        text = nc.format_for_settings(res)
        self.assertTrue(text.startswith("baidu="))

    def test_empty_returns_empty(self):
        self.assertEqual(nc.import_cookies(""), {})


class TestDiagnose(unittest.TestCase):
    def test_has_login_ok(self):
        cookies = nc.parse_cookie_text("__pus=REAL")
        self.assertIn("✅", nc.diagnose("quark", cookies))

    def test_missing_key(self):
        cookies = nc.parse_cookie_text("__puus=GUEST")
        diag = nc.diagnose("quark", cookies)
        self.assertIn("__pus", diag)
        self.assertIn("Application", diag)

    def test_empty(self):
        self.assertIn("没解析出", nc.diagnose("quark", {}))

    def test_baidu_missing(self):
        diag = nc.diagnose("baidu", nc.parse_cookie_text("BAIDUID=1"))
        self.assertIn("BDUSS", diag)


class TestLoginState(unittest.TestCase):
    def test_has_login_state(self):
        self.assertTrue(nc.has_login_state("quark", {"__pus": "x"}))
        self.assertFalse(nc.has_login_state("quark", {"__puus": "x"}))
        self.assertTrue(nc.has_login_state("baidu", {"BDUSS": "x"}))
        self.assertFalse(nc.has_login_state("baidu", {"BAIDUID": "x"}))
        self.assertFalse(nc.has_login_state("", {}))


if __name__ == "__main__":
    unittest.main()
