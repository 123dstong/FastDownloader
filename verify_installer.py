"""安装包验收：静默安装 → 检查目录/文件 → 启动 exe → 静默卸载。

用法:
    python verify_installer.py              # 用 installer 里的安装包
    python verify_installer.py <setup.exe>  # 指定安装包

会真的往 Program Files 里装、然后卸载掉。
"""
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SETUP = (Path(sys.argv[1]) if len(sys.argv) > 1
         else HERE / "installer" / "FastDownloader-Setup-1.0.0.exe")
PROGFILES = Path(os.environ.get("ProgramFiles", r"C:\Program Files (x86)"))
TARGET = PROGFILES / "FastDownloader"
LEGACY = PROGFILES / "TDMFastClone"

ok = True


def check(label: str, cond: bool, detail: str = "") -> None:
    global ok
    mark = "OK  " if cond else "FAIL"
    if not cond:
        ok = False
    print(f"  [{mark}] {label}" + (f"  {detail}" if detail else ""))


def main() -> int:
    if not SETUP.exists():
        print(f"[SKIP] 安装包不存在: {SETUP}")
        return 0

    print("=" * 66)
    print("1) 静默安装")
    print("=" * 66)
    r = subprocess.run(
        [str(SETUP), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/SP-"],
        capture_output=True, text=True, errors="replace", timeout=900)
    check("安装返回码 0", r.returncode == 0, f"= {r.returncode}")
    if r.stdout.strip():
        print(f"     stdout: {r.stdout.strip()[:300]}")
    time.sleep(2)

    print()
    print("=" * 66)
    print("2) 检查安装结果")
    print("=" * 66)
    check("目录名是 FastDownloader（不是 TDMFastClone）", TARGET.exists(),
          f"-> {TARGET}")
    check("旧目录 TDMFastClone 未残留", not LEGACY.exists(),
          f"-> {LEGACY}")
    if TARGET.exists():
        exe = TARGET / "FastDownloader.exe"
        check("FastDownloader.exe 存在", exe.exists())
        check("README.md 存在", (TARGET / "README.md").exists())
        check("使用说明.txt 存在", (TARGET / "使用说明.txt").exists())
        # README 必须有实际内容（isreadme 去掉后它只是普通文件）
        rd = TARGET / "README.md"
        if rd.exists():
            size = rd.stat().st_size
            check("README.md 内容非空", size > 1000, f"= {size} 字节")

    print()
    print("=" * 66)
    print("3) 启动安装后的 exe")
    print("=" * 66)
    exe = TARGET / "FastDownloader.exe"
    if exe.exists():
        p = subprocess.Popen([str(exe)], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        time.sleep(5)
        alive = p.poll() is None
        check("启动后仍在运行（没有弹 ShellExecuteEx 错误）", alive)
        if alive:
            p.terminate()
            try:
                p.wait(timeout=8)
            except Exception:
                p.kill()
        else:
            check("退出码", False, f"= {p.returncode}")

    print()
    print("=" * 66)
    print("4) 静默卸载")
    print("=" * 66)
    try:
        unins = next(TARGET.glob("unins*.exe"))
        r2 = subprocess.run(
            [str(unins), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"],
            capture_output=True, text=True, errors="replace", timeout=300)
        check("卸载返回码 0", r2.returncode == 0, f"= {r2.returncode}")
    except Exception as exc:
        check("找到卸载程序", False, str(exc))
    time.sleep(2)
    check("卸载后目录已清理", not TARGET.exists())

    print()
    print("=" * 66)
    print("结果:", "✅ 全部通过" if ok else "❌ 有失败项")
    print("=" * 66)
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sys.exit(main())
