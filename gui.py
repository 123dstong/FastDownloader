"""Tkinter 图形界面（仅标准库）。

布局参考 TDM Fast 的经典结构：
* 左侧工具栏：添加URL / 恢复 / 删除，分类过滤；
* 主区域：任务列表（文件名、大小、速度、剩余时间）；
* 详情对话框：下载状态 / 速度限制 / 下载完成选项三个页签。
"""
from __future__ import annotations

import os
import queue
import subprocess
import sys
import tkinter as tk
import traceback
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Optional

from downloader import DownloadEvent, Engine
from models import (
    AppSettings,
    DownloadTask,
    TaskStatus,
    human_eta,
    human_size,
    human_speed,
    sanitize_filename,
)

try:
    import netdisk
except Exception:  # pragma: no cover
    netdisk = None  # type: ignore

CATEGORIES = ["全部", "视频", "音乐", "程序", "压缩包", "文档", "其他"]


class MainWindow(tk.Tk):
    def __init__(self, engine: Engine):
        super().__init__()
        self.engine = engine
        self.events: "queue.Queue[DownloadEvent]" = queue.Queue()
        self.engine.on_event = self._on_event
        self._rows: dict[str, dict] = {}
        self._filter = tk.StringVar(value="全部")
        self._selected = tk.StringVar(value="")
        self._completed_seen: set[str] = set()

        self.title("FastDownloader - 多线程下载器")
        # ⚠ 窗口要够宽 —— 工具栏有 9 个按钮 + 全局限速输入框，
        #   宽度不够时右边的按钮会被挤出可视区（用户实际遇到过）。
        #   1292 是工具栏的实际请求宽度，留一点余量。
        self.geometry("1320x680")
        self.minsize(1160, 520)

        # Tk 回调里的异常默认只打到 stderr，界面会"卡住不动"像闪退。
        # 这里接管并弹窗提示，同时写日志。
        self.report_callback_exception = self._on_tk_error

        self._build_menu()
        self._build_styles()
        self._build_sidebar()
        self._build_main()
        self._build_statusbar()
        self._refresh_list()
        self.after(300, self._poll_events)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---------------- 异常兜底 ----------------
    def _on_tk_error(self, exc, val, tb) -> None:
        """界面回调出错时：写日志 + 弹窗，程序继续运行而不是假死。"""
        detail = "".join(traceback.format_exception(exc, val, tb))
        try:
            from models import app_data_dir
            log_dir = app_data_dir()
            with open(log_dir / "启动错误.log", "a", encoding="utf-8") as fh:
                fh.write(f"\n===== 界面异常 =====\n{detail}\n")
        except OSError:
            pass
        except Exception:
            try:
                log_dir = (Path(os.environ.get("APPDATA") or Path.home())
                           / "FastDownloader")
                log_dir.mkdir(parents=True, exist_ok=True)
                with open(log_dir / "启动错误.log", "a", encoding="utf-8") as fh:
                    fh.write(f"\n===== 界面异常 =====\n{detail}\n")
            except Exception:
                pass
        try:
            messagebox.showerror(
                "操作未完成",
                "发生了一个错误，操作已中止（程序仍在运行）。\n\n"
                + detail[-600:],
            )
        except Exception:
            pass
        self.status_text.set("发生错误，详情见 %APPDATA%\\FastDownloader\\启动错误.log")

    # ---------------- 样式 ----------------
    def _build_styles(self) -> None:
        style = ttk.Style(self)
        try:
            style.theme_use("vista")
        except Exception:
            try:
                style.theme_use("clam")
            except Exception:
                pass
        style.configure("Treeview", rowheight=26)
        style.configure("Accent.TButton", padding=(10, 6))
        style.configure("Header.TLabel", font=("Microsoft YaHei UI", 10, "bold"))

    # ---------------- 菜单 ----------------
    def _build_menu(self) -> None:
        menubar = tk.Menu(self)

        m_task = tk.Menu(menubar, tearoff=0)
        m_task.add_command(label="新建任务", accelerator="Ctrl+N", command=self._add_dialog)
        m_task.add_command(label="恢复所选", accelerator="F5", command=self._resume_selected)
        m_task.add_separator()
        m_task.add_command(label="退出", command=self._on_close)
        menubar.add_cascade(label="任务(T)", menu=m_task)

        m_file = tk.Menu(menubar, tearoff=0)
        m_file.add_command(label="打开所在目录", accelerator="Ctrl+O", command=self._open_folder)
        m_file.add_command(label="删除所选任务", accelerator="Del", command=self._delete_selected)
        menubar.add_cascade(label="文件(F)", menu=m_file)

        m_dl = tk.Menu(menubar, tearoff=0)
        m_dl.add_command(label="开始", accelerator="F1", command=self._start_selected)
        m_dl.add_command(label="暂停", accelerator="F2", command=self._pause_selected)
        m_dl.add_command(label="详情", accelerator="F3", command=self._show_detail)
        menubar.add_cascade(label="下载(D)", menu=m_dl)

        m_opt = tk.Menu(menubar, tearoff=0)
        m_opt.add_command(label="选项...", accelerator="Ctrl+S", command=self._settings_dialog)
        menubar.add_cascade(label="选项(O)", menu=m_opt)

        self.config(menu=menubar)
        self.bind("<Control-n>", lambda _e: self._add_dialog())
        self.bind("<F1>", lambda _e: self._start_selected())
        self.bind("<F2>", lambda _e: self._pause_selected())
        self.bind("<F3>", lambda _e: self._show_detail())
        self.bind("<F5>", lambda _e: self._resume_selected())
        self.bind("<Delete>", lambda _e: self._delete_selected())
        self.bind("<Control-s>", lambda _e: self._settings_dialog())

    # ---------------- 侧边栏 ----------------
    def _build_sidebar(self) -> None:
        side = tk.Frame(self, bg="#f0f3f7", width=180)
        side.pack(side=tk.LEFT, fill=tk.Y)
        side.pack_propagate(False)

        tk.Label(side, text="Fast Downloader", bg="#f0f3f7", fg="#1a4f9c",
                 font=("Microsoft YaHei UI", 13, "bold")).pack(pady=(14, 2))
        tk.Label(side, text="高速多线程下载器", bg="#f0f3f7", fg="#8a8a8a",
                 font=("Microsoft YaHei UI", 8)).pack()

        ttk.Separator(side).pack(fill=tk.X, padx=12, pady=10)

        self._side_buttons: list[ttk.Button] = []
        for text, cmd in (
            ("＋ 添加URL", self._add_dialog),
            ("▶ 恢复", self._resume_selected),
            ("■ 删除", self._delete_selected),
        ):
            btn = ttk.Button(side, text=text, command=cmd, style="Accent.TButton")
            btn.pack(fill=tk.X, padx=12, pady=3)
            self._side_buttons.append(btn)

        ttk.Separator(side).pack(fill=tk.X, padx=12, pady=10)
        tk.Label(side, text="类别", bg="#f0f3f7", anchor="w",
                 font=("Microsoft YaHei UI", 9, "bold")).pack(fill=tk.X, padx=16)

        for cat in CATEGORIES:
            radio = tk.Radiobutton(
                side, text=cat, value=cat, variable=self._filter,
                command=self._refresh_list, bg="#f0f3f7", anchor="w",
                activebackground="#f0f3f7", selectcolor="#f0f3f7",
                font=("Microsoft YaHei UI", 9),
            )
            radio.pack(fill=tk.X, padx=12)

    # ---------------- 主区域 ----------------
    def _build_main(self) -> None:
        main = tk.Frame(self)
        main.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

        bar = tk.Frame(main, bg="#f7f8fa")
        bar.pack(fill=tk.X)
        ttk.Button(bar, text="新建任务", command=self._add_dialog).pack(side=tk.LEFT, padx=8, pady=6)
        ttk.Button(bar, text="开始", command=self._start_selected).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar, text="暂停", command=self._pause_selected).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar, text="详情", command=self._show_detail).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar, text="打开目录", command=self._open_folder).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar, text="我的网盘",
                   command=self._my_drive).pack(side=tk.LEFT, padx=(12, 2))
        ttk.Button(bar, text="登录网盘",
                   command=self._login_netdisk).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar, text="自动读取",
                   command=self._import_netdisk_from_browser).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar, text="网盘账号",
                   command=self._netdisk_accounts).pack(side=tk.LEFT, padx=2)

        ttk.Label(bar, text="全局限速 (KB/s):").pack(side=tk.LEFT, padx=(16, 4))
        self.rate_var = tk.StringVar(value=str(self.engine.settings.max_rate_kb))
        entry = ttk.Entry(bar, textvariable=self.rate_var, width=8)
        entry.pack(side=tk.LEFT)
        entry.bind("<Return>", lambda _e: self._apply_rate())
        ttk.Button(bar, text="应用", command=self._apply_rate).pack(side=tk.LEFT, padx=4)

        columns = ("name", "size", "speed", "eta", "status")
        self.tree = ttk.Treeview(main, columns=columns, show="headings", selectmode="browse")
        heads = {
            "name": ("文件名", 380),
            "size": ("大小", 120),
            "speed": ("速度", 120),
            "eta": ("剩余时间", 110),
            "status": ("状态", 120),
        }
        for key, (title, width) in heads.items():
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, anchor="w" if key == "name" else "center")
        self.tree.pack(fill=tk.BOTH, expand=True, padx=8, pady=(0, 8))
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        self.tree.bind("<Double-1>", lambda _e: self._show_detail())

        self.scroll = ttk.Scrollbar(self.tree, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=self.scroll.set)

    def _build_statusbar(self) -> None:
        bar = tk.Frame(self, bg="#eef1f5", height=28)
        bar.pack(side=tk.BOTTOM, fill=tk.X)
        self.status_text = tk.StringVar(value="就绪")
        tk.Label(bar, textvariable=self.status_text, bg="#eef1f5", anchor="w",
                 font=("Segoe UI", 9)).pack(fill=tk.X, padx=10)

    # ---------------- 事件 ----------------
    def _on_event(self, ev: DownloadEvent) -> None:
        self.events.put(ev)

    def _poll_events(self) -> None:
        try:
            while True:
                ev = self.events.get_nowait()
                task = self.engine.tasks.get(ev.task_id)
                if not task:
                    continue
                # 终态保护：已完成/已取消的任务不再被过期事件回退状态
                if task.status in (TaskStatus.COMPLETED.value, TaskStatus.CANCELED.value):
                    continue
                # 进度只增不减，避免过期事件让进度条倒退
                task.downloaded = max(task.downloaded, ev.downloaded)
                task.total_size = ev.total_size
                task.speed = ev.speed
                task.eta = ev.eta
                task.status = ev.status
                if ev.error:
                    task.error = ev.error
                self._update_row(task)
                if ev.status == TaskStatus.COMPLETED.value:
                    self._on_complete(task)
        except queue.Empty:
            pass
        self._update_footer()
        self.after(300, self._poll_events)

    def _on_complete(self, task: DownloadTask) -> None:
        if task.id in self._completed_seen:
            return
        self._completed_seen.add(task.id)
        # 只保留仍存在的任务，避免集合无限增长
        if len(self._completed_seen) > 256:
            live = set(self.engine.tasks)
            self._completed_seen &= live
        self.engine.save_tasks()
        action = self.engine.settings.completion_action
        try:
            if action == "open_folder":
                self._reveal(task)
            elif action == "run_command" and self.engine.settings.completion_command:
                subprocess.Popen(self.engine.settings.completion_command, shell=True)
        except Exception:
            pass
        if self.engine.settings.play_sound_on_complete:
            try:
                sys.stdout.write("\a")
                sys.stdout.flush()
            except Exception:
                pass

    # ---------------- 列表 ----------------
    def _refresh_list(self) -> None:
        for item in self.tree.get_children():
            self.tree.delete(item)
        self._rows.clear()
        cat = self._filter.get()
        for task in self.engine.tasks.values():
            if cat != "全部" and task.category != cat:
                continue
            iid = self.tree.insert("", "end", iid=task.id)
            self._rows[task.id] = {"iid": iid}
            self._update_row(task)
        self._update_footer()

    def _update_row(self, task: DownloadTask) -> None:
        if task.id not in self._rows:
            return
        iid = self._rows[task.id]["iid"]
        if not self.tree.exists(iid):
            return
        name = task.filename or task.url
        # 网盘任务加个来源角标，方便一眼区分
        if task.netdisk and netdisk is not None:
            name = f"[{netdisk.provider_label(task.netdisk)}] {name}"
        size = f"{human_size(task.downloaded)} / {human_size(task.total_size)}" if task.total_size else human_size(task.downloaded)
        self.tree.item(iid, values=(
            name,
            size,
            human_speed(task.speed) if task.speed else "--",
            human_eta(task.eta),
            task.status_enum.label,
        ))

    def _update_footer(self) -> None:
        total = len(self.engine.tasks)
        active = sum(1 for t in self.engine.tasks.values() if t.is_active)
        speed = sum(t.speed for t in self.engine.tasks.values())
        self.status_text.set(
            f"{total} 个任务 | 进行中 {active} | 总速度 {human_speed(speed)} | 限速 "
            f"{self.engine.settings.max_rate_kb or '不限'} KB/s"
        )

    def _on_select(self, _event=None) -> None:
        sel = self.tree.selection()
        self._selected.set(sel[0] if sel else "")

    # ---------------- 操作 ----------------
    def _add_dialog(self) -> None:
        dlg = AddTaskDialog(self, self.engine)
        self.wait_window(dlg)

    def _start_selected(self) -> None:
        tid = self._selected.get()
        if tid:
            self.engine.start(tid)

    def _pause_selected(self) -> None:
        tid = self._selected.get()
        if tid:
            self.engine.pause(tid)

    def _resume_selected(self) -> None:
        tid = self._selected.get()
        if tid:
            self.engine.resume(tid)

    def _delete_selected(self) -> None:
        tid = self._selected.get()
        if not tid:
            return
        task = self.engine.tasks.get(tid)
        if task and messagebox.askyesno("删除任务", f"确定删除 {task.filename or task.url} ?"):
            self.engine.remove_task(tid, delete_files=False)
            self._refresh_list()

    def _apply_rate(self) -> None:
        try:
            value = int(self.rate_var.get() or 0)
        except ValueError:
            value = 0
        self.engine.set_rate_limit(value)
        self._update_footer()

    def _open_folder(self) -> None:
        tid = self._selected.get()
        task = self.engine.tasks.get(tid) if tid else None
        folder = task.save_dir if task else self.engine.settings.default_dir
        self._open_path(folder)

    @staticmethod
    def _open_path(path: str) -> None:
        try:
            if sys.platform.startswith("win"):
                os.startfile(path)  # noqa: S606
            elif sys.platform == "darwin":
                subprocess.Popen(["open", path])
            else:
                subprocess.Popen(["xdg-open", path])
        except Exception:
            pass

    def _reveal(self, task: DownloadTask) -> None:
        try:
            if sys.platform.startswith("win") and task.file_path.exists():
                subprocess.Popen(["explorer", "/select,", str(task.file_path)])
            else:
                self._open_path(task.save_dir)
        except Exception:
            pass

    def _show_detail(self) -> None:
        tid = self._selected.get()
        task = self.engine.tasks.get(tid) if tid else None
        if not task:
            messagebox.showinfo("详情", "请先选择一个任务")
            return
        DetailWindow(self, self.engine, task)

    def _settings_dialog(self) -> None:
        SettingsDialog(self, self.engine)

    def _netdisk_accounts(self) -> None:
        """直接打开「选项」的网盘账号页签。"""
        dlg = SettingsDialog(self, self.engine)
        try:
            for i in range(dlg.tabs.index("end")):
                if "网盘账号" in str(dlg.tabs.tab(i, "text")):
                    dlg.tabs.select(i)
                    break
        except Exception:
            pass
        self.wait_window(dlg)

    def _import_netdisk_from_browser(self) -> None:
        """工具栏快捷：直接从本机浏览器读网盘凭证（不用开选项页）。"""
        dlg = SettingsDialog(self, self.engine)
        try:
            for i in range(dlg.tabs.index("end")):
                if "网盘账号" in str(dlg.tabs.tab(i, "text")):
                    dlg.tabs.select(i)
                    break
        except Exception:
            pass
        try:
            dlg._import_from_browser()
            # 读到了才自动保存（没读到就保留原样）
            if dlg.netdisk_box.get("1.0", "end").strip():
                dlg._save()
        except Exception:
            pass
        self.wait_window(dlg)

    def _my_drive(self) -> None:
        """打开「我的网盘」—— 列自己网盘的文件，勾选后多线程下载。"""
        try:
            from mydrive_window import MyDriveWindow
        except Exception as exc:
            messagebox.showerror("失败", f"mydrive_window 模块不可用：\n{exc}")
            return
        MyDriveWindow(self, self.engine)

    def _login_netdisk(self) -> None:
        """工具栏快捷：弹浏览器登录网盘 → 抓到 cookie 直接存进设置。"""
        import threading

        try:
            import login_window
        except Exception as exc:
            messagebox.showerror("登录失败", f"login_window 模块不可用：\n{exc}")
            return

        # 选网盘
        pick = tk.Toplevel(self)
        pick.title("登录网盘")
        pick.transient(self)
        pick.geometry("420x460")
        frm = tk.Frame(pick, padx=14, pady=12)
        frm.pack(fill=tk.BOTH, expand=True)

        tk.Label(frm, text="选择要登录的网盘：",
                 font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w")
        tk.Label(frm, text=("会弹出一个浏览器窗口，在里面登录即可。\n"
                            "登录成功后自动获取 Cookie（含 HttpOnly），"
                            "窗口会自己关闭。\n"
                            "浏览器用独立的临时配置，不会影响你日常浏览器的登录态。"),
                 justify=tk.LEFT, wraplength=380,
                 font=("Microsoft YaHei UI", 9), foreground="#555").pack(
            anchor="w", pady=(4, 10))

        selected = tk.StringVar(value="baidu")
        for prov, info in login_window.SITES.items():
            tk.Radiobutton(frm, text=str(info.get("label", prov)), value=prov,
                           variable=selected, anchor="w",
                           font=("Microsoft YaHei UI", 10)).pack(
                fill=tk.X, pady=1)

        status = tk.StringVar(value="")
        tk.Label(frm, textvariable=status, foreground="#1a7f37",
                 font=("Microsoft YaHei UI", 9), wraplength=380,
                 justify=tk.LEFT).pack(anchor="w", fill=tk.X, pady=(8, 0))

        btns = tk.Frame(frm)
        btns.pack(fill=tk.X, pady=(10, 0))

        def start():
            prov = selected.get()
            pick.withdraw()

            def worker():
                def report(msg: str) -> None:
                    self.after(0, lambda m=msg: status.set(m))

                try:
                    res = login_window.login_in_browser(
                        prov, timeout=300.0, on_status=report)
                except Exception as exc:  # noqa: BLE001
                    self.after(0, lambda e=exc: self._login_done(
                        prov, None, f"登录出错：{e}", status, pick))
                    return
                self.after(0, lambda: self._login_done(
                    prov, res.cookies, res.message, status, pick))

            threading.Thread(target=worker, daemon=True).start()

        ttk.Button(btns, text="开始登录", command=start).pack(side=tk.RIGHT, padx=4)
        ttk.Button(btns, text="取消", command=pick.destroy).pack(side=tk.RIGHT)
        pick.bind("<Return>", lambda _e: start())

    def _login_done(self, provider: str, cookies: Optional[str],
                    message: str, status: tk.StringVar,
                    pick: tk.Toplevel) -> None:
        """登录结束：写进设置并保存。"""
        status.set(message)
        if not cookies:
            pick.deiconify()
            return
        # 更新 settings.netdisk_cookies（覆盖同网盘那一行）
        raw = self.engine.settings.netdisk_cookies or ""
        lines = [ln for ln in raw.splitlines()
                 if ln.strip() and not ln.strip().startswith(f"{provider}=")]
        lines.append(f"{provider}={cookies}")
        self.engine.settings.netdisk_cookies = "\n".join(lines)
        try:
            self.engine.save_settings()
        except Exception:
            pass
        pick.deiconify()
        messagebox.showinfo("登录成功", f"{message}\n\n已保存到设置，立即可用。")
        pick.destroy()

    def _on_close(self) -> None:
        self.engine.shutdown()
        self.destroy()


class AddTaskDialog(tk.Toplevel):
    def __init__(self, parent: MainWindow, engine: Engine):
        super().__init__(parent)
        self.engine = engine
        self.title("添加下载任务")
        self.transient(parent)
        self.resizable(False, False)

        frm = tk.Frame(self, padx=14, pady=12)
        frm.pack(fill=tk.BOTH, expand=True)

        tk.Label(frm, text="链接:").grid(row=0, column=0, sticky="w", pady=4)
        self.url_var = tk.StringVar()
        self.url_entry = ttk.Entry(frm, textvariable=self.url_var, width=58)
        self.url_entry.grid(row=0, column=1, columnspan=3, sticky="we", pady=4)
        self.url_entry.bind("<KeyRelease>", lambda _e: self._detect())

        # 网盘识别提示条
        self.netdisk_var = tk.StringVar(value="")
        self.netdisk_label = tk.Label(frm, textvariable=self.netdisk_var,
                                      foreground="#1a7f37", font=("Microsoft YaHei UI", 9))
        self.netdisk_label.grid(row=1, column=0, columnspan=4, sticky="w")

        tk.Label(frm, text="文件名:").grid(row=2, column=0, sticky="w", pady=4)
        self.name_var = tk.StringVar()
        ttk.Entry(frm, textvariable=self.name_var, width=58).grid(row=2, column=1, columnspan=3, sticky="we", pady=4)

        tk.Label(frm, text="保存到:").grid(row=3, column=0, sticky="w", pady=4)
        self.dir_var = tk.StringVar(value=engine.settings.default_dir)
        ttk.Entry(frm, textvariable=self.dir_var, width=46).grid(row=3, column=1, sticky="we")
        ttk.Button(frm, text="浏览...", command=self._browse).grid(row=3, column=2, padx=4)

        tk.Label(frm, text="连接数:").grid(row=4, column=0, sticky="w", pady=4)
        self.conn_var = tk.IntVar(value=engine.settings.default_connections)
        ttk.Spinbox(frm, from_=1, to=engine.settings.max_connections, textvariable=self.conn_var, width=8).grid(row=4, column=1, sticky="w")

        tk.Label(frm, text="分类:").grid(row=5, column=0, sticky="w", pady=4)
        self.cat_var = tk.StringVar(value="其他")
        ttk.Combobox(frm, textvariable=self.cat_var, values=CATEGORIES[1:], state="readonly", width=12).grid(row=5, column=1, sticky="w")

        self.resume_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(frm, text="断点续传", variable=self.resume_var).grid(row=6, column=1, sticky="w", pady=(4, 0))

        tk.Label(frm, text="镜像(可选):").grid(row=7, column=0, sticky="nw", pady=4)
        self.mirror_var = tk.StringVar(value="")
        ttk.Entry(frm, textvariable=self.mirror_var, width=58).grid(
            row=7, column=1, columnspan=3, sticky="we", pady=4)
        tk.Label(frm, text="多个镜像用逗号分隔（多镜像竞速可突破单源限速）",
                 foreground="#666", font=("Microsoft YaHei UI", 8)).grid(
            row=8, column=0, columnspan=4, sticky="w")

        btns = tk.Frame(frm)
        btns.grid(row=9, column=0, columnspan=4, sticky="e", pady=(14, 0))
        ttk.Button(btns, text="开始下载", command=self._submit).pack(side=tk.RIGHT, padx=4)
        ttk.Button(btns, text="取消", command=self.destroy).pack(side=tk.RIGHT)
        ttk.Button(btns, text="🌐 浏览器取直链…",
                   command=self._browser_fetch).pack(side=tk.RIGHT, padx=4)

        self.bind("<Return>", lambda _e: self._submit())
        self.after(100, lambda: self.focus_force())

    # ---- 浏览器取直链（百度等风控严的网盘走这条路）----
    def _browser_fetch(self) -> None:
        """弹浏览器登录 + 打开分享页 + 点下载，从浏览器手里拿直链。

        百度 web 端取直链要一整套动态参数（bdstoken/logid/sta_dx/…），
        手工拼容易 errno 2；让真实浏览器去点就不会错。
        """
        text = self.url_var.get().strip()
        if not text:
            messagebox.showwarning("提示", "请先粘贴分享链接")
            return
        if netdisk is None:
            messagebox.showerror("失败", "netdisk 模块不可用")
            return
        try:
            share = netdisk.identify(text)
        except Exception:
            messagebox.showerror("失败", "无法识别分享链接")
            return
        if not share.is_netdisk:
            messagebox.showwarning("提示", "这不是网盘分享链接")
            return
        try:
            import login_window
        except Exception as exc:
            messagebox.showerror("失败", f"login_window 模块不可用：\n{exc}")
            return

        import threading

        dlg = tk.Toplevel(self)
        dlg.title("浏览器取直链")
        dlg.transient(self)
        dlg.geometry("460x170")
        frm = tk.Frame(dlg, padx=14, pady=12)
        frm.pack(fill=tk.BOTH, expand=True)
        status = tk.StringVar(value="准备中…")
        tk.Label(frm, textvariable=status, wraplength=420, justify=tk.LEFT,
                 font=("Microsoft YaHei UI", 9)).pack(anchor="w", fill=tk.X)
        result = {"dlink": "", "cookies": "", "need_level": False}

        def report(msg: str) -> None:
            dlg.after(0, lambda m=msg: status.set(m))

        def worker() -> None:
            sess = login_window.BrowserSession(share.provider, on_status=report)
            try:
                if not sess.start():
                    dlg.after(0, lambda: messagebox.showerror(
                        "失败", "浏览器启动失败"))
                    return
                keys = tuple(login_window.SITES.get(share.provider, {})
                             .get("keys") or ("BDUSS",))
                if not sess.wait_login(300.0, keys):
                    dlg.after(0, lambda: messagebox.showwarning(
                        "提示", "等待登录超时"))
                    return
                dlink = sess.fetch_share_dlink(
                    share.share_url or text, share.code, wait=60.0,
                    filename=self.name_var.get().strip())
                result["dlink"] = dlink
                result["cookies"] = sess.cookie_string()
                result["need_level"] = sess._need_level
            except Exception as exc:  # noqa: BLE001
                dlg.after(0, lambda e=exc: messagebox.showerror(
                    "失败", f"取直链出错：{e}"))
            finally:
                sess.close()

        def finish() -> None:
            dlink = result.get("dlink")
            if not dlink and result.get("need_level"):
                pick_note = (
                    "百度对**普通会员**禁用了网页版下载"
                    "（下载按钮带 is-need-level 标记，点了不发请求）。\n\n"
                    "这不是软件的问题，是百度的会员策略。\n\n"
                    "可选做法：\n"
                    "  1. 升级百度网盘 SVIP 后再试\n"
                    "  2. 用百度网盘客户端下载（本软件仍能帮你解析文件列表）\n"
                    "  3. 换阿里云盘 / 夸克（填 refresh_token 后直链通常不限速）\n"
                    "  4. 蓝奏云分享完全免登录，直接就能下")
                dlg.after(0, lambda: messagebox.showinfo(
                    "该账号没有网页版下载权限", pick_note))
                dlg.destroy()
                return
            if not dlink:
                dlg.destroy()
                return
            # 把抓到的 cookie 存进设置（下次直接用）
            cookies = result.get("cookies")
            if cookies:
                raw = self.engine.settings.netdisk_cookies or ""
                lines = [ln for ln in raw.splitlines()
                         if ln.strip()
                         and not ln.strip().startswith(f"{share.provider}=")]
                lines.append(f"{share.provider}={cookies}")
                self.engine.settings.netdisk_cookies = "\n".join(lines)
                try:
                    self.engine.save_settings()
                except Exception:
                    pass
            status.set(f"✅ 拿到直链，长度 {len(dlink)}\n已保存登录态，正在添加任务…")
            self.url_var.set(dlink)
            self.name_var.set("")
            dlg.after(300, lambda: (dlg.destroy(), self._submit()))

        ttk.Button(frm, text="关闭", command=dlg.destroy).pack(
            side=tk.RIGHT, anchor="se", pady=(8, 0))
        threading.Thread(target=worker, daemon=True).start()

    # ---- 网盘识别 ----
    def _detect(self) -> None:
        """粘贴链接时自动识别网盘类型并提示。"""
        text = self.url_var.get().strip()
        if not text or netdisk is None:
            self.netdisk_var.set("")
            return
        try:
            share = netdisk.identify(text)
        except Exception:
            self.netdisk_var.set("")
            return
        if not share.is_netdisk:
            self.netdisk_var.set("")
            return
        label = netdisk.provider_label(share.provider)
        code = share.code
        if code:
            self.netdisk_var.set(f"已识别：{label}　提取码：{code}")
        else:
            self.netdisk_var.set(f"已识别：{label}　（未检测到提取码，可在链接后加 ?pwd=xxxx）")
        # 提取码还没填进链接 → 自动补上
        if code and "pwd=" not in text.lower() and share.provider == "baidu":
            if "?" in text:
                text = text + f"&pwd={code}"
            else:
                text = text + f"?pwd={code}"
            self.url_var.set(text)

    def _browse(self) -> None:
        folder = filedialog.askdirectory(initialdir=self.dir_var.get() or str(Path.home()))
        if folder:
            self.dir_var.set(folder)

    def _submit(self) -> None:
        text = self.url_var.get().strip()
        if not text:
            messagebox.showwarning("提示", "请输入链接")
            return
        directory = self.dir_var.get().strip() or self.engine.settings.default_dir
        filename = sanitize_filename(self.name_var.get().strip(), "")

        # 网盘链接：记录类型与提取码，实际解析在下载线程里做
        provider = ""
        share_code = ""
        share_url = ""
        url = text
        if netdisk is not None:
            try:
                share = netdisk.identify(text)
            except Exception:
                share = None
            if share is not None and share.is_netdisk:
                provider = share.provider
                share_code = share.code
                share_url = share.url
                url = share.url

        task = DownloadTask(
            url=url,
            filename=filename,
            save_dir=directory,
            connections=max(1, int(self.conn_var.get() or 1)),
            category=self.cat_var.get(),
            resume=bool(self.resume_var.get()),
            status=TaskStatus.QUEUED.value,
            netdisk=provider,
            share_code=share_code,
            share_url=share_url,
            mirrors=[m.strip() for m in self.mirror_var.get().replace(",", "\n").splitlines() if m.strip()],
        )
        self.engine.add_task(task)
        self.engine.start(task.id)
        self.destroy()
        parent = self.master
        if isinstance(parent, MainWindow):
            parent._refresh_list()


class DetailWindow(tk.Toplevel):
    """下载状态 / 速度限制 / 下载完成选项 三个页签。"""

    def __init__(self, parent: MainWindow, engine: Engine, task: DownloadTask):
        super().__init__(parent)
        self.engine = engine
        self.task = task
        self.title("下载状态")
        self.geometry("780x640")
        self.minsize(700, 520)
        self.transient(parent)

        self.tabs = ttk.Notebook(self)
        self.tabs.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)
        self._build_status_tab()
        self._build_speed_tab()
        self._build_finish_tab()
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.after(300, self._refresh)

    # ---- 页签 1: 下载状态 ----
    def _build_status_tab(self) -> None:
        tab = ttk.Frame(self.tabs, padding=12)
        self.tabs.add(tab, text="下载状态")

        self.url_var = tk.StringVar(value=self.task.url)
        tk.Label(tab, text="链接:", font=("Microsoft YaHei UI", 9)).grid(row=0, column=0, sticky="w")
        tk.Label(tab, textvariable=self.url_var, wraplength=640, justify="left").grid(row=0, column=1, sticky="w")

        self.info = tk.StringVar(value="")
        tk.Label(tab, textvariable=self.info, justify="left", font=("Microsoft YaHei UI", 9)).grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(10, 6))

        self.progress = ttk.Progressbar(tab, maximum=1000, mode="determinate")
        self.progress.grid(row=2, column=0, columnspan=2, sticky="ew", pady=6)
        self.pct_var = tk.StringVar(value="0%")
        tk.Label(tab, textvariable=self.pct_var, anchor="center").grid(row=3, column=0, columnspan=2, sticky="ew")

        # 各线程起始位置与进度可视化（对应原版分段条）
        bar_frame = ttk.LabelFrame(tab, text="各线程的起始位置以及下载进度", padding=4)
        bar_frame.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(10, 4))
        self.seg_canvas = tk.Canvas(bar_frame, height=26, highlightthickness=0, background="#f5f5f5")
        self.seg_canvas.pack(fill=tk.X)

        seg_frame = ttk.LabelFrame(tab, text="每个线程的下载明细", padding=6)
        seg_frame.grid(row=5, column=0, columnspan=2, sticky="nsew", pady=(6, 6))
        tab.rowconfigure(5, weight=1)
        self._seg_iids: dict[int, str] = {}

        cols = ("idx", "downloaded", "total", "speed", "state")
        self.seg_tree = ttk.Treeview(seg_frame, columns=cols, show="headings", height=12)
        for key, title, width in (
            ("idx", "N.", 50),
            ("downloaded", "已下载", 140),
            ("total", "大小", 140),
            ("speed", "速度", 120),
            ("state", "信息", 160),
        ):
            self.seg_tree.heading(key, text=title)
            self.seg_tree.column(key, width=width, anchor="center")
        self.seg_tree.pack(fill=tk.BOTH, expand=True)

        btns = tk.Frame(tab)
        btns.grid(row=6, column=0, columnspan=2, sticky="e", pady=(8, 0))
        ttk.Button(btns, text="暂停", command=lambda: self.engine.pause(self.task.id)).pack(side=tk.LEFT, padx=4)
        ttk.Button(btns, text="取消", command=lambda: self.engine.cancel(self.task.id)).pack(side=tk.LEFT, padx=4)

    # ---- 页签 2: 速度限制 ----
    def _build_speed_tab(self) -> None:
        tab = ttk.Frame(self.tabs, padding=12)
        self.tabs.add(tab, text="速度限制")

        tk.Label(tab, text="全局速度限制 (KB/s，0 = 不限速):").pack(anchor="w", pady=(0, 4))
        self.limit_var = tk.StringVar(value=str(self.engine.settings.max_rate_kb))
        ttk.Entry(tab, textvariable=self.limit_var, width=14).pack(anchor="w")

        ttk.Separator(tab).pack(fill=tk.X, pady=14)
        tk.Label(tab, text="本任务连接数:", font=("Microsoft YaHei UI", 9)).pack(anchor="w")
        self.conn_var = tk.IntVar(value=self.task.connections)
        ttk.Spinbox(tab, from_=1, to=self.engine.settings.max_connections,
                    textvariable=self.conn_var, width=10, command=self._apply_conn).pack(anchor="w", pady=4)

        tk.Label(tab, text="提示：连接数越多，总速度通常越高（默认 64，可到 256）；", foreground="#666").pack(anchor="w", pady=(10, 0))
        tk.Label(tab, text="限速源建议 32~64 连接；不限速的高速源建议 8~32 连接。", foreground="#666").pack(anchor="w")

        ttk.Button(tab, text="保存", command=self._apply).pack(anchor="e", pady=(16, 0))

    # ---- 页签 3: 下载完成选项 ----
    def _build_finish_tab(self) -> None:
        tab = ttk.Frame(self.tabs, padding=12)
        self.tabs.add(tab, text="下载完成选项")

        tk.Label(tab, text="下载完成后:", font=("Microsoft YaHei UI", 9)).pack(anchor="w")
        self.action_var = tk.StringVar(value=self.engine.settings.completion_action)
        for label, value in (("不执行任何操作", "none"), ("仅提示", "notify"),
                             ("打开所在文件夹", "open_folder"), ("运行指定命令", "run_command")):
            ttk.Radiobutton(tab, text=label, value=value, variable=self.action_var).pack(anchor="w")

        tk.Label(tab, text="命令:", font=("Microsoft YaHei UI", 9)).pack(anchor="w", pady=(10, 0))
        self.cmd_var = tk.StringVar(value=self.engine.settings.completion_command)
        ttk.Entry(tab, textvariable=self.cmd_var, width=52).pack(anchor="w")

        self.sound_var = tk.BooleanVar(value=self.engine.settings.play_sound_on_complete)
        ttk.Checkbutton(tab, text="完成时播放提示音", variable=self.sound_var).pack(anchor="w", pady=(10, 0))

        ttk.Button(tab, text="保存", command=self._apply).pack(anchor="e", pady=(16, 0))

    # ---- 保存 ----
    def _apply(self) -> None:
        try:
            limit = int(self.limit_var.get() or 0)
        except ValueError:
            limit = 0
        self.engine.set_rate_limit(limit)
        self.engine.settings.completion_action = self.action_var.get()
        self.engine.settings.completion_command = self.cmd_var.get()
        self.engine.settings.play_sound_on_complete = bool(self.sound_var.get())
        self.engine.save_settings()
        self._apply_conn()
        self.destroy()

    def _apply_conn(self) -> None:
        try:
            self.task.connections = max(1, min(int(self.conn_var.get() or 1), self.engine.settings.max_connections))
        except (ValueError, tk.TclError):
            pass
        self.engine.save_tasks()

    def _draw_segment_bar(self) -> None:
        """绘制各线程起始位置与进度的分段条（对应原版可视化）。"""
        canvas = self.seg_canvas
        if not canvas.winfo_exists():
            return
        canvas.delete("all")
        task = self.task
        total = task.total_size or 0
        if total <= 0 or not task.segments:
            return
        w = canvas.winfo_width()
        h = canvas.winfo_height() or 26
        if w < 20:  # 首帧尚未完成布局，下一轮再画
            return
        for seg in task.segments:
            x0 = seg.start / total * w
            x1 = (seg.end + 1) / total * w
            canvas.create_rectangle(x0, 2, x1, h - 2, fill="#e8e8e8", outline="#ffffff", width=0)
            if seg.downloaded > 0:
                frac = min(1.0, seg.downloaded / max(1, seg.length))
                color = "#2b8cf0" if seg.status == "downloading" else "#4caf50"
                canvas.create_rectangle(
                    x0, 2, max(x0 + 1.0, x0 + (x1 - x0) * frac), h - 2,
                    fill=color, outline="", width=0,
                )

    # ---- 刷新 ----
    def _refresh(self) -> None:
        if not self.winfo_exists():
            return
        task = self.task
        self.info.set(
            f"下载状态: {task.status_enum.label}\n"
            f"文件大小: {human_size(task.total_size)}\n"
            f"已经下载: {human_size(task.downloaded)}\n"
            f"传输速度: {human_speed(task.speed)}\n"
            f"剩余时间: {human_eta(task.eta)}\n"
            f"能否续传: {'能够' if task.supports_ranges else '不能'}"
        )
        self.progress["value"] = task.progress * 1000
        self.pct_var.set(f"{task.progress * 100:.1f}%")
        self.url_var.set(task.url)
        self._draw_segment_bar()

        # 原位更新分片行（避免整表删除重建造成闪烁）
        seen: set[int] = set()
        for seg in task.segments:
            values = self._seg_values(seg)
            iid = self._seg_iids.get(seg.index)
            if iid and self.seg_tree.exists(iid):
                self.seg_tree.item(iid, values=values)
            else:
                self._seg_iids[seg.index] = self.seg_tree.insert("", "end", values=values)
            seen.add(seg.index)
        for idx in [i for i in self._seg_iids if i not in seen]:
            self.seg_tree.delete(self._seg_iids.pop(idx))

        self.after(500, self._refresh)

    @staticmethod
    def _seg_values(seg) -> tuple:
        state = {
            "pending": "等待中",
            "downloading": "正在接收数据...",
            "done": "已完成",
            "failed": "失败: " + (seg.error or ""),
        }.get(seg.status, seg.status)
        return (
            seg.index + 1,
            human_size(seg.downloaded),
            human_size(seg.length),
            human_speed(seg.speed),
            state,
        )


class SettingsDialog(tk.Toplevel):
    """全局设置：下载 / 网络 / 代理 / 完成选项。"""

    def __init__(self, parent: MainWindow, engine: Engine):
        super().__init__(parent)
        self.engine = engine
        self.settings = engine.settings
        self.title("选项")
        # ⚠ 窗口要够宽 —— 「网盘账号」页签有一排按钮（登录/自动读取/粘贴/清空），
        #   固定 560 宽会把右边按钮截断（用户实际遇到过）。
        self.geometry("700x620")
        self.minsize(700, 560)
        self.transient(parent)
        self.resizable(True, True)

        frm = tk.Frame(self, padx=14, pady=12)
        frm.pack(fill=tk.BOTH, expand=True)

        self.tabs = ttk.Notebook(frm)
        self.tabs.pack(fill=tk.BOTH, expand=True)
        self._build_download_tab()
        self._build_network_tab()
        self._build_netdisk_tab()
        self._build_proxy_tab()
        self._build_finish_tab()

        btns = tk.Frame(frm)
        btns.pack(fill=tk.X, pady=(12, 0))
        ttk.Button(btns, text="保存", command=self._save).pack(side=tk.RIGHT, padx=4)
        ttk.Button(btns, text="取消", command=self.destroy).pack(side=tk.RIGHT, padx=4)
        ttk.Button(btns, text="恢复默认", command=self._reset).pack(side=tk.LEFT, padx=4)

        self.bind("<Return>", lambda _e: self._save())
        self.after(100, lambda: self.focus_force())

    # ---- 页签: 下载 ----
    def _build_download_tab(self) -> None:
        tab = ttk.Frame(self.tabs, padding=12)
        self.tabs.add(tab, text="下载")

        self.default_dir_var = tk.StringVar(value=self.settings.default_dir)
        self.default_conn_var = tk.IntVar(value=self.settings.default_connections)
        self.max_conn_var = tk.IntVar(value=self.settings.max_connections)
        self.concurrent_var = tk.IntVar(value=self.settings.max_concurrent_tasks)
        self.chunk_var = tk.IntVar(value=self.settings.chunk_size_kb)
        self.timeout_var = tk.IntVar(value=self.settings.socket_timeout)
        self.retry_var = tk.IntVar(value=self.settings.retry_count)

        rows = [
            ("默认保存目录:", self.default_dir_var, None, 42),
            ("默认连接数:", self.default_conn_var, (1, self.settings.max_connections), 10),
            ("最大连接数:", self.max_conn_var, (1, 512), 10),
            ("同时下载任务数:", self.concurrent_var, (1, 16), 10),
            ("读取块上限 (KB):", self.chunk_var, (16, 4096), 10),
            ("连接/读取超时 (秒):", self.timeout_var, (5, 600), 10),
            ("分片失败重试次数:", self.retry_var, (0, 20), 10),
        ]
        for i, (label, var, rng, width) in enumerate(rows):
            tk.Label(tab, text=label, font=("Microsoft YaHei UI", 9)).grid(
                row=i, column=0, sticky="w", pady=4)
            if rng:
                ttk.Spinbox(tab, from_=rng[0], to=rng[1], textvariable=var,
                            width=width).grid(row=i, column=1, sticky="w")
            else:
                ttk.Entry(tab, textvariable=var, width=width).grid(row=i, column=1, sticky="w")
        ttk.Button(tab, text="浏览...", command=self._browse_dir).grid(
            row=0, column=2, sticky="w", padx=4)

        self.verify_var = tk.BooleanVar(value=self.settings.verify_ssl)
        ttk.Checkbutton(tab, text="验证 SSL 证书", variable=self.verify_var).grid(
            row=len(rows), column=0, columnspan=2, sticky="w", pady=(8, 0))

        tk.Label(tab, text="提示：连接数越多总速度越高；限速源建议 32~64，",
                 foreground="#666", font=("Microsoft YaHei UI", 8)).grid(
            row=len(rows) + 1, column=0, columnspan=3, sticky="w", pady=(12, 0))
        tk.Label(tab, text="不限速的高速源建议 8~32（连接过多反而会被服务器限流）。",
                 foreground="#666", font=("Microsoft YaHei UI", 8)).grid(
            row=len(rows) + 2, column=0, columnspan=3, sticky="w")

    # ---- 页签: 网络 ----
    def _build_network_tab(self) -> None:
        tab = ttk.Frame(self.tabs, padding=12)
        self.tabs.add(tab, text="网络")

        self.rate_var = tk.StringVar(value=str(self.settings.max_rate_kb))
        self.user_agent_var = tk.StringVar(value=self.settings.user_agent)
        self.native_var = tk.BooleanVar(value=self.settings.native_engine)
        self.auto_pick_var = tk.BooleanVar(value=self.settings.auto_pick_source)
        self.mirror_var = tk.StringVar(value=self.settings.mirror_urls)
        self.mirror_threads_var = tk.IntVar(value=self.settings.mirror_threads)
        self.mirror_blocks_var = tk.IntVar(value=self.settings.mirror_blocks)

        tk.Label(tab, text="全局限速 (KB/s，0 = 不限速):",
                 font=("Microsoft YaHei UI", 9)).grid(row=0, column=0, sticky="w", pady=4)
        ttk.Entry(tab, textvariable=self.rate_var, width=14).grid(row=0, column=1, sticky="w")

        tk.Label(tab, text="User-Agent:", font=("Microsoft YaHei UI", 9)).grid(
            row=1, column=0, sticky="w", pady=4)
        ttk.Entry(tab, textvariable=self.user_agent_var, width=52).grid(
            row=1, column=1, sticky="w")

        ttk.Checkbutton(tab, text="使用原生套接字引擎（零依赖，更快）",
                        variable=self.native_var).grid(
            row=2, column=1, sticky="w", pady=(10, 0))

        ttk.Checkbutton(tab, text="多源时自动测速选最快的源",
                        variable=self.auto_pick_var).grid(
            row=3, column=1, sticky="w", pady=(4, 0))

        ttk.Separator(tab).grid(row=4, column=0, columnspan=3, sticky="ew", pady=14)

        tk.Label(tab, text="多镜像加速（每行一个 URL，可留空）:",
                 font=("Microsoft YaHei UI", 9)).grid(row=5, column=0, sticky="nw", pady=4)
        mirror_box = tk.Text(tab, height=5, width=52)
        mirror_box.grid(row=4, column=1, sticky="w")
        if self.settings.mirror_urls:
            mirror_box.insert("1.0", self.settings.mirror_urls)
        self.mirror_box = mirror_box

        tk.Label(tab, text="每镜像线程数:", font=("Microsoft YaHei UI", 9)).grid(
            row=5, column=0, sticky="w", pady=4)
        ttk.Spinbox(tab, from_=1, to=64, textvariable=self.mirror_threads_var,
                     width=10).grid(row=5, column=1, sticky="w")

        tk.Label(tab, text="竞速切块数:", font=("Microsoft YaHei UI", 9)).grid(
            row=6, column=0, sticky="w", pady=4)
        ttk.Spinbox(tab, from_=8, to=2048, textvariable=self.mirror_blocks_var,
                     width=10).grid(row=6, column=1, sticky="w")

        tk.Label(tab, text="多镜像可突破单源限速：各镜像同时拉取同一文件的不同区间。",
                 foreground="#666", font=("Microsoft YaHei UI", 8)).grid(
            row=7, column=0, columnspan=3, sticky="w", pady=(10, 0))

        self.stats_var = tk.BooleanVar(value=self.settings.usage_stats)
        ttk.Checkbutton(tab, text="发送使用统计", variable=self.stats_var).grid(
            row=8, column=1, sticky="w", pady=(10, 0))

    # ---- 页签: 网盘账号 ----
    def _build_netdisk_tab(self) -> None:
        tab = ttk.Frame(self.tabs, padding=12)
        self.tabs.add(tab, text="网盘账号")

        tk.Label(tab, text="网盘凭证（每行一条，可留空）:",
                 font=("Microsoft YaHei UI", 9)).grid(row=0, column=0, sticky="nw", pady=4)
        box = tk.Text(tab, height=9, width=58)
        box.grid(row=0, column=1, sticky="w")
        if self.settings.netdisk_cookies:
            box.insert("1.0", self.settings.netdisk_cookies)
        self.netdisk_box = box

        # 快捷导入按钮 —— ⚠ 单独占一整行（4 个按钮挤在一行会被截断）
        btns = tk.Frame(tab)
        btns.grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Button(btns, text="🔑 登录网盘…",
                   command=self._login_netdisk).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(btns, text="📂 从浏览器自动读取",
                   command=self._import_from_browser).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(btns, text="粘贴 Cookie…",
                   command=self._import_cookies).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(btns, text="清空",
                   command=self._clear_cookies).pack(side=tk.LEFT)

        # 第二行：我的网盘（下载自己网盘的文件）
        btns2 = tk.Frame(tab)
        btns2.grid(row=2, column=0, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Button(btns2, text="🗂 打开我的网盘（下载自己网盘的文件）",
                   command=self._my_drive).pack(side=tk.LEFT)

        tk.Label(tab, text="格式（等号后是凭证内容）:",
                 foreground="#666", font=("Microsoft YaHei UI", 8)).grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(12, 0))
        examples = [
            "baidu=BDUSS=xxxx; STOKEN=xxxx",
            "quark=__pus=xxxx",
            "uc=__pus=xxxx",
            "aliyun=refresh_token=xxxx",
            "123pan=authorization=Bearer xxxx",
        ]
        for i, text in enumerate(examples):
            tk.Label(tab, text=text, foreground="#555",
                     font=("Consolas", 8)).grid(row=4 + i, column=0, columnspan=2, sticky="w")

        tk.Label(tab, text="解析超时 (秒):", font=("Microsoft YaHei UI", 9)).grid(
            row=len(examples) + 4, column=0, sticky="w", pady=(12, 4))
        self.netdisk_timeout_var = tk.IntVar(value=self.settings.netdisk_timeout)
        ttk.Spinbox(tab, from_=5, to=120, textvariable=self.netdisk_timeout_var,
                    width=10).grid(row=len(examples) + 4, column=1, sticky="w")

        tk.Label(tab, text="支持: 百度 / 阿里云盘 / 夸克 / UC / 迅雷 / 蓝奏 / 123云盘 / 移动云盘 / 天翼云盘",
                 foreground="#1a7f37", font=("Microsoft YaHei UI", 9)).grid(
            row=len(examples) + 5, column=0, columnspan=2, sticky="w", pady=(10, 0))
        tk.Label(tab, text="免登录可解析: 百度(列表) / 阿里(列表) / 123云盘 / 蓝奏云",
                 foreground="#666", font=("Microsoft YaHei UI", 8)).grid(
            row=len(examples) + 6, column=0, columnspan=2, sticky="w")
        tk.Label(tab, text="取直链多数需登录态：点「从浏览器自动读取」免手动复制，或填上面的凭证。",
                 foreground="#666", font=("Microsoft YaHei UI", 8)).grid(
            row=len(examples) + 7, column=0, columnspan=2, sticky="w")
        tk.Label(tab, text="提示：浏览器运行时 Cookie 库被独占锁定，读取前请先退出该浏览器"
                           "（界面可一键关闭后重读）。",
                 foreground="#666", font=("Microsoft YaHei UI", 8)).grid(
            row=len(examples) + 8, column=0, columnspan=2, sticky="w")

    def _my_drive(self) -> None:
        """打开「我的网盘」—— 列自己网盘的文件，勾选后多线程下载。"""
        try:
            from mydrive_window import MyDriveWindow
        except Exception as exc:
            messagebox.showerror("失败", f"mydrive_window 模块不可用：\n{exc}")
            return
        MyDriveWindow(self, self.engine)

    def _login_netdisk(self) -> None:
        """弹浏览器让用户登录网盘 → 自动抓 Cookie 填进配置框。

        用独立临时配置目录启动浏览器，不碰用户日常浏览器的登录态；
        cookie 通过 CDP 明文读取（含 HttpOnly），不用解密浏览器数据库。
        """
        try:
            import login_window
        except Exception as exc:
            messagebox.showerror("登录失败", f"login_window 模块不可用：\n{exc}")
            return

        # --- 选网盘 ---
        pick = tk.Toplevel(self)
        pick.title("登录网盘")
        pick.transient(self)
        pick.geometry("420x460")
        frm = tk.Frame(pick, padx=14, pady=12)
        frm.pack(fill=tk.BOTH, expand=True)

        tk.Label(frm, text="选择要登录的网盘：",
                 font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w")
        tk.Label(frm, text=("会弹出一个浏览器窗口，在里面登录即可。\n"
                            "登录成功后自动获取 Cookie（含 HttpOnly），"
                            "窗口会自己关闭。\n"
                            "浏览器用独立的临时配置，不会影响你日常浏览器的登录态。"),
                 justify=tk.LEFT, wraplength=380,
                 font=("Microsoft YaHei UI", 9), foreground="#555").pack(
            anchor="w", pady=(4, 10))

        selected = tk.StringVar(value="baidu")
        sites = login_window.SITES
        for prov, info in sites.items():
            label = str(info.get("label", prov))
            tk.Radiobutton(frm, text=label, value=prov,
                           variable=selected, anchor="w",
                           font=("Microsoft YaHei UI", 10)).pack(
                fill=tk.X, pady=1)

        status = tk.StringVar(value="")
        tk.Label(frm, textvariable=status, foreground="#1a7f37",
                 font=("Microsoft YaHei UI", 9), wraplength=380,
                 justify=tk.LEFT).pack(anchor="w", fill=tk.X, pady=(8, 0))

        btns = tk.Frame(frm)
        btns.pack(fill=tk.X, pady=(10, 0))

        def start():
            prov = selected.get()
            pick.withdraw()
            self._run_netdisk_login(prov, status, pick)

        ttk.Button(btns, text="开始登录", command=start).pack(side=tk.RIGHT, padx=4)
        ttk.Button(btns, text="取消", command=pick.destroy).pack(side=tk.RIGHT)
        pick.bind("<Return>", lambda _e: start())

    def _run_netdisk_login(self, provider: str, status: tk.StringVar,
                           pick: tk.Toplevel) -> None:
        """后台跑登录流程，界面显示进度。"""
        import threading

        try:
            import login_window
        except Exception as exc:
            pick.deiconify()
            messagebox.showerror("登录失败", str(exc))
            return

        def worker() -> None:
            def report(msg: str) -> None:
                # 从工作线程更新界面
                self.after(0, lambda m=msg: status.set(m))

            try:
                res = login_window.login_in_browser(
                    provider, timeout=300.0, on_status=report)
            except Exception as exc:  # noqa: BLE001
                self.after(0, lambda e=exc: self._login_finished(
                    provider, None, f"登录出错：{e}", status, pick))
                return
            self.after(0, lambda: self._login_finished(
                provider, res.cookies, res.message, status, pick))

        t = threading.Thread(target=worker, daemon=True)
        t.start()

    def _login_finished(self, provider: str, cookies: Optional[str],
                        message: str, status: tk.StringVar,
                        pick: tk.Toplevel) -> None:
        """登录结束：写配置框 + 提示。"""
        status.set(message)
        if cookies:
            current = self.netdisk_box.get("1.0", "end").strip()
            lines = [ln for ln in current.splitlines()
                     if ln.strip() and not ln.strip().startswith(f"{provider}=")]
            lines.append(f"{provider}={cookies}")
            self.netdisk_box.delete("1.0", "end")
            self.netdisk_box.insert("1.0", "\n".join(lines))
            pick.deiconify()
            messagebox.showinfo(
                "登录成功",
                f"{message}\n\n已写入下方配置框，点「保存」即可生效。")
            pick.destroy()
        else:
            pick.deiconify()

    def _import_from_browser(self) -> None:
        """自动从本机浏览器读取网盘 Cookie —— 用户不需要手动复制任何东西。"""
        try:
            import browser_cookies
        except Exception as exc:
            messagebox.showerror("自动读取失败", f"browser_cookies 模块不可用：\n{exc}")
            return

        old = self.cget("cursor")
        self.configure(cursor="watch")
        self.update_idletasks()
        try:
            infos = browser_cookies.detect_browsers()
            results = browser_cookies.scan_all()
        except Exception as exc:
            self.configure(cursor=old)
            messagebox.showerror("自动读取失败", str(exc))
            return
        finally:
            self.configure(cursor=old)

        if not results:
            messagebox.showinfo("自动读取",
                                "没找到带 Cookie 库的浏览器。\n"
                                "（Chrome / Edge / Brave / 360 / QQ 浏览器等）")
            return

        ok = [r for r in results if r.ok]
        locked = [r for r in results if r.status == "locked"]

        # 全被锁 → 问用户要不要自动退出浏览器再读（这正是"完全独立"的关键一步）
        if not ok and locked and not getattr(self, "_auto_ck_retry", False):
            names = "、".join(r.browser for r in locked)
            if messagebox.askyesno(
                "浏览器正在运行",
                f"检测到 {names} 正在运行。\n\n"
                f"系统限制：浏览器运行时 Cookie 库被独占，任何程序都读不到。\n\n"
                f"是否自动退出这些浏览器，读取完 Cookie 后你再手动打开？\n"
                f"（只关这一个浏览器，不会动其它程序）",
                parent=self):
                procs = []
                for info in infos:
                    if any(info.name == r.browser for r in locked):
                        procs.extend(info.procs)
                self.after(200, lambda p=procs: self._close_and_read(p))
            return

        if not ok:
            detail = "\n".join(f"· {r.browser}：{r.detail}" for r in results
                               if r.detail)
            # 缺依赖要单独说清楚（否则用户只会看到"没读到"）
            no_dep = [r for r in results if r.status == "no_dep"]
            if no_dep:
                messagebox.showerror(
                    "自动读取失败",
                    "缺少解密依赖，无法读取浏览器 Cookie。\n\n"
                    + "\n".join(f"· {r.browser}：{r.detail}" for r in no_dep)
                    + "\n\n请在命令行执行：pip install cryptography")
                return
            messagebox.showinfo("自动读取", f"没有读到网盘凭证。\n\n{detail}")
            return

        # 合并进配置框（同网盘覆盖）
        lines_out = browser_cookies.format_settings_lines(results)
        current = self.netdisk_box.get("1.0", "end").strip()
        current_lines = [ln for ln in current.splitlines() if ln.strip()]
        for ln in lines_out.splitlines():
            prov = ln.partition("=")[0]
            current_lines = [x for x in current_lines
                             if not x.strip().startswith(f"{prov}=")]
            current_lines.append(ln)
        self.netdisk_box.delete("1.0", "end")
        self.netdisk_box.insert("1.0", "\n".join(current_lines))

        got = ", ".join(netdisk.provider_label(p)
                        for p in sorted(
                            {ln.partition("=")[0]
                             for ln in lines_out.splitlines()}))
        msg = [f"✅ 已自动读取：{got}", ""]
        for r in results:
            if r.ok:
                msg.append(f"· {r.browser}（{r.cookie_count} 条 cookie）"
                           + (f"：{r.detail}" if r.detail else ""))
            elif r.status == "no_netdisk":
                msg.append(f"· {r.browser}：读到 {r.cookie_count} 条，"
                           f"但没有网盘相关的")
            elif r.status not in ("not_installed",):
                msg.append(f"· {r.browser}：{r.detail}")
        # 提示是否拿到了"登录态"关键 cookie（决定能不能下直链）
        important = ("BDUSS", "STOKEN", "__pus", "access_token",
                     "refresh_token")
        have = []
        for ln in lines_out.splitlines():
            for part in ln.partition("=")[2].split("; "):
                name = part.partition("=")[0].strip()
                if name in important:
                    have.append(name)
        msg.append("")
        if have:
            msg.append("已拿到登录态关键凭证：" + "、".join(sorted(set(have)))
                       + "（可取直链）")
        else:
            msg.append("⚠ 只读到游客态 cookie，没有登录凭证"
                       "（BDUSS / __pus 等）—— 能列文件，但取不到直链。")
            msg.append("   请在对应网盘里登录一次（浏览器或客户端），"
                       "再点一次「自动读取」。")
        msg.append("已写入下方配置框，点「保存」即可生效。")
        messagebox.showinfo("自动读取", "\n".join(msg))

    def _close_and_read(self, procs: list) -> None:
        """关掉浏览器 → 等它释放文件锁 → 自动重试读取。"""
        old = self.cget("cursor")
        self.configure(cursor="watch")
        self.update_idletasks()
        try:
            import browser_cookies
            browser_cookies.close_browser(procs)
        except Exception as exc:
            self.configure(cursor=old)
            messagebox.showerror("关闭浏览器失败", str(exc))
            return
        finally:
            self.configure(cursor=old)
        self._retry_browser_read()

    def _retry_browser_read(self) -> None:
        """关闭浏览器后重试读取（只跑一次，避免死循环）。"""
        self._auto_ck_retry = True
        try:
            self._import_from_browser()
        finally:
            self._auto_ck_retry = False

    def _import_cookies(self) -> None:
        """粘贴浏览器 Cookie → 自动识别网盘 → 写进配置框。"""
        try:
            import netdisk_cookies
        except Exception:
            messagebox.showerror("导入失败", "netdisk_cookies 模块不可用")
            return

        dlg = tk.Toplevel(self)
        dlg.title("粘贴浏览器 Cookie")
        dlg.transient(self)
        dlg.geometry("620x420")
        frm = tk.Frame(dlg, padx=12, pady=10)
        frm.pack(fill=tk.BOTH, expand=True)

        tk.Label(frm, text=(
            "把浏览器里复制的整段 Cookie 粘贴到这里（不用整理格式）。\n\n"
            "⚠ 重要：夸克/UC 的关键 cookie（__pus）是 HttpOnly，\n"
            "   在 Console 执行 document.cookie 看不到它！\n"
            "   正确取法：F12 → Application(应用) → Cookies → https://pan.quark.cn\n"
            "   → 复制所有条目；或 Network → 任意请求 → Request Headers → 整条 Cookie。\n\n"
            "也支持：curl 命令 / JSON 导出 / 多行格式。"),
            justify=tk.LEFT, font=("Microsoft YaHei UI", 9)).pack(anchor="w")

        text = tk.Text(frm, height=10, width=72, wrap="none")
        text.pack(fill=tk.BOTH, expand=True, pady=(8, 4))

        status = tk.StringVar(value="")
        tk.Label(frm, textvariable=status, foreground="#666",
                 font=("Microsoft YaHei UI", 9), wraplength=580,
                 justify=tk.LEFT).pack(anchor="w", fill=tk.X)

        btns = tk.Frame(frm)
        btns.pack(fill=tk.X, pady=(8, 0))

        def do_import():
            raw = text.get("1.0", "end").strip()
            if not raw:
                status.set("请先粘贴 Cookie")
                return
            result = netdisk_cookies.import_cookies(raw)
            if not result:
                status.set("没识别出网盘 —— 请确认粘贴的是 Cookie 文本")
                return
            provider = next(iter(result))
            cookies = netdisk_cookies.parse_cookie_text(result[provider])
            diag = netdisk_cookies.diagnose(provider, cookies)

            # 追加到配置框（覆盖同网盘那一行）
            current = self.netdisk_box.get("1.0", "end").strip()
            lines = [ln for ln in current.splitlines()
                     if ln.strip() and not ln.strip().startswith(f"{provider}=")]
            lines.append(f"{provider}={result[provider]}")
            self.netdisk_box.delete("1.0", "end")
            self.netdisk_box.insert("1.0", "\n".join(lines))
            status.set(f"✅ 已识别 {netdisk.provider_label(provider)}\n{diag}")
            dlg.after(1500, dlg.destroy)

        ttk.Button(btns, text="识别并导入", command=do_import).pack(side=tk.RIGHT, padx=4)
        ttk.Button(btns, text="关闭", command=dlg.destroy).pack(side=tk.RIGHT)

        dlg.bind("<Return>", lambda _e: do_import())
        dlg.after(100, lambda: dlg.focus_force())

    def _clear_cookies(self) -> None:
        self.netdisk_box.delete("1.0", "end")

    # ---- 页签: 代理 ----
    def _build_proxy_tab(self) -> None:
        tab = ttk.Frame(self.tabs, padding=12)
        self.tabs.add(tab, text="代理")

        self.proxy_enabled_var = tk.BooleanVar(value=self.settings.proxy_enabled)
        self.proxy_type_var = tk.StringVar(value=self.settings.proxy_type)
        self.proxy_host_var = tk.StringVar(value=self.settings.proxy_host)
        self.proxy_port_var = tk.StringVar(value=self.settings.proxy_port)
        self.proxy_user_var = tk.StringVar(value=self.settings.proxy_user)
        self.proxy_pass_var = tk.StringVar(value=self.settings.proxy_pass)

        ttk.Checkbutton(tab, text="使用代理服务器", variable=self.proxy_enabled_var).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))

        tk.Label(tab, text="类型:", font=("Microsoft YaHei UI", 9)).grid(row=1, column=0, sticky="w", pady=4)
        ttk.Combobox(tab, textvariable=self.proxy_type_var,
                     values=("http", "https", "socks5"), state="readonly",
                     width=10).grid(row=1, column=1, sticky="w")

        tk.Label(tab, text="主机:", font=("Microsoft YaHei UI", 9)).grid(row=2, column=0, sticky="w", pady=4)
        ttk.Entry(tab, textvariable=self.proxy_host_var, width=32).grid(row=2, column=1, sticky="w")

        tk.Label(tab, text="端口:", font=("Microsoft YaHei UI", 9)).grid(row=3, column=0, sticky="w", pady=4)
        ttk.Entry(tab, textvariable=self.proxy_port_var, width=32).grid(row=3, column=1, sticky="w")

        tk.Label(tab, text="用户名:", font=("Microsoft YaHei UI", 9)).grid(row=4, column=0, sticky="w", pady=4)
        ttk.Entry(tab, textvariable=self.proxy_user_var, width=32).grid(row=4, column=1, sticky="w")

        tk.Label(tab, text="密码:", font=("Microsoft YaHei UI", 9)).grid(row=5, column=0, sticky="w", pady=4)
        ttk.Entry(tab, textvariable=self.proxy_pass_var, width=32, show="*").grid(row=5, column=1, sticky="w")

    # ---- 页签: 完成选项 ----
    def _build_finish_tab(self) -> None:
        tab = ttk.Frame(self.tabs, padding=12)
        self.tabs.add(tab, text="下载完成选项")

        self.action_var = tk.StringVar(value=self.settings.completion_action)
        tk.Label(tab, text="下载完成后:", font=("Microsoft YaHei UI", 9)).grid(
            row=0, column=0, sticky="w", pady=(0, 4))
        for i, (label, value) in enumerate(
            (("不执行任何操作", "none"), ("仅提示", "notify"),
             ("打开所在文件夹", "open_folder"), ("运行指定命令", "run_command")), start=1
        ):
            ttk.Radiobutton(tab, text=label, value=value,
                            variable=self.action_var).grid(row=i, column=0, sticky="w")

        self.cmd_var = tk.StringVar(value=self.settings.completion_command)
        tk.Label(tab, text="命令:", font=("Microsoft YaHei UI", 9)).grid(
            row=5, column=0, sticky="w", pady=(10, 0))
        ttk.Entry(tab, textvariable=self.cmd_var, width=52).grid(row=5, column=1, sticky="w")

        self.sound_var = tk.BooleanVar(value=self.settings.play_sound_on_complete)
        ttk.Checkbutton(tab, text="完成时播放提示音", variable=self.sound_var).grid(
            row=6, column=0, sticky="w", pady=(10, 0))

        self.auto_launch_var = tk.BooleanVar(value=self.settings.auto_launch)
        ttk.Checkbutton(tab, text="启动时自动开始未完成任务",
                        variable=self.auto_launch_var).grid(
            row=7, column=0, sticky="w", pady=(4, 0))

    # ---- 操作 ----
    def _browse_dir(self) -> None:
        folder = filedialog.askdirectory(
            initialdir=self.default_dir_var.get() or str(Path.home()))
        if folder:
            self.default_dir_var.set(folder)

    def _reset(self) -> None:
        defaults = AppSettings()
        self.default_dir_var.set(defaults.default_dir)
        self.default_conn_var.set(defaults.default_connections)
        self.max_conn_var.set(defaults.max_connections)
        self.concurrent_var.set(defaults.max_concurrent_tasks)
        self.chunk_var.set(defaults.chunk_size_kb)
        self.timeout_var.set(defaults.socket_timeout)
        self.retry_var.set(defaults.retry_count)
        self.rate_var.set(str(defaults.max_rate_kb))
        self.user_agent_var.set(defaults.user_agent)
        self.native_var.set(defaults.native_engine)
        self.auto_pick_var.set(defaults.auto_pick_source)
        self.mirror_var.set(defaults.mirror_urls)
        self.mirror_threads_var.set(defaults.mirror_threads)
        self.mirror_blocks_var.set(defaults.mirror_blocks)
        try:
            self.mirror_box.delete("1.0", "end")
            self.mirror_box.insert("1.0", defaults.mirror_urls)
        except Exception:
            pass
        self.proxy_enabled_var.set(defaults.proxy_enabled)
        self.proxy_type_var.set(defaults.proxy_type)
        self.proxy_host_var.set(defaults.proxy_host)
        self.proxy_port_var.set(defaults.proxy_port)
        self.proxy_user_var.set(defaults.proxy_user)
        self.proxy_pass_var.set(defaults.proxy_pass)
        try:
            self.netdisk_box.delete("1.0", "end")
            self.netdisk_box.insert("1.0", defaults.netdisk_cookies)
        except Exception:
            pass
        self.netdisk_timeout_var.set(defaults.netdisk_timeout)
        self.action_var.set(defaults.completion_action)
        self.cmd_var.set(defaults.completion_command)
        self.sound_var.set(defaults.play_sound_on_complete)
        self.auto_launch_var.set(defaults.auto_launch)
        self.verify_var.set(defaults.verify_ssl)

    def _save(self) -> None:
        s = self.settings

        def as_int(var, fallback=0) -> int:
            try:
                return int(var.get())
            except (ValueError, tk.TclError):
                return fallback

        s.default_dir = self.default_dir_var.get().strip() or s.default_dir
        s.default_connections = as_int(self.default_conn_var, s.default_connections)
        s.max_connections = as_int(self.max_conn_var, s.max_connections)
        s.max_concurrent_tasks = as_int(self.concurrent_var, s.max_concurrent_tasks)
        s.chunk_size_kb = as_int(self.chunk_var, s.chunk_size_kb)
        s.socket_timeout = as_int(self.timeout_var, s.socket_timeout)
        s.retry_count = as_int(self.retry_var, s.retry_count)
        s.verify_ssl = bool(self.verify_var.get())
        s.max_rate_kb = max(0, as_int(self.rate_var, 0))
        s.user_agent = self.user_agent_var.get().strip() or s.user_agent
        s.usage_stats = bool(self.stats_var.get())
        s.native_engine = bool(self.native_var.get())
        s.auto_pick_source = bool(self.auto_pick_var.get())
        try:
            s.mirror_urls = self.mirror_box.get("1.0", "end").strip()
        except Exception:
            s.mirror_urls = self.mirror_var.get().strip()
        s.mirror_threads = as_int(self.mirror_threads_var, s.mirror_threads)
        s.mirror_blocks = as_int(self.mirror_blocks_var, s.mirror_blocks)
        s.proxy_enabled = bool(self.proxy_enabled_var.get())
        s.proxy_type = self.proxy_type_var.get().strip() or "http"
        s.proxy_host = self.proxy_host_var.get().strip()
        s.proxy_port = self.proxy_port_var.get().strip()
        s.proxy_user = self.proxy_user_var.get().strip()
        s.proxy_pass = self.proxy_pass_var.get()
        try:
            s.netdisk_cookies = self.netdisk_box.get("1.0", "end").strip()
        except Exception:
            s.netdisk_cookies = ""
        s.netdisk_timeout = as_int(self.netdisk_timeout_var, s.netdisk_timeout)
        s.completion_action = self.action_var.get()
        s.completion_command = self.cmd_var.get()
        s.play_sound_on_complete = bool(self.sound_var.get())
        s.auto_launch = bool(self.auto_launch_var.get())

        s.clamp()
        self.engine.save_settings()
        self.engine.set_rate_limit(s.max_rate_kb)
        try:
            self.destroy()
        except Exception:
            pass
