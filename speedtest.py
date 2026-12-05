"""无头测速脚本：用 Engine 下载一个较大的文件，统计实际速度。

用法: python speedtest.py [秒数]
"""
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from models import AppSettings, DownloadTask, human_speed
from downloader import Engine

URL = (
    "https://hf-mirror.com/Aero-Ex/ComfyUI-RVC/resolve/main/rvc/hubert_base.safetensors"
)


def main() -> None:
    duration = float(sys.argv[1]) if len(sys.argv) > 1 else 15.0
    connections = int(sys.argv[2]) if len(sys.argv) > 2 else 16
    url = sys.argv[3] if len(sys.argv) > 3 else URL
    save_dir = Path(tempfile.mkdtemp(prefix="tdm_speed_"))
    settings = AppSettings(
        default_connections=connections,
        max_concurrent_tasks=1,
        max_rate_kb=0,
    )
    task = DownloadTask(
        url=url,
        filename=Path(url.split("?")[0]).name or "download.bin",
        save_dir=str(save_dir),
        connections=connections,
    )

    def on_event(ev):
        if getattr(ev, "error", ""):
            print("event error:", ev.error)

    engine = Engine(data_dir=save_dir / ".data", settings=settings, on_event=on_event)
    engine.add_task(task)
    print(f"start: {url}")
    print(f"connections={task.connections}, duration={duration}s")

    t0 = time.time()
    engine.start(task.id)
    last_bytes = 0
    last_t = t0
    peak = 0.0
    while time.time() - t0 < duration:
        time.sleep(1.0)
        now = time.time()
        delta = task.downloaded - last_bytes
        inst = delta / max(1e-6, now - last_t)
        peak = max(peak, inst)
        total_avg = task.downloaded / max(1e-6, now - t0)
        print(
            f"[{now - t0:4.1f}s] status={task.status} "
            f"got={task.downloaded / 1e6:.1f}MB total={task.total_size / 1e6:.1f}MB "
            f"inst={human_speed(inst)} avg={human_speed(total_avg)}"
        )
        last_bytes, last_t = task.downloaded, now
        if task.status in ("failed", "completed"):
            break

    avg = task.downloaded / max(1e-6, time.time() - t0)
    print("=" * 48)
    print(f"average speed : {human_speed(avg)}")
    print(f"peak 1s speed : {human_speed(peak)}")
    print(f"downloaded    : {task.downloaded / 1e6:.1f} MB, status={task.status}")
    if task.error:
        print("error:", task.error)

    engine.shutdown()
    final = task.file_path
    if final.exists():
        print(f"final file    : {final} ({final.stat().st_size} bytes)")
        print(f"size match    : {final.stat().st_size == task.total_size}")
    # 清理测试临时文件（含 .tdmpart / .state.json）
    shutil.rmtree(save_dir, ignore_errors=True)
    print("done")


if __name__ == "__main__":
    main()
