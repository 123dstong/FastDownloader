"""网盘集成测试：分享链接 → 解析直链 → 真的下载到本地文件。

用本地 HTTP 服务器当"网盘 CDN"，用假的网盘 Provider 当"网盘 API"，
验证整条链路：识别 → 解析 → 直链下载 → 文件落地 → 任务完成。

运行: python -m unittest discover -s tests -v
"""
import http.server
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import netdisk  # noqa: E402
from downloader import Engine  # noqa: E402
from models import AppSettings, DownloadTask, TaskStatus  # noqa: E402

PAYLOAD = bytes(range(256)) * (48 * 1024)  # 12 MB


class _Handler(http.server.BaseHTTPRequestHandler):
    payload = PAYLOAD
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _respond(self, with_body: bool) -> None:
        data = self.payload
        total = len(data)
        start, end = 0, total - 1
        status = 200
        spec = (self.headers.get("Range") or "").split("=")[-1]
        if spec and "-" in spec:
            a, b = spec.split("-", 1)
            start = int(a) if a else 0
            end = int(b) if b else total - 1
            end = min(end, total - 1)
            status = 206
        body = data[start:end + 1]
        self.send_response(status)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", '"netdisk-etag"')
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        self.end_headers()
        if with_body:
            try:
                self.wfile.write(body)
            except (ConnectionResetError, BrokenPipeError):
                self.close_connection = True

    def do_HEAD(self):
        self._respond(False)

    def do_GET(self):
        self._respond(True)


class NetdiskDownloadIntegration(unittest.TestCase):
    """网盘链接端到端下载。"""

    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.port}/file.bin"
        # ⚠ 等端口真正可连 —— CI 上线程还没起来就连会 ConnectionRefused
        #   （本地跑太快反而看不出来，CI runner 上必现）
        import socket as _socket
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                with _socket.create_connection(("127.0.0.1", cls.port),
                                              timeout=1):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            raise RuntimeError("mock HTTP server 启动超时")

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def _make_provider(self, files):
        """伪造一个网盘 Provider：直接返回本地服务器上的直链。"""
        base_url = self.base

        class FakeProvider(netdisk.Provider):
            name = "quark"
            label = "夸克网盘"

            def resolve(self):
                links = []
                for name, size in files:
                    links.append(netdisk.DirectLink(
                        url=base_url,
                        filename=name,
                        size=size,
                        headers={"User-Agent": "test"},
                        provider="quark",
                    ))
                first = links[0]
                first.files = links[1:]
                return first

        return FakeProvider

    def _run_task(self, share_text, files, timeout=90):
        """跑一个网盘任务直到终态，返回 (task, engine)。"""
        tmp = Path(tempfile.mkdtemp(prefix="tdm_nd_"))
        engine = Engine(data_dir=tmp)
        engine.settings = AppSettings()
        engine.settings.default_dir = str(tmp)
        engine.settings.max_connections = 8
        engine.settings.initial_connections = 4
        engine.settings.native_engine = False   # requests 引擎，测试更稳定

        provider_cls = self._make_provider(files)
        original_get = netdisk.get_provider
        netdisk.get_provider = lambda share, cookies="", timeout=20.0: provider_cls(
            share, cookies=cookies, timeout=timeout)
        try:
            task = DownloadTask(
                url=share_text,
                filename="",
                save_dir=str(tmp),
                connections=8,
                netdisk="quark",
                share_url=share_text,
            )
            engine.add_task(task)
            engine.start(task.id)

            deadline = time.time() + timeout
            while time.time() < deadline:
                if task.status in (TaskStatus.COMPLETED.value,
                                   TaskStatus.FAILED.value,
                                   TaskStatus.CANCELED.value):
                    break
                time.sleep(0.2)
        finally:
            netdisk.get_provider = original_get
        return task, engine, tmp

    # ------------------------------------------------------------------
    def test_baidu_share_downloads(self):
        task, engine, tmp = self._run_task(
            "https://pan.baidu.com/s/13fTBd5tvk-6a7TdxsTaS_w?pwd=nsdp",
            [("movie.mp4", len(PAYLOAD))],
        )
        try:
            self.assertEqual(task.status, TaskStatus.COMPLETED.value,
                             f"status={task.status} error={task.error}")
            out = tmp / "movie.mp4"
            self.assertTrue(out.exists(), "文件未落地")
            self.assertEqual(out.stat().st_size, len(PAYLOAD))
            self.assertEqual(out.read_bytes(), PAYLOAD)
            # 任务类型按链接识别（百度），不是假 Provider 的类型
            self.assertEqual(task.netdisk, "baidu")
        finally:
            engine.shutdown(wait=True, timeout=5)

    def test_quark_share_downloads(self):
        task, engine, tmp = self._run_task(
            "https://pan.quark.cn/s/74a64097ae98",
            [("clip.mp4", len(PAYLOAD))],
        )
        try:
            self.assertEqual(task.status, TaskStatus.COMPLETED.value,
                             f"status={task.status} error={task.error}")
            self.assertTrue((tmp / "clip.mp4").exists())
        finally:
            engine.shutdown(wait=True, timeout=5)

    def test_folder_share_creates_sibling_tasks(self):
        """目录分享：主文件 + 其余文件变成兄弟任务。"""
        task, engine, tmp = self._run_task(
            "https://pan.quark.cn/s/74a64097ae98",
            [("a.bin", len(PAYLOAD)), ("b.bin", len(PAYLOAD))],
        )
        try:
            self.assertEqual(task.status, TaskStatus.COMPLETED.value,
                             f"status={task.status} error={task.error}")
            self.assertTrue((tmp / "a.bin").exists())
            # 兄弟任务已创建（等它跑完）
            deadline = time.time() + 60
            while time.time() < deadline:
                sibs = [t for t in engine.tasks.values() if t.filename == "b.bin"]
                if sibs and sibs[0].status in (TaskStatus.COMPLETED.value,
                                               TaskStatus.FAILED.value):
                    break
                time.sleep(0.2)
            sibs = [t for t in engine.tasks.values() if t.filename == "b.bin"]
            self.assertTrue(sibs, "未创建兄弟任务")
            self.assertEqual(sibs[0].status, TaskStatus.COMPLETED.value,
                             f"status={sibs[0].status} error={sibs[0].error}")
            self.assertTrue((tmp / "b.bin").exists())
        finally:
            engine.shutdown(wait=True, timeout=5)

    def test_netdisk_failure_marks_task_failed(self):
        """解析失败 → 任务失败并给出中文提示。"""
        tmp = Path(tempfile.mkdtemp(prefix="tdm_ndf_"))
        engine = Engine(data_dir=tmp)
        engine.settings = AppSettings()
        engine.settings.default_dir = str(tmp)

        class BoomProvider(netdisk.Provider):
            name = "baidu"

            def resolve(self):
                raise netdisk.NetdiskError("提取码错误（errno -12）")

        original = netdisk.get_provider
        netdisk.get_provider = lambda share, cookies="", timeout=20.0: BoomProvider(share)
        try:
            task = DownloadTask(url="https://pan.baidu.com/s/1abc?pwd=xxxx",
                                save_dir=str(tmp), netdisk="baidu")
            engine.add_task(task)
            engine.start(task.id)
            deadline = time.time() + 30
            while time.time() < deadline:
                if task.status in (TaskStatus.FAILED.value, TaskStatus.COMPLETED.value):
                    break
                time.sleep(0.1)
            self.assertEqual(task.status, TaskStatus.FAILED.value)
            self.assertIn("提取码", task.error)
        finally:
            netdisk.get_provider = original
            engine.shutdown(wait=True, timeout=5)


if __name__ == "__main__":
    unittest.main()
