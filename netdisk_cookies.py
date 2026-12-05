"""从浏览器导出的 Cookie 文本里提取网盘登录凭证。

问题背景：
    夸克/UC 的关键登录 cookie（`__pus`）是 **HttpOnly**，
    `document.cookie` 里看不到 → 用户复制出来的 cookie 会被服务端当"游客"。

解决：
    1. 支持多种粘贴格式（整段 cookie / JSON 导出 / curl 命令 / 多行）
    2. 自动挑出各网盘需要的 cookie
    3. 缺关键 cookie 时给出明确提示（说明 HttpOnly 的坑 + 怎么拿）

用法:
    from netdisk_cookies import import_cookies
    result = import_cookies(粘贴的文本)
    result["quark"]  →  可直接填进「选项 → 网盘账号」的 quark= 后面
"""
from __future__ import annotations

import json
import re
from typing import Dict, List, Tuple

# 各网盘"登录态必需"的 cookie 特征
# 命中任意一个即认为该网盘有登录态
LOGIN_MARKERS: Dict[str, List[str]] = {
    "baidu": ["BDUSS", "STOKEN"],
    "quark": ["__pus", "__puus"],       # __pus 最关键，__puus 是游客通行证
    "uc": ["__pus", "__puus"],
    "aliyun": ["refresh_token", "access_token", "Bearer"],
    "123pan": ["authorization", "Bearer", "token"],
    "189": ["accessToken", "access_token", "Authorization"],
    "mcloud": ["Basic", "Authorization", "authToken"],
}

# 只有这些 cookie 才算"真登录态"（其余是游客也能拿到的）
STRONG_MARKERS: Dict[str, List[str]] = {
    "baidu": ["BDUSS"],
    "quark": ["__pus"],
    "uc": ["__pus"],
}

# 网盘域名 → provider
_HOST_RULES: List[Tuple[str, str]] = [
    ("pan.baidu.com", "baidu"),
    ("baidu.com", "baidu"),
    ("alipan.com", "aliyun"),
    ("aliyundrive.com", "aliyun"),
    ("pan.quark.cn", "quark"),
    ("quark.cn", "quark"),
    ("drive.uc.cn", "uc"),
    ("fast.uc.cn", "uc"),
    ("uc.cn", "uc"),
    ("123pan.com", "123pan"),
    ("cloud.189.cn", "189"),
    ("189.cn", "189"),
    ("yun.139.com", "mcloud"),
    ("139.com", "mcloud"),
]

# 百度登录态：BDUSS 必须有；STOKEN 可选
BAIDU_STRONG = ["BDUSS"]
# 夸克/UC：__pus 是登录态关键（HttpOnly），__puus 只是游客通行证
QUARK_STRONG = ["__pus"]
# 阿里：access_token 或 refresh_token 都行
ALIYUN_STRONG = ["access_token", "refresh_token", "Bearer"]


def parse_cookie_text(text: str) -> Dict[str, str]:
    """从任意格式的文本里抠出 cookie 字典。

    支持：
      * "a=1; b=2"            标准 cookie 串
      * 多行 "a=1\\nb=2"
      * JSON {"a":"1","b":"2"}
      * curl 命令里的 -H "Cookie: a=1; b=2"
      * 表格/带引号 "a"="1"
    """
    text = (text or "").strip()
    if not text:
        return {}

    # 1) JSON
    if text.startswith("{"):
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                out = {}
                for k, v in data.items():
                    if isinstance(v, str):
                        out[str(k).strip()] = v.strip()
                if out:
                    return out
        except Exception:
            pass

    # 2) curl 命令 / 带 Cookie: 前缀
    m = re.search(r"[Cc]ookie:\s*([^\"'\n]+)", text)
    if m:
        text = m.group(1)

    # 3) 逐行 / 分号 / 空白拆
    #    注意：文本里可能混着 URL（如 "https://pan.quark.cn/ __pus=xxx"），
    #    所以先按空白切，再按分号切，最后从每段里剥掉 URL 前缀。
    out: Dict[str, str] = {}
    for chunk in re.split(r"[;\r\n\s]+", text):
        chunk = chunk.strip()
        if not chunk or "=" not in chunk:
            continue
        # 剥掉可能的前缀 URL / 引号
        chunk = re.sub(r"^https?://\S+\s+", "", chunk)
        chunk = chunk.replace('"', "").replace("'", "")
        k, v = chunk.split("=", 1)
        k = k.strip()
        v = v.strip()
        if not k or not k.replace("_", "").replace("-", "").isalnum():
            continue
        out[k] = v
    return out


def detect_provider(text: str) -> str:
    """从文本里猜是哪个网盘（看有没有出现网盘域名）。"""
    low = (text or "").lower()
    for domain, name in _HOST_RULES:
        if domain in low:
            return name
    return ""


def has_login_state(provider: str, cookies: Dict[str, str]) -> bool:
    """判断这堆 cookie 里有没有该网盘的**登录态**。"""
    if not provider or not cookies:
        return False
    strong = STRONG_MARKERS.get(provider)
    if strong:
        return any(cookies.get(m) for m in strong)
    markers = LOGIN_MARKERS.get(provider)
    if markers:
        return any(cookies.get(m) for m in markers)
    return False


def import_cookies(text: str) -> Dict[str, str]:
    """导入一段浏览器 cookie 文本 → {provider: cookie串}。

    返回的 dict 可以直接拼成「选项 → 网盘账号」的格式：
        quark=__pus=xxx; __puus=yyy
    """
    cookies = parse_cookie_text(text)
    if not cookies:
        return {}

    provider = detect_provider(text)
    # 没识别到网盘 → 挨个网盘试，看哪个能对上
    if not provider:
        # 先看有没有网盘特征 cookie（__pus/__puus → 夸克/UC；BDUSS → 百度…）
        for name in STRONG_MARKERS:
            if any(cookies.get(m) for m in STRONG_MARKERS[name]):
                provider = name
                break
    if not provider:
        # 再退一步：看有没有 __puus 这种（夸克/UC 共用）
        if cookies.get("__puus") or cookies.get("__pus"):
            provider = "quark"
    if not provider:
        # 最后：按特征猜
        for name, markers in LOGIN_MARKERS.items():
            if any(cookies.get(m) for m in markers):
                provider = name
                break
    if not provider:
        return {}

    # 只保留该网盘关心的 cookie（多留无妨，但去掉明显无关的）
    keep = set(LOGIN_MARKERS.get(provider, [])) | set(STRONG_MARKERS.get(provider, []))
    interesting = {k: v for k, v in cookies.items()
                    if k in keep or k.startswith("__") or k in
                    ("b-user-id", "ctoken", "tfstk", "isg", "xlly_s", "_c_WBKFRo")}
    if not interesting:
        interesting = cookies

    parts = [f"{k}={v}" for k, v in interesting.items()]
    return {provider: "; ".join(parts)}


def format_for_settings(result: Dict[str, str]) -> str:
    """转成「选项 → 网盘账号」的文本格式。"""
    return "\n".join(f"{k}={v}" for k, v in result.items())


def diagnose(provider: str, cookies: Dict[str, str]) -> str:
    """给用户看诊断结果。"""
    if not cookies:
        return "没解析出任何 cookie"
    if not has_login_state(provider, cookies):
        strong = STRONG_MARKERS.get(provider, [])
        if strong:
            missing = [m for m in strong if not cookies.get(m)]
            return (f"缺关键 cookie {', '.join(missing)}。\n"
                    f"注意：{', '.join(strong)} 通常是 HttpOnly，"
                    f"在 Console 执行 document.cookie 看不到！\n"
                    f"正确取法：F12 → Application(应用) → Cookies → https://pan.quark.cn "
                    f"→ 复制对应条目；或 Network → 任意请求 → Request Headers → 复制整条 Cookie。")
    return "✅ 识别到登录态"


if __name__ == "__main__":
    import sys

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    demo = (
        "b-user-id=0192d310-88bb-2e02-eea2-f8608ffaeae2; "
        "__puus=cb3e2666e611ae66d74427927fb8b32eAATDpUmzZ45WMq5EmVEV10O6GyfH3NDHsxSs6NhW1WEZyVrgRVsTZhfYQ8QRJmBKNT0xFrLpuecGjeBBs6j9V1ctR6bBHVmwgNO47SbfI0fraFhlpuLczvNH82nAdSEwMtoWjHvto2bHRW13Ri1c9dOAvNblaerVsipFGH2u3tFJteAci4gsJ1pBMeVxDmKxm5h3gBc3513vQmPDuurEN9x3; "
        "__kps=AATb2KkpjUGVZ+Kok4xCCExI; __uid=AATb2KkpjUGVZ+Kok4xCCExI; "
        "ctoken=_wX4A1aVyer83Wc3dnNFQ9sk"
    )
    res = import_cookies(demo)
    print("解析结果:", list(res))
    print("诊断:", diagnose("quark", parse_cookie_text(demo)))
