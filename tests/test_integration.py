"""集成测试：本地 HTTP 服务器（支持 Range）→ 分段下载 / 暂停续传 / 校验内容。

运行: python -m unittest discover -s tests -v
"""
import hashlib
import http.server
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from models import AppSettings, DownloadTask, SettingsStore, TaskStatus  # noqa: E402
from downloader import Engine  # noqa: E402

PAYLOAD = bytes(range(256)) * (96 * 1024)  # 24 MB


class _Handler(http.server.BaseHTTPRequestHandler):
    payload = PAYLOAD
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # 静默日志
        pass

    def handle_one_request(self):
        # 客户端中断（取消/暂停）不应在服务端打印堆栈
        try:
            super().handle_one_request()
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
            self.close_connection = True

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
        body = data[start : end + 1]
        self.send_response(status)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", '"integration-etag"')
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        self.end_headers()
        if with_body:
            try:
                if getattr(self, "slow", False):
                    step = 128 * 1024
                    for i in range(0, len(body), step):
                        self.wfile.write(body[i : i + step])
                        time.sleep(0.05)
                else:
                    self.wfile.write(body)
            except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
                self.close_connection = True

    def do_HEAD(self):
        self._respond(False)

    def do_GET(self):
        self._respond(True)


class _SlowHandler(_Handler):
    """限速约 2.5 MB/s，供暂停/续传测试预留操作时间。"""
    slow = True


class _FlakyHandler(_Handler):
    """前 3 个 GET 返回 418（模拟服务器限流），之后恢复正常。"""
    _lock = threading.Lock()
    _count = 0

    @classmethod
    def reset(cls):
        with cls._lock:
            cls._count = 0

    def do_GET(self):
        with self._lock:
            _FlakyHandler._count += 1
            n = _FlakyHandler._count
        if n <= 3:
            self.send_response(418)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._respond(True)

    def do_HEAD(self):
        self._respond(False)


def _start_server(handler_cls=_Handler):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/file.bin"


def _wait(engine, task, predicate, timeout=60.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate(task):
            return True
        if task.status in (TaskStatus.FAILED.value,):
            return False
        time.sleep(0.1)
    return False


class TestStartupRobustness(unittest.TestCase):
    """启动健壮性：损坏的配置文件不能导致启动失败。"""

    def test_corrupt_tasks_json_does_not_crash(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "tasks.json").write_text("{not valid json", encoding="utf-8")
            engine = Engine(data_dir=d)
            self.assertEqual(len(engine.tasks), 0)

    def test_empty_tasks_json_does_not_crash(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "tasks.json").write_text("", encoding="utf-8")
            engine = Engine(data_dir=d)
            self.assertEqual(len(engine.tasks), 0)

    def test_wrong_field_types_do_not_crash(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "tasks.json").write_text(
                '[{"id": 123, "total_size": "abc", "segments": "notalist",'
                ' "downloaded": null}]',
                encoding="utf-8",
            )
            engine = Engine(data_dir=d)
            self.assertIsInstance(engine.tasks, dict)

    def test_corrupt_settings_json_falls_back(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "settings.json").write_text("{broken", encoding="utf-8")
            engine = Engine(data_dir=d)
            self.assertEqual(engine.settings.default_connections,
                             AppSettings().default_connections)

    def test_settings_are_actually_loaded(self):
        """回归测试：main.py 曾传入全新 AppSettings，导致用户设置被丢弃。"""
        with tempfile.TemporaryDirectory() as d:
            store = SettingsStore(d)
            s = AppSettings()
            s.default_connections = 17
            s.max_rate_kb = 321
            store.save(s)
            engine = Engine(data_dir=d)
            self.assertEqual(engine.settings.default_connections, 17)
            self.assertEqual(engine.settings.max_rate_kb, 321)

    def test_missing_save_dir_is_tolerated(self):
        """任务指向已删除的目录时，加载不应抛异常。"""
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "tasks.json").write_text(
                '[{"id": "x1", "url": "http://a/b", "filename": "b.zip",'
                ' "save_dir": "Z:/nonexistent/path/xyz", "status": "paused"}]',
                encoding="utf-8",
            )
            engine = Engine(data_dir=d)
            self.assertEqual(len(engine.tasks), 1)


class TestIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server, cls.base_url = _start_server()
        cls.slow_server, cls.slow_url = _start_server(_SlowHandler)
        cls.flaky_server, cls.flaky_url = _start_server(_FlakyHandler)

    @classmethod
    def tearDownClass(cls):
        for s in (cls.server, cls.slow_server, cls.flaky_server):
            s.shutdown()
            s.server_close()

    def _run_download(self, tmp, connections=8, url=None):
        settings = AppSettings(default_connections=connections, max_rate_kb=0)
        engine = Engine(data_dir=str(Path(tmp) / ".data"), settings=settings)
        task = engine.add_task(
            DownloadTask(
                url=url or self.base_url,
                filename="out.bin",
                save_dir=tmp,
                connections=connections,
            )
        )
        engine.start(task.id)
        return engine, task

    def test_segmented_download_matches_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine, task = self._run_download(tmp, connections=8)
            ok = _wait(engine, task, lambda t: t.status == TaskStatus.COMPLETED.value)
            engine.shutdown()

            self.assertTrue(ok, f"status={task.status} error={task.error}")
            out = Path(tmp) / "out.bin"
            self.assertTrue(out.exists())
            self.assertEqual(out.stat().st_size, len(PAYLOAD))
            self.assertEqual(
                hashlib.sha256(out.read_bytes()).hexdigest(),
                hashlib.sha256(PAYLOAD).hexdigest(),
            )
            # 过度订阅：小片数应多于连接数
            self.assertGreater(len(task.segments), 8)
            self.assertGreater(task.downloaded, 0)

    def test_pause_and_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine, task = self._run_download(tmp, connections=4, url=self.slow_url)
            # 等下载真正开始（慢速服务器给操作留时间）
            self.assertTrue(
                _wait(engine, task, lambda t: t.downloaded > 0, timeout=30)
            )
            # 若已经下完（本地服务器很快），跳过暂停断言，只验证完成与内容
            if task.status == TaskStatus.COMPLETED.value:
                out = Path(tmp) / "out.bin"
                self.assertEqual(
                    hashlib.sha256(out.read_bytes()).hexdigest(),
                    hashlib.sha256(PAYLOAD).hexdigest(),
                )
                return
            engine.pause(task.id)
            self.assertTrue(
                _wait(engine, task, lambda t: t.status == TaskStatus.PAUSED.value, timeout=10)
            )
            part = task.part_path
            self.assertTrue(part.exists(), ".part 临时文件应存在")
            # 暂停生效需要一点时间（当前正在传输的块要收完）
            time.sleep(1.0)
            saved = task.downloaded
            time.sleep(1.5)
            # 暂停后字节数应完全稳定（不再增长）
            self.assertEqual(task.downloaded, saved,
                             f"暂停后仍在增长: {saved} -> {task.downloaded}")

            engine.resume(task.id)
            ok = _wait(engine, task, lambda t: t.status == TaskStatus.COMPLETED.value)
            engine.shutdown()

            self.assertTrue(ok, f"status={task.status} error={task.error}")
            out = Path(tmp) / "out.bin"
            self.assertEqual(
                hashlib.sha256(out.read_bytes()).hexdigest(),
                hashlib.sha256(PAYLOAD).hexdigest(),
            )
            self.assertFalse(part.exists(), "完成后 .part 应被合并清理")

    def test_recovers_from_rate_limit_418(self):
        """服务器返回 418 限流时应退避恢复，而不是整个任务失败。"""
        _FlakyHandler.reset()
        with tempfile.TemporaryDirectory() as tmp:
            engine, task = self._run_download(tmp, connections=4, url=self.flaky_url)
            ok = _wait(engine, task, lambda t: t.status == TaskStatus.COMPLETED.value,
                       timeout=90)
            engine.shutdown()
            self.assertTrue(ok, f"status={task.status} error={task.error}")
            out = Path(tmp) / "out.bin"
            self.assertEqual(out.stat().st_size, len(PAYLOAD))

    def test_remove_task_while_downloading(self):
        """删除正在下载的任务：应先停止线程并清理临时文件（Windows 上文件未被占用）。"""
        with tempfile.TemporaryDirectory() as tmp:
            engine, task = self._run_download(tmp, connections=4, url=self.slow_url)
            self.assertTrue(_wait(engine, task, lambda t: t.downloaded > 0, timeout=30))

            engine.remove_task(task.id, delete_files=True)
            self.assertNotIn(task.id, engine.tasks)
            # 文件应已被删除（若句柄未释放，Windows 会抛 PermissionError）
            self.assertFalse(task.part_path.exists())
            self.assertFalse(task.file_path.exists())

    def test_rate_limit_applies(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = AppSettings(default_connections=2, max_rate_kb=2048)  # 2 MB/s
            engine = Engine(data_dir=str(Path(tmp) / ".data"), settings=settings)
            task = engine.add_task(
                DownloadTask(
                    url=self.base_url, filename="slow.bin", save_dir=tmp, connections=2
                )
            )
            engine.start(task.id)
            time.sleep(2.5)
            engine.cancel(task.id)
            engine.shutdown()
            # 2.5s × 2MB/s = 约 5MB，留足误差；明显小于全量 24MB
            self.assertGreater(task.downloaded, 512 * 1024)
            self.assertLess(task.downloaded, 12 * 1024 * 1024)


if __name__ == "__main__":
    unittest.main(verbosity=2)
