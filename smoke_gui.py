"""GUI 冒烟测试：真实创建窗口 + 打开各对话框 + 填网盘链接。

跑法: python smoke_gui.py
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

# Windows 控制台默认 GBK，强制 UTF-8 避免中文/符号打印失败
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import tkinter as tk

from downloader import Engine
from gui import AddTaskDialog, MainWindow, SettingsDialog


def main() -> int:
    tmp = Path(__file__).resolve().parent / "_smoke_data"
    tmp.mkdir(exist_ok=True)
    engine = Engine(data_dir=tmp)

    win = MainWindow(engine)
    win.update()
    print("[ok] 主窗口创建")

    dlg = AddTaskDialog(win, engine)
    dlg.update()
    # 粘贴一个百度分享链接（含提取码），看识别提示是否正确
    dlg.url_var.set("百度网盘分享 https://pan.baidu.com/s/13fTBd5tvk-6a7TdxsTaS_w 提取码: nsdp")
    dlg.update()
    dlg._detect()
    dlg.update()
    print("[ok] 识别提示:", dlg.netdisk_var.get())
    assert "百度网盘" in dlg.netdisk_var.get(), "网盘识别失败"
    assert "nsdp" in dlg.netdisk_var.get(), "提取码识别失败"

    dlg.url_var.set("https://pan.quark.cn/s/74a64097ae98")
    dlg._detect()
    dlg.update()
    print("[ok] 夸克识别:", dlg.netdisk_var.get())
    assert "夸克" in dlg.netdisk_var.get()

    dlg.url_var.set("https://example.com/file.zip")
    dlg._detect()
    dlg.update()
    print("[ok] 普通链接不误判:", repr(dlg.netdisk_var.get()))
    assert dlg.netdisk_var.get() == ""

    dlg.destroy()
    win.update()

    sdlg = SettingsDialog(win, engine)
    sdlg.update()
    print("[ok] 选项对话框创建（含网盘账号页签）")
    # 切到每个页签看看
    n = int(sdlg.tabs.index("end"))
    for i in range(n):
        sdlg.tabs.select(i)
        sdlg.update()
    print(f"[ok] {n} 个页签切换正常")
    # 网盘账号页签的 Cookie 导入按钮存在
    assert hasattr(sdlg, "_import_cookies"), "缺少 Cookie 导入功能"
    assert hasattr(sdlg, "_import_from_browser"), "缺少「从浏览器自动读取」功能"
    assert hasattr(sdlg, "_close_and_read"), "缺少「关闭浏览器后重试」功能"
    assert hasattr(sdlg, "netdisk_box"), "缺少网盘凭证输入框"
    print("[ok] Cookie 导入按钮 + 浏览器自动读取 + 凭证框就位")

    # 自动读取模块可用（只做结构检查，不读真实 Cookie 值）
    import browser_cookies as bc
    assert hasattr(bc, "scan_all") and hasattr(bc, "format_settings_lines")
    assert hasattr(bc, "close_browser") and hasattr(bc, "detect_browsers")
    infos = bc.detect_browsers()
    assert isinstance(infos, list)
    print(f"[ok] browser_cookies 模块就位（扫描到 {len(infos)} 个浏览器入口）")

    # 弹浏览器登录网盘模块（只做结构检查，不真的弹浏览器）
    import login_window as lw
    assert hasattr(lw, "login_in_browser") and hasattr(lw, "CDP")
    assert hasattr(lw, "WebSocket") and hasattr(lw, "SITES")
    assert "baidu" in lw.SITES
    assert lw.SITES["baidu"]["login"].startswith("https://")
    assert hasattr(sdlg, "_login_netdisk"), "缺少「登录网盘」功能"
    assert hasattr(win, "_login_netdisk"), "主窗口缺少「登录网盘」入口"
    print(f"[ok] login_window 模块就位（支持 {len(lw.SITES)} 个网盘）")
    sdlg.destroy()
    win.update()

    # 主窗口"网盘账号"按钮
    assert hasattr(win, "_netdisk_accounts"), "主窗口缺少网盘账号入口"
    assert hasattr(win, "_import_netdisk_from_browser"), "主窗口缺少一键自动读取入口"
    assert hasattr(win, "_login_netdisk"), "主窗口缺少一键登录网盘入口"
    print("[ok] 主窗口网盘账号入口 + 一键自动读取 + 一键登录就位")

    win.destroy()
    print("\nGUI 冒烟测试全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
