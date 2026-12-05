"""「我的网盘」窗口 —— 列出自己网盘里的文件，勾选后用多线程极速下载。

为什么需要这个（实测 2026-11-28）：
  * 百度**分享链接**的 web 下载被会员等级卡住
    （下载按钮带 ``is-need-level``，普通会员点了没反应）；
  * 但**自己网盘里的文件**可以正常拿到直链并下载：

        GET /rest/2.0/pcs/file?method=download&path=<绝对路径>&app_id=498065
        → 302 → Location（带 sta_dx/sta_cs/csl/tsl 等提速参数，有效期 8 小时）

  * 直链**可复用**（不是一次性），支持并发 Range → 多线程分段加速可用。
  * ⚠ 但百度**按账号限速**（普通会员实测约 0.08 MB/s），
    多线程能叠加有限，SVIP 才会明显提速。
"""
from __future__ import annotations

import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Dict, List, Optional

try:
    import mydrive
except Exception:  # pragma: no cover
    mydrive = None  # type: ignore


class MyDriveWindow(tk.Toplevel):
    """我的网盘 —— 选文件 → 下载。"""

    def __init__(self, parent, engine):
        super().__init__(parent)
        self.engine = engine
        self.title("我的网盘")
        self.geometry("820x560")
        self.transient(parent)
        self.minsize(700, 420)

        self.provider = tk.StringVar(value="baidu")
        self.dir_path = tk.StringVar(value="/")
        self.status = tk.StringVar(value="")
        self.files: List = []                  # mydrive.DriveFile
        self.checked: Dict[str, object] = {}   # fs_id → DriveFile

        top = tk.Frame(self, padx=10, pady=8)
        top.pack(fill=tk.X)
        tk.Label(top, text="网盘:").pack(side=tk.LEFT)
        cb = ttk.Combobox(top, textvariable=self.provider, width=10,
                          state="readonly",
                          values=["baidu", "aliyun", "quark", "uc", "123pan"])
        cb.pack(side=tk.LEFT, padx=(4, 12))
        cb.bind("<<ComboboxSelected>>", lambda _e: self.reload())

        tk.Label(top, text="目录:").pack(side=tk.LEFT)
        ent = ttk.Entry(top, textvariable=self.dir_path, width=36)
        ent.pack(side=tk.LEFT, padx=(4, 8))
        ttk.Button(top, text="打开", command=self.reload).pack(side=tk.LEFT)
        ttk.Button(top, text="上一层", command=self._up).pack(side=tk.LEFT,
                                                            padx=4)

        mid = tk.Frame(self, padx=10)
        mid.pack(fill=tk.BOTH, expand=True)
        cols = ("pick", "name", "size", "kind")
        self.tree = ttk.Treeview(mid, columns=cols, show="headings",
                                  selectmode="extended")
        self.tree.heading("pick", text="选")
        self.tree.heading("name", text="文件名")
        self.tree.heading("size", text="大小")
        self.tree.heading("kind", text="类型")
        self.tree.column("pick", width=40, stretch=False)
        self.tree.column("name", width=420)
        self.tree.column("size", width=110, stretch=False)
        self.tree.column("kind", width=70, stretch=False)
        vsb = ttk.Scrollbar(mid, orient=tk.VERTICAL,
                            command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        vsb.pack(side=tk.LEFT, fill=tk.Y)
        self.tree.bind("<Double-1>", lambda _e: self._toggle())

        bottom = tk.Frame(self, padx=10, pady=8)
        bottom.pack(fill=tk.X)
        ttk.Label(bottom, textvariable=self.status, foreground="#555",
                  font=("Microsoft YaHei UI", 9)).pack(side=tk.LEFT)
        ttk.Button(bottom, text="全选", command=self._select_all).pack(
            side=tk.RIGHT, padx=4)
        ttk.Button(bottom, text="下载选中", command=self._download).pack(
            side=tk.RIGHT, padx=4)
        ttk.Button(bottom, text="刷新", command=self.reload).pack(
            side=tk.RIGHT, padx=4)

        self.after(150, self.reload)

    # ------------------------------------------------------------------
    def _credentials(self) -> str:
        # ⚠ 用 getattr 兜底 —— 旧版本 settings.json / 旧 AppSettings
        #   可能没有这个字段，直接访问会 AttributeError 崩掉整个窗口。
        raw = getattr(self.engine.settings, "netdisk_cookies", "") or ""
        prov = self.provider.get()
        for line in raw.splitlines():
            if line.strip().startswith(f"{prov}="):
                return line.split("=", 1)[1].strip()
        return ""

    def _up(self) -> None:
        p = self.dir_path.get().rstrip("/")
        if "/" in p:
            self.dir_path.set(p.rsplit("/", 1)[0] or "/")
        self.reload()

    def _toggle(self) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        iid = sel[0]
        if iid in self.checked:
            del self.checked[iid]
            self.tree.set(iid, "pick", "")
        else:
            f = self.tree.item(iid, "values")
            fs_id = f[4] if len(f) > 4 else ""
            for drv in self.files:
                if drv.fs_id == fs_id:
                    self.checked[iid] = drv
                    break
            self.tree.set(iid, "pick", "✓")

    def _select_all(self) -> None:
        self.checked.clear()
        for iid in self.tree.get_children():
            f = self.tree.item(iid, "values")
            fs_id = f[4] if len(f) > 4 else ""
            for drv in self.files:
                if drv.fs_id == fs_id:
                    self.checked[iid] = drv
                    break
            self.tree.set(iid, "pick", "✓")

    # ------------------------------------------------------------------
    def reload(self) -> None:
        if mydrive is None:
            self.status.set("mydrive 模块不可用")
            return
        cred = self._credentials()
        if not cred:
            self.status.set(f"没有 {self.provider.get()} 的凭证 —— "
                            f"请先在「网盘账号」里点「自动读取」或「登录网盘」")
            return
        self.tree.delete(*self.tree.get_children())
        self.checked.clear()
        self.status.set("正在读取网盘…")
        self.update_idletasks()

        def worker():
            try:
                md = mydrive.MyDrive(self.provider.get(), cred)
                files = md.list_files(self.dir_path.get())
            except Exception as exc:
                self.after(0, lambda: self.status.set(f"读取失败：{exc}"))
                return
            self.after(0, lambda: self._show(files))

        threading.Thread(target=worker, daemon=True).start()

    def _show(self, files) -> None:
        self.files = files
        self.tree.delete(*self.tree.get_children())
        for f in files:
            self.tree.insert("", tk.END, values=(
                "", f.name, mydrive.human_size_netdisk(f.size),
                "目录" if f.is_dir else "文件", f.fs_id))
        self.status.set(f"{len(files)} 个条目")

    # ------------------------------------------------------------------
    def _download(self) -> None:
        if mydrive is None:
            return
        picked = [f for f in self.checked.values() if not f.is_dir]
        if not picked:
            messagebox.showinfo("提示", "请先勾选要下载的文件（双击行可选中）")
            return
        cred = self._credentials()
        folder = filedialog.askdirectory(
            initialdir=getattr(self.engine.settings, "default_dir", "")
            or str(Path.home()))
        if not folder:
            return

        self.status.set(f"正在取直链…（{len(picked)} 个文件）")
        self.update_idletasks()

        def worker():
            md = mydrive.MyDrive(self.provider.get(), cred)
            results = []
            errors = []
            for f in picked:
                try:
                    link = md.get_link(f)
                    if not link:
                        errors.append(f"{f.name}: 没拿到直链")
                        continue
                    results.append((f, link))
                except Exception as exc:
                    errors.append(f"{f.name}: {exc}")
            self.after(0, lambda: self._start_tasks(results, errors, folder))

        threading.Thread(target=worker, daemon=True).start()

    def _start_tasks(self, results, errors, folder: str) -> None:
        if errors:
            self.status.set("；".join(errors[:3]))
        if not results:
            messagebox.showwarning("提示", "没有可下载的文件")
            return
        from models import DownloadTask
        made = 0
        for f, link in results:
            task = DownloadTask(
                url=link["url"],
                save_dir=folder,
                filename=f.name,
                headers=dict(link.get("headers") or {}),
                cookies=link.get("cookies") or "",
                referer=link.get("referer") or "",
                user_agent=link.get("user_agent") or "",
            )
            task.size = f.size
            self.engine.add_task(task)
            made += 1
        self.status.set(f"已添加 {made} 个下载任务（多线程分段加速已启用）")
        messagebox.showinfo("我的网盘", f"已添加 {made} 个下载任务，开始下载吧。")
        self.destroy()


if __name__ == "__main__":
    print("这个模块由 GUI 调用，没有独立入口。")
