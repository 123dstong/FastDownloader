"""真实网盘 API 连通性测试（需要网络）。

用公开的示例分享链接验证各网盘的解析流程是否还能跑通。
没有可用样本链接时跳过。

运行: python -u test_live_netdisk.py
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

# 公开示例链接（可能已失效 → 失败是正常的，重点看"接口通不通"）
SAMPLES = [
    ("百度网盘", "https://pan.baidu.com/s/13fTBd5tvk-6a7TdxsTaS_w?pwd=nsdp"),
    ("阿里云盘", "https://www.alipan.com/s/xSQHFWc92Xk"),
    ("夸克网盘", "https://pan.quark.cn/s/74a64097ae98"),
    ("UC 网盘", "https://fast.uc.cn/s/abc123demo"),
    ("123 云盘", "https://www.123pan.com/s/poqA-CFWG3.html"),
    ("123 云盘(密码)", "https://www.123pan.com/s/poqA-WFWG3.html"),
    ("迅雷云盘", "https://pan.xunlei.com/s/VOjz2RRQfMj3uN_UfI6lBnpgA1?pwd=k8iu"),
    ("移动云盘", "https://yun.139.com/s/abcdefg"),
    ("天翼云盘", "https://cloud.189.cn/s/abcdefg"),
]


def probe(label: str, url: str) -> None:
    share = netdisk.identify(url)
    print(f"\n=== {label} ===")
    print(f"  识别: provider={share.provider} share_id={share.share_id} code={share.code}")
    if not share.is_netdisk:
        print("  跳过：未识别为网盘链接")
        return
    t0 = time.time()
    try:
        provider = netdisk.get_provider(share, timeout=25)
        link = provider.resolve()
        print(f"  [OK] {time.time()-t0:.1f}s  文件={link.filename} "
              f"大小={link.size} 附加={len(link.files)}")
        print(f"       直链前 100 字: {link.url[:100]}")
    except netdisk.NetdiskError as exc:
        print(f"  [业务提示] {exc}")
    except Exception as exc:
        print(f"  [异常] {type(exc).__name__}: {exc}")


def main() -> int:
    print("真实网盘 API 连通性测试")
    print("（分享链接可能已失效，重点验证接口是否可达、错误提示是否合理）")
    for label, url in SAMPLES:
        probe(label, url)
    print("\n完成")
    return 0


if __name__ == "__main__":
    sys.exit(main())
