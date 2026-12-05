"""程序入口。

启动时：
* 读取已保存的设置（缺失/损坏自动回退默认值）
* 任何异常都给出明确提示，而不是窗口一闪而过
"""
import os
import sys
import time
import traceback
from pathlib import Path

# 保证从任意工作目录启动都能找到本项目的模块
sys.path.insert(0, str(Path(__file__).resolve().parent))


def _fail(msg: str, detail: str = "") -> None:
    """出错时把原因写进日志并弹窗，避免"闪退"看不到原因。"""
    try:
        from models import app_data_dir
        log_dir = app_data_dir()
    except Exception:
        log_dir = (Path(os.environ.get("APPDATA") or Path.home())
                   / "FastDownloader")
        log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "启动错误.log"
    try:
        with open(log_file, "a", encoding="utf-8") as fh:
            fh.write(f"\n===== {msg} =====\n{detail}\n")
    except OSError:
        pass

    print("=" * 60)
    print(f"[启动失败] {msg}")
    if detail:
        print(detail)
    print(f"日志: {log_file}")
    print("=" * 60)

    # 有 GUI 时弹窗提示；没有就只打印
    try:
        import tkinter as tk
        from tkinter import messagebox

        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(
            "FastDownloader 启动失败",
            f"{msg}\n\n"
            f"详细信息已写入:\n{log_file}\n\n"
            + (detail[-800:] if detail else ""),
        )
        root.destroy()
    except Exception:
        pass


def _cli_download(url: str, out_dir: str, connections: int = 32) -> int:
    """命令行下载模式（供打包验证 / 无 GUI 批处理使用）。"""
    from downloader import Engine
    from models import DownloadTask, TaskStatus, human_speed

    out = Path(out_dir).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    engine = Engine()
    task = DownloadTask(url=url, save_dir=str(out), connections=connections)
    engine.add_task(task)
    print(f"downloading: {url}")
    engine.start(task.id)

    last = -1
    while True:
        time.sleep(0.5)
        if int(task.downloaded) != last:
            last = int(task.downloaded)
            pct = task.progress * 100
            print(f"  {task.downloaded/1e6:8.1f}MB / {task.total_size/1e6:.1f}MB "
                  f"({pct:5.1f}%) {human_speed(task.speed)}", flush=True)
        if task.status in (TaskStatus.COMPLETED.value, TaskStatus.FAILED.value,
                           TaskStatus.CANCELED.value):
            break
        if engine.downloaders.get(task.id) is None:
            break

    engine.shutdown()
    if task.status == TaskStatus.COMPLETED.value:
        final = task.file_path
        print(f"OK: {final} ({final.stat().st_size} bytes)")
        return 0
    print(f"FAILED: {task.status} {task.error}")
    return 1


def _cli_selftest_browser_cookies() -> int:
    """命令行自检：验证「浏览器 Cookie 自动读取」模块在当前运行环境可用。

    打包后用 `FastDownloader.exe --selftest-browser-cookies` 调用，
    用来确认 exe 里真的带上了 browser_cookies + cryptography（而不是源码能跑、
    打包后缺模块这种坑）。
    """
    print("=" * 60)
    print(" 浏览器 Cookie 自动读取 - 自检")
    print("=" * 60)
    try:
        import browser_cookies as bc
    except Exception as exc:
        print(f"[FAIL] 导入 browser_cookies 失败: {exc}")
        return 1
    print("[OK] browser_cookies 模块可导入")
    print(f"[{'OK' if bc.crypto_available() else 'FAIL'}] cryptography 可用: "
          f"{bc.crypto_available()}")
    try:
        infos = bc.detect_browsers()
        print(f"[OK] 探测到 {len(infos)} 个浏览器入口")
        for i in infos:
            if i.installed:
                print(f"       · {i.name}  已安装")
    except Exception as exc:
        print(f"[WARN] 浏览器探测异常: {exc}")
    print("完成")
    return 0 if bc.crypto_available() else 1


def main() -> int:
    # 命令行模式： FastDownloader.exe --download <url> [目录] [连接数]
    args = sys.argv[1:]
    if args and args[0] == "--download":
        if len(args) < 2:
            print("usage: --download <url> [dir] [connections]")
            return 2
        out_dir = args[2] if len(args) > 2 else str(Path.home() / "Downloads")
        conns = int(args[3]) if len(args) > 3 else 32
        return _cli_download(args[1], out_dir, conns)

    if args and args[0] == "--selftest-browser-cookies":
        return _cli_selftest_browser_cookies()

    try:
        import gui
        from downloader import Engine
    except Exception:
        _fail("模块导入失败（可能缺少依赖或文件损坏）", traceback.format_exc())
        return 1

    try:
        # 不传 settings，Engine 会自动读取 %APPDATA%\FastDownloader\settings.json
        # （损坏时 SettingsStore 自动回退默认值，不会导致启动失败）
        engine = Engine()
    except Exception:
        _fail("读取设置/任务失败", traceback.format_exc())
        return 1

    try:
        app = gui.MainWindow(engine)
        app.mainloop()
    except Exception:
        _fail("界面运行出错", traceback.format_exc())
        return 1
    finally:
        try:
            engine.shutdown()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
