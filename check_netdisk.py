"""网盘直链解析自检工具。

用法:
    python -u check_netdisk.py                     # 用选项里已保存的凭证逐个网盘自检
    python -u check_netdisk.py <分享链接>          # 解析一个链接看看
    python -u check_netdisk.py <链接> <网盘名=凭证> # 临时用指定凭证

凭证从「选项 → 网盘账号」保存的 settings.json 里读（%APPDATA%\\FastDownloader）。
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import netdisk
from models import SettingsStore

# 各网盘的测试链接（用公开分享做连通性检查；失效链接会明确报"分享不存在"）
PROBES = [
    ("baidu", "https://pan.baidu.com/s/13fTBd5tvk-6a7TdxsTaS_w?pwd=nsdp"),
    ("aliyun", "https://www.alipan.com/s/xSQHFWc92Xk"),
    ("quark", "https://pan.quark.cn/s/74a64097ae98"),
    ("uc", "https://fast.uc.cn/s/abc123demo"),
    ("123pan", "https://www.123pan.com/s/poqA-CFWG3.html"),
    ("lanzou", "https://wwa.lanzoux.com/i1abcdefg"),
]


def show_result(provider: str, url: str, cookies: str) -> bool:
    """解析一个链接，返回是否拿到了直链。"""
    share = netdisk.identify(url)
    if not share.is_netdisk:
        print(f"    [跳过] 不是网盘链接")
        return False
    try:
        p = netdisk.get_provider(share, cookies=cookies, timeout=25)
        link = p.resolve()
    except netdisk.NetdiskError as exc:
        first = str(exc).split("\n")[0]
        print(f"    [提示] {first}")
        return False
    except Exception as exc:
        print(f"    [异常] {type(exc).__name__}: {exc}")
        return False
    print(f"    [成功] {link.filename}  {link.size} 字节  附加 {len(link.files)} 个")
    print(f"            直链 {link.url[:90]}")
    return True


def main() -> int:
    if len(sys.argv) > 1:
        url = sys.argv[1]
        cookies = ""
        if len(sys.argv) > 2 and "=" in sys.argv[2]:
            cookies = sys.argv[2].split("=", 1)[1]
        print(f"解析: {url}")
        show_result("", url, cookies)
        return 0

    settings = SettingsStore().load()
    print("=" * 66)
    print(" 网盘直链解析自检")
    print("=" * 66)
    configured = settings.netdisk_cookies or ""
    print(f"已配置凭证的网盘: ", end="")
    names = [ln.split("=", 1)[0].strip() for ln in configured.splitlines()
             if "=" in ln and not ln.strip().startswith("#")]
    print(", ".join(names) if names else "(无)")

    ok = 0
    total = 0
    for provider, url in PROBES:
        total += 1
        label = netdisk.provider_label(provider)
        cookie = settings.netdisk_cookie_for(provider)
        print(f"\n[{label}]  {'(有凭证)' if cookie else '(无凭证)'}")
        if show_result(provider, url, cookie):
            ok += 1
    print("\n" + "=" * 66)
    print(f" 成功 {ok}/{total}")
    print("=" * 66)
    print("\n说明：")
    print("  · 「分享不存在」= 演示链接已失效，不是你的问题")
    print("  · 「需要登录态」= 去「选项 → 网盘账号」填该网盘凭证")
    print("  · 夸克/UC 缺 __pus 时请看 Cookie 导入按钮的提示（HttpOnly）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
