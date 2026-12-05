"""网盘测速 —— 测自己网盘里某个文件的下载速度，并报告加速通道状态。

用法:
    python mydrive_speed.py                 # 测百度网盘根目录第一个文件
    python mydrive_speed.py baidu /Typora.zip

输出会说明：
  * 当前速度（单连接 / 多线程）
  * ``sta_cs`` 是否为 1（= 客户端已开启「下载提速」，走 P2P 加速通道）
  * 若是 0，会提示怎么在百度网盘客户端里开启官方免费提速
"""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import browser_cookies as bc
import mydrive


def get_cred(provider: str) -> str:
    results = bc.scan_all()
    line = bc.format_settings_lines(results)
    for ln in line.splitlines():
        if ln.startswith(f"{provider}="):
            return ln.split("=", 1)[1].strip()
    return ""


def main() -> int:
    provider = sys.argv[1] if len(sys.argv) > 1 else "baidu"
    want = sys.argv[2] if len(sys.argv) > 2 else ""

    cred = get_cred(provider)
    if not cred:
        print(f"没有 {provider} 的凭证 —— 先在软件里点「自动读取」或「登录网盘」")
        return 1

    md = mydrive.MyDrive(provider, cred)
    files = md.list_files()
    if not files:
        print(f"{provider}: 没读到文件")
        return 1
    print(f"{provider}: {len(files)} 个条目")

    target = None
    if want:
        target = next((f for f in files
                       if f.path == want or f.name == want
                       or f.path.endswith(want)), None)
    if target is None:
        target = next((f for f in files if not f.is_dir), None)
    if target is None:
        print("没有可测速的文件")
        return 1

    print(f"目标: {target.label()}  ({target.path})")

    link = md.get_link(target)
    if not link:
        print("❌ 没拿到直链")
        return 1
    print(f"直链: {link['url'][:120]}...")
    if link.get("sta_cs") is not None:
        print(f"加速通道 sta_cs = {link.get('sta_cs')!r} "
              f"({'已开启下载提速 ✅' if link.get('accelerated') else '未开启 ❌'})")

    # 单连接测速
    import requests
    s = requests.Session()
    s.headers.update({"User-Agent": link["user_agent"],
                      "Accept-Encoding": "identity"})
    s.headers.update(link.get("headers") or {})
    if link.get("cookies"):
        s.headers["Cookie"] = link["cookies"]
    if link.get("referer"):
        s.headers["Referer"] = link["referer"]

    def fetch(url, start, size):
        try:
            g = s.get(url, headers={"Range":
                                    f"bytes={start}-{start + size - 1}"},
                      timeout=40, stream=True)
            c = 0
            for ch in g.iter_content(262144):
                c += len(ch)
                if c >= size:
                    break
            return c
        except Exception:
            return 0

    print("\n--- 单连接（1 MB）---")
    t0 = time.time()
    n = fetch(link["url"], 0, 1024 * 1024)
    dt = max(time.time() - t0, 0.001)
    print(f"  {n/1024:.0f} KB / {dt:.2f}s = {n/1e6/dt:.3f} MB/s")

    print("\n--- 4 线程并发（各 1 MB）---")
    res = [0] * 4

    def worker(i):
        res[i] = fetch(link["url"], i * 1024 * 1024, 1024 * 1024)

    t0 = time.time()
    ths = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    dt = max(time.time() - t0, 0.001)
    tot = sum(res)
    print(f"  {tot/1e6:.2f} MB / {dt:.2f}s = {tot/1e6/dt:.3f} MB/s")

    if provider == "baidu" and not link.get("accelerated"):
        print("\n⚠ 当前是**未开启加速**状态（sta_cs=0），百度按账号限速约 0.08 MB/s。")
        print("  提速办法（官方免费）：")
        print("    打开百度网盘 PC 客户端 → 右上角设置 → 传输 → "
              "「下载提速」→ 开启")
        print("    （用闲置上传带宽换下载加速，实测 2~10 MB/s，官方支持）")
        print("  开启后重新跑一次本脚本，看 sta_cs 是否变成 1、速度是否上去。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
