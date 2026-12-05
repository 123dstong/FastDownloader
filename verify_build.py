"""验证打包后的 exe 里网盘功能可用（启动 GUI + 跑识别逻辑）。"""
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
EXE = HERE / "dist" / "FastDownloader" / "FastDownloader.exe"

if not EXE.exists():
    print(f"[SKIP] exe 不存在: {EXE}")
    sys.exit(0)

print(f"测试: {EXE}")

# 1) 启动 GUI，3 秒后关掉（验证不闪退）
proc = subprocess.Popen([str(EXE)])
time.sleep(4)
alive = proc.poll() is None
print(f"[{'OK' if alive else 'FAIL'}] GUI 启动后仍在运行 (alive={alive})")
if alive:
    proc.terminate()
    try:
        proc.wait(timeout=8)
    except Exception:
        proc.kill()
else:
    print(f"     退出码: {proc.returncode}")
    sys.exit(1)

# 2) 验证 exe 里确实带上了「浏览器 Cookie 自动读取」模块和 cryptography
print("\n[INFO] 验证 exe 内含浏览器 Cookie 自动读取模块…")
r2 = subprocess.run([str(EXE), "--selftest-browser-cookies"],
                    capture_output=True, text=True, timeout=180,
                    encoding="utf-8", errors="replace")
out = (r2.stdout + r2.stderr).strip()
for line in out.splitlines():
    print("   ", line)
if r2.returncode != 0 or "[FAIL]" in out:
    print("[FAIL] exe 内缺 browser_cookies / cryptography")
    sys.exit(1)
print("[OK] exe 内 browser_cookies + cryptography 就位")

# 3) 跑测试套件（源码层面，验证逻辑没被改坏）
print("\n[INFO] 跑源码测试套件…")
r = subprocess.run(
    [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
    cwd=str(HERE), capture_output=True, text=True, timeout=300)
tail = (r.stdout + r.stderr).strip().splitlines()[-3:]
for line in tail:
    print("   ", line)
print("\n完成")
