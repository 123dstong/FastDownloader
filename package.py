"""一键打包：生成安装包 + 便携版 zip。

用法:
    python package.py            # 完整打包（exe + 安装包 + 便携版）
    python package.py --skip-installer   # 只做 exe + 便携版（不装 Inno Setup 也能用）
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
VERSION = "1.0.0"


def run(cmd, cwd=None, desc=""):
    print(f"\n>>> {desc or ' '.join(map(str, cmd))}")
    r = subprocess.run(cmd, cwd=str(cwd or HERE), shell=isinstance(cmd, str))
    if r.returncode != 0:
        print(f"[ERROR] {desc} failed (code {r.returncode})")
        return False
    return True


def find_iscc():
    cands = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Inno Setup 6" / "ISCC.exe",
        Path(r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe"),
        Path(r"C:\Program Files\Inno Setup 6\ISCC.exe"),
    ]
    for c in cands:
        if c.exists():
            return str(c)
    return None


def main() -> int:
    print("=" * 60)
    print(f" FastDownloader v{VERSION} - 打包")
    print("=" * 60)

    # 1) 图标
    if not run([sys.executable, "make_icon.py"], desc="生成图标"):
        return 1

    # 2) PyInstaller 打包 exe
    if not run([sys.executable, "-u", "build.py"], desc="PyInstaller 打包 exe"):
        return 1

    # 3) 便携版 zip
    if not run([sys.executable, "-u", "make_portable.py"], desc="生成便携版 zip"):
        return 1

    # 4) 安装包（需要 Inno Setup）
    if "--skip-installer" in sys.argv:
        print("\n[SKIP] 安装包（--skip-installer）")
    else:
        iscc = find_iscc()
        if not iscc:
            print("\n[WARN] 未找到 Inno Setup (ISCC.exe)，跳过安装包。")
            print("       安装: winget install JRSoftware.InnoSetup")
        else:
            if not run([iscc, "FastDownloader.iss"], desc="编译安装包"):
                return 1

    # 5) 汇总
    print("\n" + "=" * 60)
    print(" 产物:")
    print("=" * 60)
    for p in sorted((HERE / "dist").glob("*")):
        if p.is_file():
            print(f"  {p.name:42s} {p.stat().st_size/1e6:8.1f} MB")
    exe_dir = HERE / "dist" / "FastDownloader"
    if exe_dir.exists():
        total = sum(f.stat().st_size for f in exe_dir.rglob("*") if f.is_file())
        print(f"  {str(exe_dir.relative_to(HERE)):42s} {total/1e6:8.1f} MB  (免安装目录)")
    for p in sorted((HERE / "installer").glob("*.exe")):
        print(f"  {str(p.relative_to(HERE)):42s} {p.stat().st_size/1e6:8.1f} MB  (安装包)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
