"""browser_cookies 单测：浏览器 Cookie 自动读取。

不碰用户真实的 Cookie —— 全部用临时目录伪造「Local State + Cookies 库」，
其中 DPAPI 部分用真的 CryptProtectData 加密（Windows 本机可解），
AES-GCM 部分用真的 AESGCM 加密。这样跑的是完整解密链路，但值是我们自己造的。
"""
import base64
import ctypes
import json
import sqlite3
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# ⚠ ctypes.wintypes / DPAPI 是 **Windows 专有** —— Linux/macOS 上直接
#   import 就炸。整个模块在非 Windows 上跳过。
IS_WINDOWS = sys.platform.startswith("win")
if IS_WINDOWS:
    import ctypes.wintypes as wt
else:                                    # pragma: no cover
    wt = None

import browser_cookies as bc  # noqa: E402

if not IS_WINDOWS:
    raise unittest.SkipTest("浏览器 Cookie 自动读取是 Windows 专有功能")


# ---------------------------------------------------------------------------
# 工具：真实 DPAPI 加密（Encrypt 侧）
# ---------------------------------------------------------------------------
class _BLOB(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("lpData", ctypes.c_void_p)]


def _protect(data: bytes) -> bytes:
    """CryptProtectData —— 造出只有本机本用户能解开的数据。"""
    c = ctypes.windll.crypt32
    c.CryptProtectData.argtypes = [
        ctypes.POINTER(_BLOB), ctypes.c_wchar_p, ctypes.POINTER(_BLOB),
        ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(_BLOB)]
    c.CryptProtectData.restype = wt.BOOL
    buf = ctypes.create_string_buffer(data, len(data))
    bi = _BLOB(len(data), ctypes.cast(buf, ctypes.c_void_p))
    bo = _BLOB()
    if not c.CryptProtectData(ctypes.byref(bi), None, None, None, None, 1,
                              ctypes.byref(bo)):
        raise OSError(ctypes.GetLastError())
    try:
        return ctypes.string_at(bo.lpData, bo.cbData)
    finally:
        f = ctypes.windll.kernel32.LocalFree
        f.argtypes = [ctypes.c_void_p]
        f.restype = ctypes.c_void_p
        f(bo.lpData)


def _v10_encrypt(key: bytes, plaintext) -> bytes:
    """按 Chromium 的 v10 格式造一条加密 cookie（接受 str 或 bytes）。"""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    import os
    nonce = os.urandom(12)
    data = plaintext.encode("utf-8") if isinstance(plaintext, str) \
        else bytes(plaintext)
    blob = AESGCM(key).encrypt(nonce, data, None)
    return b"v10" + nonce + blob


def _make_browser(root: Path, key: bytes, cookies: dict,
                  abe: bool = False) -> tuple:
    """伪造一个 Chromium User Data，返回 (user_data, cookies_file)。"""
    ud = root / "User Data"
    (ud / "Default" / "Network").mkdir(parents=True)

    # Local State：密钥用真 DPAPI 包一层（浏览器本来就是这么存的）
    state = {"os_crypt": {"encrypted_key":
                          base64.b64encode(b"DPAPI" + _protect(key)).decode()}}
    if abe:
        state["os_crypt"]["app_bound_encrypted_key"] = base64.b64encode(
            _protect(b"fake-abe-key")).decode()
    (ud / "Local State").write_text(json.dumps(state), encoding="utf-8")

    db = ud / "Default" / "Network" / "Cookies"
    con = sqlite3.connect(str(db))
    con.execute(
        "CREATE TABLE cookies (host_key TEXT, name TEXT, encrypted_value "
        "BLOB, value TEXT)")
    for host, name, enc, plain in cookies:
        con.execute("INSERT INTO cookies VALUES (?,?,?,?)",
                    (host, name, enc, plain))
    con.commit()
    con.close()
    return ud, db


def _make_sogou(root: Path, key: bytes, cookies: dict) -> tuple:
    """伪造搜狗高速浏览器的用户数据，返回 (webkit_dir, cookies_file)。

    搜狗结构（实测）：
        %APPDATA%\\SogouExplorer\\Webkit\\Local State
        %APPDATA%\\SogouExplorer\\Webkit\\Default\\Cookies
    且 **Local State 里的 key 不做 SHA-256 派生**（DPAPI 解出即 AES key）。
    """
    wk = root / "SogouExplorer" / "Webkit"
    (wk / "Default").mkdir(parents=True)
    state = {"os_crypt": {"encrypted_key":
                          base64.b64encode(b"DPAPI" + _protect(key)).decode()}}
    (wk / "Local State").write_text(json.dumps(state), encoding="utf-8")

    db = wk / "Default" / "Cookies"
    con = sqlite3.connect(str(db))
    con.execute(
        "CREATE TABLE cookies (host_key TEXT, name TEXT, encrypted_value "
        "BLOB, value TEXT)")
    for host, name, enc, plain in cookies:
        con.execute("INSERT INTO cookies VALUES (?,?,?,?)",
                    (host, name, enc, plain))
    con.commit()
    con.close()
    return wk, db


class TmpBrowserCase(unittest.TestCase):
    """每个用例给一个临时目录。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="tbc_"))
        self._saved_candidates = bc._candidates
        self._saved_running = bc.browser_running
        self._saved_copy_db = bc._copy_db
        # 网盘客户端来源也要隔离（否则会读到本机真实的百度网盘客户端）
        self._saved_clients = bc.NETDISK_CLIENTS
        bc.NETDISK_CLIENTS = []

    def tearDown(self):
        bc._candidates = self._saved_candidates
        bc.browser_running = self._saved_running
        bc._copy_db = self._saved_copy_db
        bc.NETDISK_CLIENTS = self._saved_clients
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _info(self, ud: Path, db: Path, name="FakeBrowser") -> bc.BrowserInfo:
        return bc.BrowserInfo(name=name, procs=["__no_such_proc__.exe"],
                              user_data=ud, cookies_file=db)


# ---------------------------------------------------------------------------
# 搜狗高速浏览器（Webkit 结构 + raw key 派生）
# ---------------------------------------------------------------------------
class TestSogou(unittest.TestCase):
    def test_find_sogou_cookies_webkit_layout(self):
        tmp = Path(tempfile.mkdtemp(prefix="sogou_"))
        try:
            wk, db = _make_sogou(tmp, b"K" * 32, [])
            found = bc._find_sogou_cookies(wk.parent)
            self.assertEqual(found, db)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_key_derivation_is_dpapi_raw(self):
        """实测：DPAPI 解出的 32 字节**直接**就是 AES key（不做哈希派生）。"""
        tmp = Path(tempfile.mkdtemp(prefix="sogou_"))
        try:
            key = b"\x11" * 32
            wk, db = _make_sogou(tmp, key, [])
            raw = bc.chrome_aes_key(wk, raw_key=True)
            derived = bc.chrome_aes_key(wk, raw_key=False)
            self.assertEqual(raw, key)                 # 默认 = 原样（正确）
            self.assertEqual(len(raw), 32)
            self.assertNotEqual(derived, key)          # 派生版是错的
            self.assertEqual(len(derived), 32)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_sogou_end_to_end_decrypt(self):
        """搜狗格式的 cookie 能被正确解密（sha256(host) 前缀同样适用）。"""
        import hashlib
        tmp = Path(tempfile.mkdtemp(prefix="sogou_"))
        try:
            key = b"\x22" * 32
            host = ".baidu.com"
            pt = hashlib.sha256(host.encode()).digest() + b"REAL_TOKEN"
            wk, db = _make_sogou(tmp, key,
                                 [(host, "BDUSS", _v10_encrypt(key, pt), None)])
            info = bc.BrowserInfo(name="搜狗浏览器", procs=["sogouexplorer.exe"],
                                  user_data=wk, cookies_file=db,
                                  kind="chromium_raw_key")
            saved = bc.browser_running
            bc.browser_running = lambda i: False
            try:
                r = bc.scan_one(info)
            finally:
                bc.browser_running = saved
            self.assertEqual(r.status, "ok")
            self.assertEqual(r.providers["baidu"], "BDUSS=REAL_TOKEN")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# 1) 域名 → provider 规则
# ---------------------------------------------------------------------------
class TestHostRules(unittest.TestCase):
    def test_exact_and_subdomain(self):
        self.assertEqual(bc._host_provider("pan.baidu.com"), "baidu")
        self.assertEqual(bc._host_provider(".baidu.com"), "baidu")
        self.assertEqual(bc._host_provider("pan.quark.cn"), "quark")
        self.assertEqual(bc._host_provider(".uc.cn"), "uc")
        self.assertEqual(bc._host_provider("yun.123pan.com"), "123pan")
        self.assertEqual(bc._host_provider("cloud.189.cn"), "189")
        self.assertEqual(bc._host_provider("yun.139.com"), "mcloud")
        self.assertEqual(bc._host_provider("pan.xunlei.com"), "xunlei")

    def test_unrelated_hosts_ignored(self):
        for h in ("www.google.com", ".doubleclick.net", "example.org",
                  "baidu", "com"):
            self.assertIsNone(bc._host_provider(h), h)

    def test_not_suffix_confusion(self):
        """'notbaidu.com' 不能被当成 baidu.com。"""
        self.assertIsNone(bc._host_provider("notbaidu.com"))
        self.assertIsNone(bc._host_provider("quark.cn.com"))


# ---------------------------------------------------------------------------
# 2) 解密
# ---------------------------------------------------------------------------
class TestDecrypt(unittest.TestCase):
    def test_v10_roundtrip(self):
        key = b"K" * 32
        enc = _v10_encrypt(key, "BDUSS=secret_value")
        val, st = bc.decrypt_value(key, enc, "")
        self.assertEqual(st, "ok")
        self.assertEqual(val, "BDUSS=secret_value")

    def test_v10_wrong_key_fails(self):
        enc = _v10_encrypt(b"A" * 32, "x")
        val, st = bc.decrypt_value(b"B" * 32, enc, "")
        self.assertIsNone(val)
        self.assertEqual(st, "fail")

    def test_v20_abe_is_reported(self):
        """Chrome 127+ 的 v20 本地解不了，要给明确状态而不是崩。"""
        val, st = bc.decrypt_value(b"K" * 32, b"v20" + b"\x00" * 40, "")
        self.assertIsNone(val)
        self.assertEqual(st, "abe")

    def test_plain_legacy_cookie(self):
        val, st = bc.decrypt_value(b"K" * 32, b"", "plain=1")
        self.assertEqual((val, st), ("plain=1", "plain"))

    def test_empty_returns_fail(self):
        val, st = bc.decrypt_value(b"K" * 32, b"", "")
        self.assertIsNone(val)
        self.assertEqual(st, "fail")

    def test_sha256_host_prefix_is_stripped(self):
        """实测结构：明文 = sha256(host_key) + cookie值（前 32 字节要剥掉）。"""
        import hashlib
        host = ".baidu.com"
        value = "BDUSS=real_value;STOKEN=t"
        pt = hashlib.sha256(host.encode()).digest() + value.encode()
        enc = _v10_encrypt(b"K" * 32, pt)          # 需要自己造密文
        # _v10_encrypt 用固定 key，这里直接用同 key 解
        val, st = bc.decrypt_value(b"K" * 32, enc, "", host=host)
        self.assertEqual(st, "ok")
        self.assertEqual(val, value)                # 前缀已剥

    def test_sha256_prefix_not_matched_kept(self):
        """前缀对不上（标准 Chrome）→ 原样返回，不能乱剥。"""
        import hashlib
        host = ".baidu.com"
        value = "BDUSS=plain_no_prefix"
        pt = hashlib.sha256(b"other.host").digest() + value.encode()
        enc = _v10_encrypt(b"K" * 32, pt)
        val, st = bc.decrypt_value(b"K" * 32, enc, "", host=host)
        self.assertEqual(st, "ok")
        self.assertNotEqual(val, value)             # 不匹配 → 不剥
        self.assertTrue(val.endswith(value))

    def test_value_shorter_than_prefix_not_stripped(self):
        import hashlib
        host = ".baidu.com"
        value = "ab"                                # 短于 32 字节
        enc = _v10_encrypt(b"K" * 32, value.encode())
        val, st = bc.decrypt_value(b"K" * 32, enc, "", host=host)
        self.assertEqual(val, value)

    def test_latin1_keeps_high_bytes_header_safe(self):
        """cookie 值是字节，必须 latin-1 解码才放得进 HTTP 头。"""
        raw = bytes(range(0, 256))                  # 全部字节值
        enc = _v10_encrypt(b"K" * 32, raw)
        val, st = bc.decrypt_value(b"K" * 32, enc, "", host="x.test")
        self.assertEqual(st, "ok")
        # latin-1 保证无损往返 → 编码回字节必须完全一致
        self.assertEqual(val.encode("latin-1"), raw)
        val.encode("latin-1")                       # 不应抛 UnicodeEncodeError

    def test_utf8_decode_would_break_but_latin1_does_not(self):
        """回归：曾用 utf-8 解码产生 U+FFFD，导致写配置/发 HTTP 头报错。"""
        raw = b"\xff\xfe\x1e\x0aabc"
        enc = _v10_encrypt(b"K" * 32, raw)
        val, _ = bc.decrypt_value(b"K" * 32, enc, "", host="x.test")
        self.assertNotIn("\ufffd", val)
        self.assertEqual(val.encode("latin-1"), raw)


# ---------------------------------------------------------------------------
# 3) cookie 行 → provider 凭证
# ---------------------------------------------------------------------------
class TestExtract(unittest.TestCase):
    def test_groups_by_provider(self):
        rows = [
            (".baidu.com", "BDUSS", b"", "B1"),
            ("pan.baidu.com", "STOKEN", b"", "S1"),
            (".quark.cn", "__pus", b"", "Q1"),
            (".quark.cn", "__puus", b"", "Q2"),
            (".google.com", "1P_JAR", b"", "G1"),
        ]
        out, fails, abe = bc.extract_providers(rows, key=None)
        self.assertEqual(set(out), {"baidu", "quark"})   # google 被滤掉
        self.assertIn("BDUSS=B1", out["baidu"])
        self.assertIn("STOKEN=S1", out["baidu"])
        self.assertIn("__pus=Q1", out["quark"])
        self.assertIn("__puus=Q2", out["quark"])
        self.assertEqual(fails, 0)

    def test_encrypted_needs_key(self):
        rows = [(".baidu.com", "BDUSS", b"v10xxxxxxxxxxxx", "")]
        out, fails, _ = bc.extract_providers(rows, key=None)
        self.assertEqual(out, {})
        self.assertEqual(fails, 1)

    def test_provider_filter(self):
        rows = [(".baidu.com", "BDUSS", b"", "B"),
                (".quark.cn", "__pus", b"", "Q")]
        out, _, _ = bc.extract_providers(rows, key=None, providers=["quark"])
        self.assertEqual(set(out), {"quark"})

    def test_abe_counted(self):
        rows = [(".baidu.com", "BDUSS", b"v20" + b"\x00" * 20, "")]
        out, fails, abe = bc.extract_providers(rows, key=b"K" * 32)
        self.assertEqual(out, {})
        self.assertEqual(abe, 1)
        self.assertEqual(fails, 0)


# ---------------------------------------------------------------------------
# 4) 格式化输出
# ---------------------------------------------------------------------------
class TestFormat(unittest.TestCase):
    def test_lines(self):
        rs = [bc.ScanResult(browser="A", status="ok",
                            providers={"quark": "__pus=1"}),
              bc.ScanResult(browser="B", status="ok",
                            providers={"baidu": "BDUSS=2"}),
              bc.ScanResult(browser="C", status="locked")]
        self.assertEqual(bc.format_settings_lines(rs),
                         "baidu=BDUSS=2\nquark=__pus=1")

    def test_dedup_keeps_first_for_normal_cookies(self):
        """普通同名 cookie：先来的赢（不覆盖）。"""
        rs = [bc.ScanResult(browser="A", status="ok",
                            providers={"baidu": "BAIDUID=1; PSTM=9"}),
              bc.ScanResult(browser="B", status="ok",
                            providers={"baidu": "BAIDUID=2"})]
        self.assertEqual(bc.format_settings_lines(rs), "baidu=BAIDUID=1; PSTM=9")

    def test_important_cookie_overrides_earlier(self):
        """关键登录 cookie（BDUSS 等）：后来源的**覆盖**先来源的。

        场景：百度网盘客户端提供真 BDUSS，浏览器只有游客态的同名 cookie，
        必须用客户端那份。
        """
        rs = [bc.ScanResult(browser="浏览器", status="ok",
                            providers={"baidu": "BDUSS=游客态; BAIDUID=1"}),
              bc.ScanResult(browser="百度网盘客户端", status="ok",
                            providers={"baidu": "BDUSS=真登录态"})]
        out = bc.format_settings_lines(rs)
        self.assertIn("BDUSS=真登录态", out)
        self.assertNotIn("游客态", out)
        self.assertIn("BAIDUID=1", out)      # 其它 cookie 仍然合并进来

    def test_merge_different_sources(self):
        """不同来源的 cookie 要合并到同一行（不是只取一个来源）。"""
        rs = [bc.ScanResult(browser="搜狗", status="ok",
                            providers={"baidu": "BAIDUID=1; PANWEB=1"}),
              bc.ScanResult(browser="百度网盘客户端", status="ok",
                            providers={"baidu": "BDUSS=abc; STOKEN=xyz"})]
        out = bc.format_settings_lines(rs)
        self.assertEqual(len(out.splitlines()), 1)
        self.assertIn("BAIDUID=1", out)
        self.assertIn("BDUSS=abc", out)
        self.assertIn("STOKEN=xyz", out)
        self.assertIn("PANWEB=1", out)

    def test_empty(self):
        self.assertEqual(bc.format_settings_lines([]), "")


# ---------------------------------------------------------------------------
# 5) 扫描
# ---------------------------------------------------------------------------
class TestScan(TmpBrowserCase):
    def test_not_installed(self):
        info = bc.BrowserInfo(name="Ghost", procs=["__none__.exe"])
        r = bc.scan_one(info)
        self.assertEqual(r.status, "not_installed")
        self.assertFalse(r.ok)

    def test_crypto_available(self):
        """依赖缺失必须报出来，不能静默当成"解密失败"。"""
        self.assertTrue(bc.crypto_available())          # 本机装了 cryptography
        info = bc.BrowserInfo(name="Ghost", procs=["__none__.exe"])
        saved = bc.crypto_available
        bc.crypto_available = lambda: False
        try:
            r = bc.scan_one(info)
        finally:
            bc.crypto_available = saved
        self.assertEqual(r.status, "not_installed")    # 未安装优先级更高
        # 已安装的浏览器在缺依赖时要报 no_dep
        key = b"K" * 32
        ud, db = _make_browser(self.tmp, key,
                               [(".baidu.com", "BDUSS", b"", "B")])
        info = self._info(ud, db)
        bc.crypto_available = lambda: False
        try:
            r = bc.scan_one(info)
        finally:
            bc.crypto_available = saved
        self.assertEqual(r.status, "no_dep")
        self.assertIn("cryptography", r.detail)
        self.assertFalse(r.ok)

    def test_locked_when_running_and_db_is_exclusive(self):
        """浏览器在跑 **且 Cookie 库被独占锁住** → 报 locked（要用户先退出）。

        Chrome/Edge 就是这样；但搜狗等浏览器不锁库，能直接读（见下一个用例）。
        """
        key = b"K" * 32
        ud, db = _make_browser(self.tmp, key,
                               [(".baidu.com", "BDUSS", b"", "B")])
        info = self._info(ud, db)
        bc.browser_running = lambda i: True          # 伪造"正在运行"
        saved_copy = bc._copy_db
        bc._copy_db = lambda *a, **k: False          # 伪造"拷贝失败=被独占"
        try:
            r = bc.scan_one(info)
        finally:
            bc._copy_db = saved_copy
        self.assertEqual(r.status, "locked")
        self.assertTrue(r.running)
        self.assertIn("先退出", r.detail)
        self.assertFalse(r.ok)

    def test_running_but_db_readable_is_read_directly(self):
        """浏览器在跑但 Cookie 库**没被锁**（搜狗）→ 直接读，不用关浏览器。"""
        key = b"K" * 32
        ud, db = _make_browser(self.tmp, key,
                               [(".baidu.com", "BDUSS", b"", "B")])
        info = self._info(ud, db)
        bc.browser_running = lambda i: True
        r = bc.scan_one(info)
        self.assertEqual(r.status, "ok")
        self.assertIn("baidu", r.providers)

    def test_force_read_bypasses_running_flag(self):
        """force_read=True 时跳过 running 判断（浏览器关着但检测误报）。"""
        key = b"K" * 32
        ud, db = _make_browser(self.tmp, key,
                               [(".baidu.com", "BDUSS", b"", "B")])
        info = self._info(ud, db)
        bc.browser_running = lambda i: True
        r = bc.scan_one(info, force_read=True)
        self.assertEqual(r.status, "ok")
        self.assertIn("baidu", r.providers)

    def test_end_to_end_with_sha256_prefix(self):
        """完整链路按真实 Chrome 结构：sha256(host) + value。"""
        import hashlib
        key = b"\x0b" * 32
        host = ".baidu.com"
        pt = hashlib.sha256(host.encode()).digest() + b"REAL_BDUSS_VALUE"
        ud, db = _make_browser(self.tmp, key,
                               [(host, "BDUSS", _v10_encrypt(key, pt), None)])
        info = self._info(ud, db)
        bc.browser_running = lambda i: False
        r = bc.scan_one(info)
        self.assertEqual(r.status, "ok")
        self.assertEqual(r.providers["baidu"], "BDUSS=REAL_BDUSS_VALUE")

    def test_end_to_end_decrypts_real_dpapi_chain(self):
        """完整链路：DPAPI 解 Local State → AES-GCM 解 v10 cookie。"""
        key = b"\x07" * 32
        ud, db = _make_browser(self.tmp, key, [
            (".baidu.com", "BDUSS", _v10_encrypt(key, "REAL_BDUSS"), None),
            (".baidu.com", "STOKEN", _v10_encrypt(key, "REAL_STOKEN"), None),
            (".quark.cn", "__pus", _v10_encrypt(key, "REAL_PUS"), None),
            (".google.com", "SID", _v10_encrypt(key, "NOPE"), None),
        ])
        info = self._info(ud, db)
        bc.browser_running = lambda i: False
        r = bc.scan_one(info)
        self.assertEqual(r.status, "ok")
        self.assertEqual(r.cookie_count, 4)
        self.assertIn("BDUSS=REAL_BDUSS", r.providers["baidu"])
        self.assertIn("STOKEN=REAL_STOKEN", r.providers["baidu"])
        self.assertEqual(r.providers["quark"], "__pus=REAL_PUS")
        self.assertNotIn("NOPE", str(r.providers))   # 无关域名被滤掉
        self.assertEqual(r.detail, "")

    def test_no_netdisk_cookies(self):
        key = b"\x08" * 32
        ud, db = _make_browser(self.tmp, key,
                               [(".google.com", "SID",
                                 _v10_encrypt(key, "x"), None)])
        info = self._info(ud, db)
        bc.browser_running = lambda i: False
        r = bc.scan_one(info)
        self.assertEqual(r.status, "no_netdisk")
        self.assertEqual(r.cookie_count, 1)
        self.assertIn("没有网盘相关", r.detail)
        self.assertFalse(r.ok)

    def test_abe_only_browser(self):
        """只有 v20 且无网盘 cookie → 明确提示 ABE。"""
        key = b"\x09" * 32
        ud, db = _make_browser(self.tmp, key,
                               [(".baidu.com", "BDUSS",
                                 b"v20" + b"\x00" * 30, None)], abe=True)
        info = self._info(ud, db)
        bc.browser_running = lambda i: False
        r = bc.scan_one(info)
        self.assertEqual(r.status, "abe")
        self.assertTrue(r.abe)
        self.assertIn("App-Bound", r.detail)

    def test_profile_discovery_nested_network_dir(self):
        """Cookies 在 Default/Network/ 下（新版 Chrome/Edge 的布局）。"""
        key = b"\x0a" * 32
        ud, db = _make_browser(self.tmp, key,
                               [(".baidu.com", "BDUSS", b"", "B")])
        self.assertEqual(db, ud / "Default" / "Network" / "Cookies")
        # 用 _candidates 注入这个假浏览器，验证 detect_browsers 能找到
        bc._candidates = lambda: [("FakeBrowser", ["__none__.exe"], [str(ud)])]
        found = bc.detect_browsers()
        self.assertEqual(len(found), 1)
        self.assertTrue(found[0].installed)
        self.assertEqual(found[0].cookies_file, db)

    def test_scan_all_skips_uninstalled(self):
        bc._candidates = lambda: [("Nope", ["__none__.exe"],
                                   [str(self.tmp / "不存在")])]
        self.assertEqual(bc.scan_all(), [])


# ---------------------------------------------------------------------------
# 6) 关闭浏览器（只用不存在的进程名，绝不碰真实进程）
# ---------------------------------------------------------------------------
class TestCloseBrowser(unittest.TestCase):
    def test_unknown_process_returns_zero(self):
        self.assertEqual(bc.close_browser(["__tdm_no_such.exe"], settle=0), 0)

    def test_empty_list(self):
        self.assertEqual(bc.close_browser([], settle=0), 0)


if __name__ == "__main__":
    unittest.main()
