"""验证备份可用：从备份目录恢复源码，跑测试 + 启动 GUI。

用法: python verify_backup.py [备份目录]
"""
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
BACKUP_ROOT = HERE.parent / "FastDownloader_backups"


def latest_backup() -> Path:
    dirs = sorted((p for p in BACKUP_ROOT.glob("FastDownloader_*") if p.is_dir()),
                  key=lambda p: p.name, reverse=True)
    if not dirs:
        raise SystemExit("没有找到备份")
    return dirs[0]


def main() -> int:
    src = Path(sys.argv[1]) if len(sys.argv) > 1 else latest_backup()
    print(f"验证备份: {src}")
    manifest = src / "BACKUP_MANIFEST.json"
    if manifest.exists():
        print("--- BACKUP_MANIFEST.json ---")
        print(manifest.read_text(encoding="utf-8")[:1200])

    # 恢复到临时目录（按 manifest 全量恢复，避免漏掉新增模块导致假失败）
    tmp = Path(tempfile.mkdtemp(prefix="tdm_restore_"))
    items = []
    if manifest.exists():
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
            items = list(data.get("files", [])) + list(data.get("dirs", []))
        except Exception:
            items = []
    if not items:
        items = ["main.py", "models.py", "downloader.py", "gui.py", "speedtest.py",
                 "rawhttp.py", "mirror.py", "sources.py",
                 "requirements.txt", "tests"]
    restored = 0
    for item in items:
        s = src / item
        if not s.exists():
            continue
        dst = tmp / item
        dst.parent.mkdir(parents=True, exist_ok=True)
        if s.is_dir():
            shutil.copytree(s, dst, dirs_exist_ok=True)
        else:
            shutil.copy2(s, dst)
        restored += 1
    print(f"\n恢复源码到: {tmp}  ({restored} 项)")

    # 跑测试
    print("\n--- 运行测试 ---")
    r = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests"],
                       cwd=str(tmp), capture_output=True, text=True, timeout=180)
    tail = (r.stdout + r.stderr).strip().splitlines()[-3:]
    print("\n".join(tail))
    tests_ok = "OK" in (r.stdout + r.stderr)

    # 启动 GUI（3 秒后杀掉）
    print("\n--- 启动 GUI ---")
    p = subprocess.Popen([sys.executable, "main.py"], cwd=str(tmp),
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        p.wait(timeout=8)
        gui_ok = False
        out = p.stdout.read() if p.stdout else ""
        if out.strip():
            print("GUI 异常输出:", out[:500])
    except subprocess.TimeoutExpired:
        gui_ok = True          # 仍在运行 = 启动成功
        p.terminate()
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()

    shutil.rmtree(tmp, ignore_errors=True)
    print("\n" + "=" * 50)
    print(f"测试通过 : {'YES' if tests_ok else 'NO'}")
    print(f"GUI 启动 : {'YES' if gui_ok else 'NO'}")
    print("=" * 50)
    return 0 if (tests_ok and gui_ok) else 1


if __name__ == "__main__":
    sys.exit(main())
