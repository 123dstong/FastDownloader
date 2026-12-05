"""生成免安装便携版 zip（把 dist\\FastDownloader 整个目录打包 + 说明文件）。"""
import shutil
import sys
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
DIST = HERE / "dist" / "FastDownloader"
OUT_DIR = HERE / "dist"
VERSION = "1.0.0"
ZIP = OUT_DIR / f"FastDownloader-{VERSION}-portable.zip"

README = """FastDownloader {ver} - 便携版（免安装）
========================================

使用方法
--------
1. 解压到任意目录（建议路径不含中文/空格）
2. 双击 FastDownloader.exe 启动
3. 首次启动会自检运行环境；如提示缺少依赖，按提示操作

命令行下载（可选）
------------------
  FastDownloader.exe --download <URL> [保存目录] [连接数]
  例: FastDownloader.exe --download https://example.com/a.zip D:\\dl 64

数据存放位置
------------
  设置   : %APPDATA%\\FastDownloader\\settings.json
  任务   : %APPDATA%\\FastDownloader\\tasks.json
  日志   : %APPDATA%\\FastDownloader\\启动错误.log

卸载
----
直接删除本文件夹即可（%APPDATA%\\FastDownloader 下的配置可保留或一并删除）。

版本: {ver}
""".format(ver=VERSION)


def main() -> int:
    if not DIST.exists():
        print("[ERROR] 未找到 dist\\FastDownloader，请先运行: python build.py")
        return 1
    if ZIP.exists():
        ZIP.unlink()
    # ⚠ 把「使用说明.txt」也放到 dist 目录里 —— 安装包会把它装进
    #    程序目录（Inno Setup 的 [Files] 里引用了它）。
    #    ⚠ 不能改名为 README.md —— Tcl/Tk 的 _internal 里也有个 README，
    #    同名会在安装时冲突（用户遇到过安装报错）。
    note = DIST / "使用说明.txt"
    note.write_text(README, encoding="utf-8")
    try:
        with zipfile.ZipFile(ZIP, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
            for f in DIST.rglob("*"):
                if f.is_file():
                    zf.write(f, f.relative_to(DIST.parent))
            zf.writestr("使用说明.txt", README)
    finally:
        # zip 里已经有一份了，dist 里的这份留给安装包用
        pass
    size = ZIP.stat().st_size / 1e6
    print(f"[OK] {ZIP}  ({size:.1f} MB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
