"""数据模型、设置持久化与通用工具。

仅依赖标准库；HTTP 由 requests 处理（见 downloader.py）。
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import unquote, urlparse


# --------------------------------------------------------------------------
# 应用标识
# --------------------------------------------------------------------------
APP_NAME = "FastDownloader"
APP_TITLE = "FastDownloader - 多线程下载器"
APP_DIR_NAME = "FastDownloader"
LEGACY_DIR_NAME = "TDMFastClone"      # 改名前的目录名（用于自动迁移旧配置）


# --------------------------------------------------------------------------
# 状态
# --------------------------------------------------------------------------
class TaskStatus(str, Enum):
    QUEUED = "queued"
    CONNECTING = "connecting"
    DOWNLOADING = "downloading"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELED = "canceled"
    MERGING = "merging"

    @property
    def label(self) -> str:
        return {
            TaskStatus.QUEUED: "等待中",
            TaskStatus.CONNECTING: "正在连接...",
            TaskStatus.DOWNLOADING: "正在下载",
            TaskStatus.PAUSED: "已暂停",
            TaskStatus.COMPLETED: "已完成",
            TaskStatus.FAILED: "失败",
            TaskStatus.CANCELED: "已取消",
            TaskStatus.MERGING: "正在合并",
        }[self]


class SegmentStatus(str, Enum):
    PENDING = "pending"
    DOWNLOADING = "downloading"
    DONE = "done"
    FAILED = "failed"


# --------------------------------------------------------------------------
# 任务
# --------------------------------------------------------------------------
@dataclass
class Segment:
    """一个分片（连接）的工作区间，单位为字节，区间为闭区间。"""

    index: int
    start: int
    end: int
    downloaded: int = 0
    speed: float = 0.0
    status: str = SegmentStatus.PENDING.value
    error: str = ""

    @property
    def length(self) -> int:
        return max(0, self.end - self.start + 1)

    @property
    def finished(self) -> bool:
        return self.downloaded >= self.length

    @property
    def progress(self) -> float:
        if self.length <= 0:
            return 1.0
        return min(1.0, self.downloaded / self.length)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "index": self.index,
            "start": self.start,
            "end": self.end,
            "downloaded": self.downloaded,
            "speed": self.speed,
            "status": self.status,
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Segment":
        return cls(
            index=int(data["index"]),
            start=int(data["start"]),
            end=int(data["end"]),
            downloaded=int(data.get("downloaded", 0)),
            speed=float(data.get("speed", 0.0)),
            status=str(data.get("status", SegmentStatus.PENDING.value)),
            error=str(data.get("error", "")),
        )


@dataclass
class DownloadTask:
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    url: str = ""
    filename: str = ""
    save_dir: str = ""
    status: str = TaskStatus.QUEUED.value
    total_size: int = 0
    downloaded: int = 0
    speed: float = 0.0
    eta: float = 0.0
    connections: int = 64
    headers: Dict[str, str] = field(default_factory=dict)
    cookies: str = ""
    referer: str = ""
    user_agent: str = ""
    proxy: str = ""
    resume: bool = True
    category: str = "其他"
    error: str = ""
    etag: str = ""
    last_modified: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    segments: List[Segment] = field(default_factory=list)
    supports_ranges: bool = True
    # 多镜像竞速：额外镜像地址（换行或逗号分隔）
    mirrors: List[str] = field(default_factory=list)
    # 使用原生套接字引擎（零第三方依赖，更快）
    native_engine: bool = True
    # 网盘分享：网盘类型（baidu/aliyun/quark/uc/xunlei/lanzou），空 = 普通直链
    netdisk: str = ""
    # 网盘分享：提取码
    share_code: str = ""
    # 网盘分享：原始分享链接（解析失败时可重试）
    share_url: str = ""

    # ---- 派生属性 -------------------------------------------------------
    @property
    def file_path(self) -> Path:
        return Path(self.save_dir) / self.filename

    @property
    def part_path(self) -> Path:
        """未完成时使用的 .tdmpart 临时文件。"""
        return self.file_path.with_name(self.file_path.name + ".tdmpart")

    @property
    def progress(self) -> float:
        if self.total_size <= 0:
            return 0.0
        return min(1.0, self.downloaded / self.total_size)

    @property
    def is_active(self) -> bool:
        return self.status in (TaskStatus.DOWNLOADING.value, TaskStatus.CONNECTING.value)

    @property
    def status_enum(self) -> TaskStatus:
        try:
            return TaskStatus(self.status)
        except ValueError:
            return TaskStatus.QUEUED

    # ---- 序列化 ---------------------------------------------------------
    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "url": self.url,
            "filename": self.filename,
            "save_dir": self.save_dir,
            "status": self.status,
            "total_size": self.total_size,
            "downloaded": self.downloaded,
            "speed": self.speed,
            "eta": self.eta,
            "connections": self.connections,
            "headers": dict(self.headers),
            "cookies": self.cookies,
            "referer": self.referer,
            "user_agent": self.user_agent,
            "proxy": self.proxy,
            "resume": self.resume,
            "category": self.category,
            "error": self.error,
            "etag": self.etag,
            "last_modified": self.last_modified,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "supports_ranges": self.supports_ranges,
            "mirrors": list(self.mirrors),
            "native_engine": self.native_engine,
            "netdisk": self.netdisk,
            "share_code": self.share_code,
            "share_url": self.share_url,
            "segments": [s.to_dict() for s in self.segments],
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "DownloadTask":
        task = cls(
            id=str(data.get("id") or uuid.uuid4().hex[:12]),
            url=str(data.get("url", "")),
            filename=str(data.get("filename", "")),
            save_dir=str(data.get("save_dir", "")),
            status=str(data.get("status", TaskStatus.QUEUED.value)),
            total_size=int(data.get("total_size", 0)),
            downloaded=int(data.get("downloaded", 0)),
            speed=float(data.get("speed", 0.0)),
            eta=float(data.get("eta", 0.0)),
            connections=int(data.get("connections", 16)),
            headers=dict(data.get("headers") or {}),
            cookies=str(data.get("cookies", "")),
            referer=str(data.get("referer", "")),
            user_agent=str(data.get("user_agent", "")),
            proxy=str(data.get("proxy", "")),
            resume=bool(data.get("resume", True)),
            category=str(data.get("category", "其他")),
            error=str(data.get("error", "")),
            etag=str(data.get("etag", "")),
            last_modified=str(data.get("last_modified", "")),
            created_at=float(data.get("created_at", time.time())),
            updated_at=float(data.get("updated_at", time.time())),
            supports_ranges=bool(data.get("supports_ranges", True)),
            mirrors=[str(m) for m in (data.get("mirrors") or []) if str(m).strip()],
            native_engine=bool(data.get("native_engine", True)),
            netdisk=str(data.get("netdisk", "")),
            share_code=str(data.get("share_code", "")),
            share_url=str(data.get("share_url", "")),
        )
        task.segments = [Segment.from_dict(s) for s in data.get("segments", [])]
        return task


# --------------------------------------------------------------------------
# 设置
# --------------------------------------------------------------------------
@dataclass
class AppSettings:
    default_connections: int = 128         # 单任务默认连接数（按连接限速的源，连接越多越快）
    max_connections: int = 512             # 连接数上限
    max_concurrent_tasks: int = 3          # 同时下载的任务数
    max_rate_kb: int = 0                   # 全局限速 KB/s，0 = 不限速
    default_dir: str = str(Path.home() / "Downloads")
    show_progress_on_start: bool = True
    auto_launch: bool = False
    ask_video_quality: bool = True
    lang: str = "zh-CN"
    proxy_enabled: bool = False
    proxy_type: str = "http"
    proxy_host: str = ""
    proxy_port: str = ""
    proxy_user: str = ""
    proxy_pass: str = ""
    cookie_browser: str = ""
    usage_stats: bool = False

    # 网盘账号（部分网盘取直链需要登录态）
    netdisk_cookies: str = ""        # 百度/夸克/UC/蓝奏 的 Cookie（按网盘分行）
    netdisk_timeout: int = 30        # 网盘解析超时（秒）

    # 速度相关
    chunk_size_kb: int = 2048              # 单次读取块大小上限（实际自适应：64KB 起，快则放大）
    socket_timeout: int = 30               # 单次请求超时（秒）
    stall_timeout: int = 8                 # 停滞超时（秒）：两个数据块间隔超过就换连接
    retry_count: int = 3                   # 分片失败重试次数
    verify_ssl: bool = True
    native_engine: bool = True             # 原生套接字引擎（零第三方依赖，更快）
    auto_pick_source: bool = True          # 多源时自动测速选最快的源
    auto_concurrency: bool = True          # 运行时自适应并发（按实测吞吐增减）
    auto_chunk_mb: int = 0                 # 自动探测最优分片大小（MB），0=关闭
    initial_connections: int = 8           # 起步并发（实测多数源超过 16 反而变慢）
    mirror_urls: str = ""                  # 全局镜像列表（换行/逗号分隔），多镜像竞速
    mirror_threads: int = 8                # 每个镜像的并发线程数
    mirror_blocks: int = 256               # 竞速切块数量（越大负载越均衡）

    # 完成选项
    completion_action: str = "notify"      # none / notify / open_folder / run_command
    completion_command: str = ""
    play_sound_on_complete: bool = True

    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )

    def clamp(self) -> "AppSettings":
        self.default_connections = max(1, min(int(self.default_connections), self.max_connections))
        self.max_connections = max(1, min(int(self.max_connections), 1024))
        self.max_concurrent_tasks = max(1, min(int(self.max_concurrent_tasks), 16))
        self.max_rate_kb = max(0, int(self.max_rate_kb))
        self.chunk_size_kb = max(16, min(int(self.chunk_size_kb), 4096))
        self.socket_timeout = max(5, int(self.socket_timeout))
        self.stall_timeout = max(3, min(int(self.stall_timeout),
                                        int(self.socket_timeout)))
        self.retry_count = max(0, int(self.retry_count))
        self.mirror_threads = max(1, min(int(self.mirror_threads), 64))
        self.mirror_blocks = max(1, min(int(self.mirror_blocks), 4096))
        self.initial_connections = max(1, min(int(self.initial_connections), 256))
        self.netdisk_timeout = max(5, min(int(self.netdisk_timeout), 120))
        return self

    def netdisk_cookie_for(self, provider: str) -> str:
        """按网盘取对应的 Cookie。

        配置格式（每行一个网盘）：
            baidu=BDUSS=xxx; STOKEN=xxx
            quark=__puus=xxx
            uc=__puus=xxx
            lanzou=xxx
        """
        if not self.netdisk_cookies:
            return ""
        for line in self.netdisk_cookies.replace(",", "\n").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            if key.strip().lower() == provider.strip().lower():
                return value.strip()
        return ""

    def mirror_list(self) -> List[str]:
        """把镜像配置文本解析成 URL 列表（换行或逗号分隔）。"""
        raw = (self.mirror_urls or "").replace(",", "\n")
        out: List[str] = []
        for line in raw.splitlines():
            u = line.strip()
            if u and not u.startswith("#"):
                out.append(u)
        return out

    def to_dict(self) -> Dict[str, Any]:
        return {
            "default_connections": self.default_connections,
            "max_connections": self.max_connections,
            "max_concurrent_tasks": self.max_concurrent_tasks,
            "max_rate_kb": self.max_rate_kb,
            "default_dir": self.default_dir,
            "show_progress_on_start": self.show_progress_on_start,
            "auto_launch": self.auto_launch,
            "ask_video_quality": self.ask_video_quality,
            "lang": self.lang,
            "proxy_enabled": self.proxy_enabled,
            "proxy_type": self.proxy_type,
            "proxy_host": self.proxy_host,
            "proxy_port": self.proxy_port,
            "proxy_user": self.proxy_user,
            "proxy_pass": self.proxy_pass,
            "cookie_browser": self.cookie_browser,
            "usage_stats": self.usage_stats,
            "netdisk_cookies": self.netdisk_cookies,
            "netdisk_timeout": self.netdisk_timeout,
            "chunk_size_kb": self.chunk_size_kb,
            "socket_timeout": self.socket_timeout,
            "stall_timeout": self.stall_timeout,
            "retry_count": self.retry_count,
            "verify_ssl": self.verify_ssl,
            "native_engine": self.native_engine,
            "auto_pick_source": self.auto_pick_source,
            "auto_concurrency": self.auto_concurrency,
            "auto_chunk_mb": self.auto_chunk_mb,
            "initial_connections": self.initial_connections,
            "mirror_urls": self.mirror_urls,
            "mirror_threads": self.mirror_threads,
            "mirror_blocks": self.mirror_blocks,
            "completion_action": self.completion_action,
            "completion_command": self.completion_command,
            "play_sound_on_complete": self.play_sound_on_complete,
            "user_agent": self.user_agent,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AppSettings":
        settings = cls()
        defaults = settings.to_dict()
        for key, default in defaults.items():
            if key not in data or data[key] is None:
                continue
            value = data[key]
            try:
                if isinstance(default, bool):
                    value = bool(value)
                elif isinstance(default, int) and not isinstance(default, bool):
                    value = int(value)
                elif isinstance(default, float):
                    value = float(value)
                elif isinstance(default, str) and not isinstance(value, str):
                    value = str(value)
            except (TypeError, ValueError):
                continue  # 类型对不上就用默认值
            setattr(settings, key, value)
        return settings.clamp()


# --------------------------------------------------------------------------
# 持久化
# --------------------------------------------------------------------------
def app_data_dir() -> Path:
    """返回应用数据目录（Windows 下为 %APPDATA%\\FastDownloader）。

    改名前用的是 %APPDATA%\\TDMFastClone，这里做一次**自动迁移**：
    老目录还在且新目录还没有有效数据时，把老文件搬过来，
    免得用户升级后设置、任务记录、网盘凭证全丢。
    """
    base = os.environ.get("APPDATA") or os.environ.get("XDG_CONFIG_HOME")
    if base:
        path = Path(base) / APP_DIR_NAME
        legacy = Path(base) / LEGACY_DIR_NAME
    else:
        path = Path.home() / ".config" / APP_DIR_NAME.lower()
        legacy = Path.home() / ".config" / LEGACY_DIR_NAME.lower()
    path.mkdir(parents=True, exist_ok=True)
    _migrate_legacy_data(legacy, path)
    return path


def _migrate_legacy_data(legacy: Path, new: Path) -> None:
    """把老配置目录里的文件搬到新目录（新目录为空时才搬）。"""
    try:
        if not legacy.is_dir() or legacy.resolve() == new.resolve():
            return
        # 新目录已经有数据就不覆盖
        if any(new.iterdir()):
            return
        moved = False
        for item in legacy.iterdir():
            if item.is_file():
                try:
                    shutil.move(str(item), str(new / item.name))
                    moved = True
                except OSError:
                    pass
        if moved:
            try:
                legacy.rmdir()          # 空了就删掉，留个干净的老目录没意义
            except OSError:
                pass
    except Exception:
        pass          # 迁移失败不该挡住启动


class JsonStore:
    """原子写入的 JSON 存储。"""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def read(self, default: Any = None) -> Any:
        if not self.path.exists():
            return default if default is not None else {}
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except (json.JSONDecodeError, OSError):
            try:
                shutil.copy2(self.path, self.path.with_suffix(self.path.suffix + ".bak"))
            except OSError:
                pass
            return default if default is not None else {}

    def write(self, data: Any) -> None:
        fd, tmp_name = tempfile.mkstemp(dir=str(self.path.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
            os.replace(tmp_name, self.path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise


class SettingsStore:
    def __init__(self, data_dir: Path | str | None = None):
        self.data_dir = Path(data_dir) if data_dir else app_data_dir()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / "settings.json"
        self._store = JsonStore(self.path)

    def load(self) -> AppSettings:
        return AppSettings.from_dict(self._store.read({}))

    def save(self, settings: AppSettings) -> None:
        self._store.write(settings.clamp().to_dict())


class TaskStore:
    def __init__(self, data_dir: Path | str | None = None):
        self.data_dir = Path(data_dir) if data_dir else app_data_dir()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / "tasks.json"
        self._store = JsonStore(self.path)

    def load(self) -> List[DownloadTask]:
        data = self._store.read([])
        tasks: List[DownloadTask] = []
        for item in data if isinstance(data, list) else []:
            try:
                tasks.append(DownloadTask.from_dict(item))
            except Exception:
                continue
        return tasks

    def save(self, tasks: List[DownloadTask]) -> None:
        self._store.write([t.to_dict() for t in tasks])


# --------------------------------------------------------------------------
# 格式化工具
# --------------------------------------------------------------------------
def human_size(num: float) -> str:
    """字节数转可读字符串（使用 1024 进制，贴近 Windows 习惯）。"""
    if num is None:
        return "0 B"
    num = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(num) < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(num)} {unit}"
            return f"{num:.2f} {unit}"
        num /= 1024.0
    return f"{num:.2f} TB"


def human_speed(bytes_per_sec: float) -> str:
    return human_size(bytes_per_sec) + "/s"


def human_eta(seconds: float) -> str:
    if seconds is None or seconds <= 0 or seconds != seconds or seconds == float("inf"):
        return "--"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def guess_filename(url: str, content_disposition: str = "") -> str:
    """从 Content-Disposition 或 URL 推断文件名。"""
    if content_disposition:
        for part in content_disposition.split(";"):
            part = part.strip()
            for prefix in ("filename*=", "filename="):
                if part.lower().startswith(prefix.lower()):
                    value = part[len(prefix):].strip().strip('"')
                    if value.lower().startswith("utf-8''"):
                        value = value[7:]
                    value = unquote(value)
                    if value:
                        return os.path.basename(value.replace("\\", "/"))
    path = urlparse(url).path
    name = os.path.basename(unquote(path))
    return name or "download.bin"


def sanitize_filename(name: str, fallback: str = "download.bin") -> str:
    """去掉非法字符并保留扩展名。"""
    name = (name or "").strip().replace("/", "_").replace("\\", "_")
    name = "".join(ch for ch in name if ch.isprintable() and ch not in '<>:"|?*')
    return name or fallback


def unique_path(directory: Path | str, filename: str) -> Path:
    """目标已存在时自动追加 (1)、(2) 等后缀。"""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    stem = Path(filename).stem
    suffix = Path(filename).suffix
    candidate = directory / filename
    counter = 1
    while candidate.exists():
        candidate = directory / f"{stem} ({counter}){suffix}"
        counter += 1
    return candidate
