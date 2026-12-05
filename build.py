"""PyInstaller 打包脚本：生成免安装的 Windows 便携版 exe。

用法:
    python build.py            # 打包 GUI（dist/FastDownloader/FastDownloader.exe）
    python build.py --onefile  # 单文件版（启动慢，但只有一个 exe）
    python build.py --console  # 保留控制台窗口（便于看错误）
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
NAME = "FastDownloader"
ICON = HERE / "build" / "icon.ico"       # 可选，没有也能打包


def clean() -> None:
    # 注意：只清理 build/work，保留 build/icon.ico（Inno Setup 脚本会引用）
    p = HERE / "build" / "work"
    if p.exists():
        shutil.rmtree(p, ignore_errors=True)
    dist = HERE / "dist" / NAME
    if dist.exists():
        shutil.rmtree(dist, ignore_errors=True)
    spec = HERE / f"{NAME}.spec"
    if spec.exists():
        spec.unlink()


def build(onefile: bool = False, console: bool = False) -> int:
    clean()
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean",
        "--name", NAME,
        "--distpath", str(HERE / "dist"),
        "--workpath", str(HERE / "build" / "work"),
        "--specpath", str(HERE / "build"),
        "--hidden-import", "requests",
        "--hidden-import", "urllib3",
        # 本项目的原生引擎与选源模块
        "--hidden-import", "rawhttp",
        "--hidden-import", "mirror",
        "--hidden-import", "sources",
        # 网盘直链解析模块
        "--hidden-import", "netdisk",
        "--hidden-import", "netdisk_cookies",
        # 浏览器 Cookie 自动读取（cryptography 用于 AES-GCM 解密）
        "--hidden-import", "browser_cookies",
        "--hidden-import", "cryptography.hazmat.primitives.ciphers.aead",
        # 弹浏览器登录网盘（CDP）
        "--hidden-import", "login_window",
        # 我的网盘（列文件 + 取直链 + 窗口）
        "--hidden-import", "mydrive",
        "--hidden-import", "mydrive_window",
        "--hidden-import", "mydrive_speed",
        # 排除用不到的大模块，减小体积
        "--exclude-module", "numpy",
        "--exclude-module", "pandas",
        "--exclude-module", "PyQt5",
        "--exclude-module", "PySide2",
        "--exclude-module", "matplotlib",
        "--exclude-module", "pytest",
        "--exclude-module", "IPython",
        "--exclude-module", "setuptools",
    ]
    if console:
        cmd.append("--console")
    else:
        cmd.append("--windowed")
    if onefile:
        cmd.append("--onefile")
    else:
        cmd.append("--onedir")
    if ICON.exists():
        cmd += ["--icon", str(ICON)]
    cmd.append(str(HERE / "main.py"))

    print(">>>", " ".join(cmd))
    r = subprocess.run(cmd, cwd=str(HERE))
    if r.returncode != 0:
        print("[ERROR] PyInstaller failed")
        return r.returncode

    out = HERE / "dist" / (f"{NAME}.exe" if onefile else NAME)
    print(f"[OK] built: {out}")
    return 0


if __name__ == "__main__":
    onefile = "--onefile" in sys.argv
    console = "--console" in sys.argv
    sys.exit(build(onefile=onefile, console=console))
