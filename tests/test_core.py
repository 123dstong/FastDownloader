"""核心逻辑单元测试：模型、持久化、分片规划、限速器、续传状态。

运行: python -m unittest discover -s tests -v
"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from models import (  # noqa: E402
    APP_DIR_NAME,
    APP_NAME,
    LEGACY_DIR_NAME,
    AppSettings,
    DownloadTask,
    JsonStore,
    Segment,
    SettingsStore,
    TaskStatus,
    TaskStore,
    app_data_dir,
    guess_filename,
    human_eta,
    human_size,
    sanitize_filename,
    unique_path,
)
from downloader import RateLimiter, SegmentDownloader, SpeedMeter  # noqa: E402


class TestAppRename(unittest.TestCase):
    """改名相关：新目录名 + 旧配置自动迁移。"""

    def test_app_name_is_new_brand(self):
        self.assertEqual(APP_NAME, "FastDownloader")
        self.assertEqual(APP_DIR_NAME, "FastDownloader")
        self.assertEqual(LEGACY_DIR_NAME, "TDMFastClone")

    def test_app_data_dir_uses_new_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get("APPDATA")
            os.environ["APPDATA"] = tmp
            try:
                p = app_data_dir()
                self.assertEqual(p.name, "FastDownloader")
            finally:
                if old is None:
                    os.environ.pop("APPDATA", None)
                else:
                    os.environ["APPDATA"] = old

    def test_legacy_config_is_migrated(self):
        """老目录 %APPDATA%\\TDMFastClone 的设置要自动搬到新目录。"""
        with tempfile.TemporaryDirectory() as tmp:
            legacy = Path(tmp) / LEGACY_DIR_NAME
            legacy.mkdir()
            (legacy / "settings.json").write_text(
                '{"default_connections": 99}', encoding="utf-8")
            (legacy / "tasks.json").write_text('{"tasks": []}', encoding="utf-8")
            old = os.environ.get("APPDATA")
            os.environ["APPDATA"] = tmp
            try:
                p = app_data_dir()
                self.assertTrue((p / "settings.json").exists(),
                                "旧 settings.json 没搬过来")
                self.assertTrue((p / "tasks.json").exists(),
                                "旧 tasks.json 没搬过来")
                self.assertIn("99", (p / "settings.json").read_text(encoding="utf-8"))
                self.assertFalse(legacy.exists(), "老目录搬空后应该删掉")
            finally:
                if old is None:
                    os.environ.pop("APPDATA", None)
                else:
                    os.environ["APPDATA"] = old

    def test_existing_new_dir_is_not_overwritten(self):
        """新目录已有数据时，不能被老目录覆盖。"""
        with tempfile.TemporaryDirectory() as tmp:
            legacy = Path(tmp) / LEGACY_DIR_NAME
            legacy.mkdir()
            (legacy / "settings.json").write_text('{"default_connections": 1}',
                                                   encoding="utf-8")
            new = Path(tmp) / APP_DIR_NAME
            new.mkdir()
            (new / "settings.json").write_text('{"default_connections": 42}',
                                               encoding="utf-8")
            old = os.environ.get("APPDATA")
            os.environ["APPDATA"] = tmp
            try:
                p = app_data_dir()
                self.assertIn("42", (p / "settings.json").read_text(encoding="utf-8"))
            finally:
                if old is None:
                    os.environ.pop("APPDATA", None)
                else:
                    os.environ["APPDATA"] = old


class TestFormatters(unittest.TestCase):
    def test_human_size(self):
        self.assertEqual(human_size(0), "0 B")
        self.assertEqual(human_size(1023), "1023 B")
        self.assertEqual(human_size(1024), "1.00 KB")
        self.assertEqual(human_size(1024 ** 3), "1.00 GB")
        self.assertTrue(human_size(1536).startswith("1.50 KB"))

    def test_human_eta(self):
        self.assertEqual(human_eta(0), "--")
        self.assertEqual(human_eta(-1), "--")
        self.assertEqual(human_eta(65), "01:05")
        self.assertEqual(human_eta(3661), "1:01:01")

    def test_guess_filename(self):
        self.assertEqual(
            guess_filename("https://x.com/a/b/file.zip?tok=1"), "file.zip"
        )
        self.assertEqual(
            guess_filename("https://x.com/dl", 'attachment; filename="my file.bin"'),
            "my file.bin",
        )
        self.assertEqual(
            guess_filename("https://x.com/dl", "attachment; filename*=utf-8''%E6%B5%8B%E8%AF%95.bin"),
            "测试.bin",
        )
        self.assertEqual(guess_filename("https://x.com/"), "download.bin")

    def test_sanitize_filename(self):
        self.assertEqual(sanitize_filename("a<b>c:d.txt"), "abcd.txt")
        self.assertEqual(sanitize_filename(""), "download.bin")
        self.assertEqual(sanitize_filename("  ok.zip  "), "ok.zip")

    def test_unique_path(self):
        with tempfile.TemporaryDirectory() as d:
            first = unique_path(d, "a.txt")
            first.write_text("1", encoding="utf-8")
            second = unique_path(d, "a.txt")
            self.assertEqual(second.name, "a (1).txt")


class TestJsonStore(unittest.TestCase):
    def test_roundtrip_and_corrupt_recovery(self):
        with tempfile.TemporaryDirectory() as d:
            store = JsonStore(Path(d) / "x.json")
            self.assertEqual(store.read({"a": 1}), {"a": 1})
            store.write({"a": 2, "b": ["中文"]})
            self.assertEqual(store.read(), {"a": 2, "b": ["中文"]})

            # 损坏文件应回退默认值并留 .bak
            store.path.write_text("{not json", encoding="utf-8")
            self.assertEqual(store.read({"a": 3}), {"a": 3})
            self.assertTrue(store.path.with_suffix(".json.bak").exists())


class TestSettings(unittest.TestCase):
    def test_clamp_and_roundtrip(self):
        s = AppSettings(default_connections=999, max_rate_kb=-5, chunk_size_kb=1)
        s.clamp()
        self.assertEqual(s.default_connections, s.max_connections)
        self.assertEqual(s.max_rate_kb, 0)
        self.assertGreaterEqual(s.chunk_size_kb, 16)

        with tempfile.TemporaryDirectory() as d:
            store = SettingsStore(d)
            store.save(s)
            loaded = store.load()
            self.assertEqual(loaded.default_connections, s.default_connections)
            self.assertEqual(loaded.user_agent, s.user_agent)

    def test_from_dict_ignores_bad_types(self):
        s = AppSettings.from_dict({"default_connections": "abc", "lang": "en-US"})
        self.assertIsInstance(s.default_connections, int)
        self.assertEqual(s.lang, "en-US")


class TestTaskStore(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            store = TaskStore(d)
            t = DownloadTask(
                url="https://x/f.zip",
                filename="f.zip",
                save_dir=d,
                status=TaskStatus.PAUSED.value,
                total_size=100,
                segments=[Segment(0, 0, 49, downloaded=30), Segment(1, 50, 99)],
            )
            store.save([t])
            loaded = store.load()
            self.assertEqual(len(loaded), 1)
            t2 = loaded[0]
            self.assertEqual(t2.id, t.id)
            self.assertEqual(t2.status, "paused")
            self.assertEqual(len(t2.segments), 2)
            self.assertEqual(t2.segments[0].downloaded, 30)
            self.assertEqual(t2.segments[1].length, 50)


class TestSegmentPlan(unittest.TestCase):
    def _downloader(self, connections=16):
        task = DownloadTask(url="http://x/f", filename="f", save_dir=".", connections=connections)
        return SegmentDownloader(task, AppSettings(default_connections=connections))

    def test_plan_covers_exactly(self):
        dl = self._downloader(8)
        segs = dl._plan_segments(1000, 8)
        self.assertEqual(len(segs), 8)
        self.assertEqual(segs[0].start, 0)
        self.assertEqual(segs[-1].end, 999)
        total = sum(s.length for s in segs)
        self.assertEqual(total, 1000)
        # 无重叠无空洞
        pos = 0
        for s in segs:
            self.assertEqual(s.start, pos)
            pos = s.end + 1

    def test_plan_tiny_file(self):
        dl = self._downloader(16)
        segs = dl._plan_segments(4, 16)
        self.assertEqual(sum(s.length for s in segs), 4)

    def test_plan_oversubscribes_large_file(self):
        # 大文件应切成比连接数更多的小片，便于动态调度
        dl = self._downloader(8)
        segs = dl._plan_segments(100 * 1024 * 1024, 8)
        self.assertGreater(len(segs), 8)
        self.assertEqual(sum(s.length for s in segs), 100 * 1024 * 1024)

    def test_plan_respects_max_connections(self):
        dl = self._downloader(4)
        dl.settings.max_connections = 4
        segs = dl._plan_segments(10_000_000, 64)
        # 过度订阅最多 4 倍
        self.assertLessEqual(len(segs), 4 * 4)
        self.assertEqual(sum(s.length for s in segs), 10_000_000)


class TestRateLimiter(unittest.TestCase):
    def test_unlimited_is_instant(self):
        limiter = RateLimiter(0)
        t0 = time.monotonic()
        limiter.acquire(50 * 1024 * 1024)
        self.assertLess(time.monotonic() - t0, 0.2)

    def test_throttles(self):
        limiter = RateLimiter(1024)  # 1 MB/s，初始桶容量 1MB
        t0 = time.monotonic()
        limiter.acquire(1024 * 1024)   # 初始令牌，立即通过
        limiter.acquire(512 * 1024)    # 需要约 0.5s 补充
        elapsed = time.monotonic() - t0
        self.assertGreaterEqual(elapsed, 0.3)

    def test_update_limit(self):
        limiter = RateLimiter(1024)
        limiter.update(0)
        t0 = time.monotonic()
        limiter.acquire(10 * 1024 * 1024)
        self.assertLess(time.monotonic() - t0, 0.2)


class TestSpeedMeter(unittest.TestCase):
    def test_window_speed(self):
        meter = SpeedMeter(window=1.0)
        meter.add(1000)
        time.sleep(0.3)
        meter.add(1000)
        self.assertGreater(meter.speed, 0)
        time.sleep(1.1)
        self.assertEqual(meter.speed, 0.0)


class TestResumeState(unittest.TestCase):
    def test_save_load_state(self):
        with tempfile.TemporaryDirectory() as d:
            task = DownloadTask(
                url="http://x/f", filename="f.bin", save_dir=d, etag='"abc"', total_size=100
            )
            task.segments = [Segment(0, 0, 49, downloaded=40), Segment(1, 50, 99, downloaded=10)]
            dl = SegmentDownloader(task, AppSettings())
            dl._save_state()
            self.assertTrue(task.part_path.with_name(
                task.part_path.name + ".state.json").exists() or dl._state_path.exists())

            task2 = DownloadTask(
                url="http://x/f", filename="f.bin", save_dir=d, etag='"abc"', total_size=100
            )
            dl2 = SegmentDownloader(task2, AppSettings())
            self.assertTrue(dl2._load_state())
            self.assertEqual(len(task2.segments), 2)
            self.assertEqual(task2.segments[0].downloaded, 40)

            # etag 变化 → 不续传
            task3 = DownloadTask(
                url="http://x/f", filename="f.bin", save_dir=d, etag='"xyz"', total_size=100
            )
            dl3 = SegmentDownloader(task3, AppSettings())
            self.assertFalse(dl3._load_state())


class TestEnginePersistence(unittest.TestCase):
    def test_add_remove_persists(self):
        from downloader import Engine

        with tempfile.TemporaryDirectory() as d:
            engine = Engine(data_dir=d)
            t = engine.add_task(DownloadTask(url="http://x/a.zip", filename="a.zip", save_dir=d))
            engine.save_tasks()

            engine2 = Engine(data_dir=d)
            self.assertIn(t.id, engine2.tasks)
            self.assertEqual(engine2.tasks[t.id].url, "http://x/a.zip")

            engine2.remove_task(t.id, delete_files=True)
            engine2.save_tasks()
            engine3 = Engine(data_dir=d)
            self.assertNotIn(t.id, engine3.tasks)

    def test_settings_persist(self):
        from downloader import Engine

        with tempfile.TemporaryDirectory() as d:
            engine = Engine(data_dir=d)
            engine.set_rate_limit(2048)
            engine2 = Engine(data_dir=d)
            self.assertEqual(engine2.settings.max_rate_kb, 2048)

    def test_all_settings_roundtrip(self):
        """需求：连接数/限速/默认目录/代理/完成选项 全部可保存与恢复。"""
        from downloader import Engine

        with tempfile.TemporaryDirectory() as d:
            engine = Engine(data_dir=d)
            s = engine.settings
            s.default_connections = 48
            s.max_connections = 128
            s.max_concurrent_tasks = 5
            s.max_rate_kb = 512
            s.default_dir = str(Path(d) / "dl")
            s.proxy_enabled = True
            s.proxy_type = "socks5"
            s.proxy_host = "127.0.0.1"
            s.proxy_port = "1080"
            s.proxy_user = "u"
            s.proxy_pass = "p"
            s.completion_action = "run_command"
            s.completion_command = "echo done"
            s.play_sound_on_complete = False
            s.chunk_size_kb = 512
            s.socket_timeout = 45
            s.retry_count = 7
            s.verify_ssl = False
            engine.save_settings()

            loaded = Engine(data_dir=d).settings
            for field in (
                "default_connections", "max_connections", "max_concurrent_tasks",
                "max_rate_kb", "default_dir", "proxy_enabled", "proxy_type",
                "proxy_host", "proxy_port", "proxy_user", "proxy_pass",
                "completion_action", "completion_command", "play_sound_on_complete",
                "chunk_size_kb", "socket_timeout", "retry_count", "verify_ssl",
            ):
                self.assertEqual(getattr(loaded, field), getattr(s, field), field)


if __name__ == "__main__":
    unittest.main(verbosity=2)
