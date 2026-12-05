"""把备份目录按时间顺序统一重新编号（v1, v2, v3...），并生成版本索引。

用法: python tag_versions.py
"""
import json
import shutil
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
BACKUP_ROOT = HERE.parent / "FastDownloader_backups"

NOTES = {
    "v1": "初始版：requests 引擎 + 多线程分段 + 断点续传 + TDM 风格 GUI（菜单/侧边栏/详情三页签）"
          " + 设置持久化 + 32 个单元/集成测试 + 安装包打包链路。",
    "v2": "requests 引擎 + 动态分片队列 + 每线程独立连接池 + 自适应读块 + 反限流冷却。",
    "v3": "加入多镜像竞速框架与设置对话框（下载/网络/代理/完成选项四页签），"
          "修复闪退（Store 别名/异常兜底/设置未加载）。",
    "v4": "极速版：新增原生 socket 引擎(rawhttp.py：keep-alive 连接池/TCP_NODELAY/自适应读块)、"
          "快速换连接(停滞 8 秒即重建)、多源自动测速选源(sources.py)、多镜像竞速(mirror.py)、"
          "不预分配文件(大文件启动 -4.9 秒)。实测峰值 120MB/s，modelscope 稳定 11MB/s(=线路上限)，"
          "hf-mirror 10GB 优化后 7.1~8.2MB/s。",
    "v5": "备份系统升级：版本标签(v1-vN)+版本说明+SHA256 文件清单+VERSION_INDEX.md 索引；"
          "修复 verify_backup 只恢复部分文件(漏 rawhttp/mirror/sources)导致的假失败。",
    "v6": "网盘直链解析：新增 netdisk.py(9 家网盘分享链接→直链：百度/阿里/夸克/UC/迅雷/蓝奏/"
          "123云盘/移动云盘/天翼云盘)+ netdisk_cookies.py(浏览器 Cookie 导入与登录态诊断)。"
          "GUI 新增「网盘账号」页签与 Cookie 一键粘贴识别、添加任务时自动识别网盘、"
          "任务列表网盘角标、目录分享自动拆分成多任务。实测修复：百度 uk 字段实为 share_uk、"
          "夸克下载接口实为 file/download+fids_token、UC 业务域名为 pc-api.uc.cn、"
          "123云盘域名为 yun.123pan.com。测试 32→98 个全过。",
    "v7": "主窗口新增「网盘账号」快捷入口（直达选项页签）；"
          "新增 check_netdisk.py 自检工具与 smoke_gui.py / verify_build.py 验收脚本。",
    "v8": "文档完善：README 新增「网盘接口实测记录」表（记录各家接口的真实坑："
          "百度 share_uk / 夸克 file/download / UC pc-api.uc.cn / 123云盘 yun.123pan.com）、"
          "「快速上手（网盘）」指南与限制说明。最终产物已验收。",
    "v9": "稳定性修复 + 兜底能力：修复百度分享页返回**损坏 gzip** 导致 "
          "ContentDecodingError 崩溃（加 Accept-Encoding: identity + 自动重试）；"
          "百度/夸克新增「转存到自己网盘再取直链」兜底路径（填了凭证时自动启用）；"
          "新增 2 个回归测试（gzip / share_uk）。测试 98→100 个全过。",
    "v10": "收尾：README 修正测试数量（26→100）、补充「各家直链是否要登录」速查表；"
           "清理 dist/_inst_test 残留（180MB 临时目录）；最终产物全部重打并验收。",
    "v11": "网盘凭证「零输入」获取：新增 browser_cookies.py —— 直接读本机浏览器 Cookie 库"
           "（DPAPI 解 Local State + AES-256-GCM 解 v10/v11），自动筛出 9 家网盘域的 cookie，"
           "HttpOnly 的 __pus 也能拿到，用户无需提供账号密码或手工复制；"
           "工具栏新增「📂 自动读取」一键入口（读完自动保存）；"
           "浏览器运行时 Cookie 库被独占锁定，界面提供「一键关闭浏览器后重读」。"
           "实测修正两处解密细节：明文实为 sha256(host_key)+cookie值（自校验后剥离 32 字节前缀）；"
           "cookie 值必须 latin-1 解码（utf-8 会产生 U+FFFD 导致 HTTP 头报错）。"
           "新增 exe 自检开关 --selftest-browser-cookies，验收脚本自动验证打包产物内模块就位。"
           "另确认匿名直链接口只有蓝奏云可完全免登录。测试 100→132 个全过。",
    "v12": "改名：TDM Fast Clone → **FastDownloader**（英文名 + 下载标识）。"
           "exe、安装包、便携版 zip、%APPDATA% 配置目录、备份目录、界面标题/侧边栏全部同步改；"
           "Inno Setup 脚本改名 FastDownloader.iss；启动脚本与 PowerShell 版自动补装 cryptography；"
           "旧配置目录 %APPDATA%\\TDMFastClone **自动迁移**到新目录（设置/任务/网盘凭证不丢）。"
           "新增 4 个改名与迁移回归测试。测试 132→136 个全过，产物重新打包并验收。",
    "v13": "网盘凭证「零输入」再进一步：**直接读百度网盘客户端**。"
           "实测客户端 %APPDATA%\\baidunetdisk\\Network\\Cookies 是**明文** Chromium Cookie 库，"
           "直接拿到 BDUSS+STOKEN（192+64 字符），运行时也能读、不用退客户端；"
           "多个来源的凭证自动**合并**（客户端给登录态、浏览器给游客 cookie）。"
           "新增搜狗高速浏览器支持（Webkit 结构 + DPAPI 原样 key + 不锁库可直读）。"
           "百度侧：分享页解析改用**游客态**（带 BDUSS 会 404/105 风控）、"
           "取直链自动带 **bdstoken+logid**（抓前端 JS 得出，缺了必 errno 2）、"
           "errno 105 识别为**风控限流**并给正确提示、新增自己网盘文件的 filemetas 兜底、"
           "新增**提取码验证缓存**（randsk 缓存 2 小时，避免反复 verify 触发风控）。"
           "测试 136→145 个全过。",
    "v14": "新增**弹浏览器登录网盘**功能（用户需求：软件里弹登录窗口，输账号后"
           "自动取 cookie 下载文件）。实现用 **Chrome DevTools Protocol（CDP）**，"
           "纯标准库零依赖：自己实现 RFC6455 WebSocket 帧 + CDP 客户端，"
           "启动独立临时配置的浏览器（Edge/Chrome/搜狗/360 自动探测），"
           "登录后 CDP 明文读取 cookie（含 HttpOnly 的 BDUSS/__pus），"
           "临时目录用完即删。支持 8 个网盘。"
           "进一步新增**浏览器代取直链**：让真实浏览器打开分享页、点「下载」、"
           "在下载配置框点「继续下载」，从网络响应体里抓它拿到的直链 —— "
           "绕开百度 web 端那套动态参数（bdstoken/logid/sta_dx/csl/tsl…）拼不对的问题。"
           "GUI：工具栏「🔑 登录网盘」、添加任务「🌐 浏览器取直链…」。"
           "测试 145→167 个全过。",
    "v15": "浏览器代取直链按**实测 DOM** 精修：定位到百度网盘 v20 的文件行结构"
           "（TABLE.wp-s-pan-table__body-table → TR.wp-s-pan-table__body-row → "
           "DIV.wp-s-pan-list__file-name），下载按钮**悬浮才出现**，所以改成"
           "先触发 mouseover → 点行内下载图标 → 没有就点行首复选框**选中文件** → "
           "再点顶部工具栏「下载」；并新增 wait_file_row() 等 SPA 渲染完文件行。"
           "修复 JS 注入的 % 格式化 bug（JS 里的 % 被 Python 当占位符 → "
           "TypeError: not all arguments converted），改用 replace 注入。"
           "新增 4 个回归测试（JS 格式化、选择器、wait_file_row）。"
           "测试 167→171 个全过，产物重新打包并验收。",
    "v16": "安装包修复：去掉 [Files] 里的 **isreadme** 标志 —— 它会让安装结束时"
           "自动打开 README，文件被占用/被杀软扫描时弹 "
           "「Unable to execute file ... code 2147746293」（用户实际遇到）。"
           "同时换 **AppId**（与改名前的旧包区分开，否则 Inno Setup 沿用旧记录、"
           "装到旧目录而不走目录页）、卸载时顺带清理遗留的旧安装目录。"
           "新增 verify_installer.py：静默安装 → 查目录名/文件 → 启动 exe → 卸载。",
    "v17": "新增**我的网盘**模块（用户思路：不下分享文件，改下自己网盘里的文件）："
           "mydrive.py 列自己网盘 + 取直链、mydrive_window.py GUI 窗口、"
           "mydrive_speed.py 测速工具。关键突破（逆向油猴脚本 syhyz1990/baiduyun）："
           " **GET /rest/2.0/pcs/file?method=download&path=<绝对路径>&app_id=498065**"
           " → 302 → Location 就是**带 sta_dx/sta_cs/csl/tsl 提速参数**的真实直链"
           "（有效期 8 小时、可复用、支持并发 Range）—— 比 filemetas 的 dlink 强，"
           "后者缺 sta_* 参数会 403 sign error。"
           "真机实测：列 18 个文件 0.3 秒、取直链 0.4 秒、下载 206 正常。"
           "百度侧：分享页下载按钮带 **is-need-level**（普通会员被禁，已识别并提示）；"
           "百度**按账号限速约 0.088 MB/s**，多线程叠加有限（服务端算总配额）；"
           "客户端「下载提速」开关（官方免费，2~10MB/s）状态由服务端下发 "
           "**sta_cs**（0=未开启/1=已开启），客户端本地加密存储+反篡改，程序改不了，"
           "只能提示用户手动开。测试 171→197 个全过。",
    "v18": "界面布局修复（用户实际遇到）：主窗口工具栏有 9 个按钮 + 全局限速输入框，"
           "980 宽时右边的「自动读取」「全局限速」被挤出可视区 → 窗口加宽到 1320"
           "（工具栏实际请求宽 1292，留余量）；选项窗口原本固定 560 宽且不可缩放，"
           "「网盘账号」页签的 4 个按钮被截断 → 放宽到 700 且允许缩放、"
           "按钮单独占一行并新增「🗂 打开我的网盘」。"
           "「我的网盘」窗口读凭证改用 getattr 兜底（旧版 settings 缺字段会 AttributeError 崩溃）。"
           "新增 3 个布局回归测试（工具栏不越界 / 选项窗口按钮不截断 / getattr 兜底）。"
           "测试 197→200 个全过，安装包验收 9 项全绿。",
}

# 旧版本说明：按「实际备份时间顺序」对齐（不是按编号）。
# 说明：v1=requests引擎初始版, v2=原生socket引擎, v3=备份系统升级,
#      v4=网盘直链解析首版, v5=网盘账号快捷入口, v6=文档完善,
#      v7=gzip修复+转存兜底, v8=文档收尾
HISTORY_NOTES = [
    "初始版：requests 引擎 + 多线程分段 + 断点续传 + TDM 风格 GUI（菜单/侧边栏/详情三页签）"
    " + 设置持久化 + 32 个单元/集成测试 + 安装包打包链路。",
    "极速版：新增原生 socket 引擎(rawhttp.py：keep-alive 连接池/TCP_NODELAY/自适应读块)、"
    "快速换连接(停滞 8 秒即重建)、多源自动测速选源(sources.py)、多镜像竞速(mirror.py)、"
    "不预分配文件(大文件启动 -4.9 秒)。实测峰值 120MB/s，modelscope 稳定 11MB/s(=线路上限)，"
    "hf-mirror 10GB 优化后 7.1~8.2MB/s。",
    "备份系统升级：版本标签(v1-vN)+版本说明+SHA256 文件清单+VERSION_INDEX.md 索引；"
    "修复 verify_backup 只恢复部分文件(漏 rawhttp/mirror/sources)导致的假失败。",
    "网盘直链解析：新增 netdisk.py(9 家网盘分享链接→直链：百度/阿里/夸克/UC/迅雷/蓝奏/"
    "123云盘/移动云盘/天翼云盘)+ netdisk_cookies.py(浏览器 Cookie 导入与登录态诊断)。"
    "GUI 新增「网盘账号」页签与 Cookie 一键粘贴识别、添加任务时自动识别网盘、"
    "任务列表网盘角标、目录分享自动拆分成多任务。实测修复：百度 uk 字段实为 share_uk、"
    "夸克下载接口实为 file/download+fids_token、UC 业务域名为 pc-api.uc.cn、"
    "123云盘域名为 yun.123pan.com。测试 32→98 个全过。",
    "主窗口新增「网盘账号」快捷入口（直达选项页签）；"
    "新增 check_netdisk.py 自检工具与 smoke_gui.py / verify_build.py 验收脚本。",
    "文档完善：README 新增「网盘接口实测记录」表（记录各家接口的真实坑："
    "百度 share_uk / 夸克 file/download / UC pc-api.uc.cn / 123云盘 yun.123pan.com）、"
    "「快速上手（网盘）」指南与限制说明。最终产物已验收。",
    "稳定性修复 + 兜底能力：修复百度分享页返回**损坏 gzip** 导致 "
    "ContentDecodingError 崩溃（加 Accept-Encoding: identity + 自动重试）；"
    "百度/夸克新增「转存到自己网盘再取直链」兜底路径（填了凭证时自动启用）；"
    "新增 2 个回归测试（gzip / share_uk）。测试 98→100 个全过。",
]


def _all_backup_dirs() -> list:
    """找出所有备份目录。

    兼容两种前缀：改名后的 `FastDownloader_*`，以及改名前的 `TDMFastClone_*`
    （历史备份保留原目录名，便于追溯，不强行重命名）。
    """
    out = []
    for pattern in ("FastDownloader_*", "TDMFastClone_*"):
        for p in BACKUP_ROOT.glob(pattern):
            if p.is_dir() and p not in out:
                out.append(p)
    return out


def tag_old() -> None:
    """按**实际创建时间**统一重新编号（最新的 = vN）。"""
    dirs = _all_backup_dirs()

    staged = []
    for d in dirs:
        mf = d / "BACKUP_MANIFEST.json"
        data = {}
        if mf.exists():
            try:
                data = json.loads(mf.read_text(encoding="utf-8"))
            except Exception:
                data = {}
        created = data.get("created", "")
        # 用 manifest 的真实时间排序；没有就用目录名里的时间戳
        stamp = created.replace("-", "").replace(":", "").replace("T", "_")[:15]
        staged.append((stamp or d.name, d, data.get("note") or ""))

    staged.sort(key=lambda x: x[0])

    # 版本号 → 说明：按时间顺序，最后几位是特殊版本
    # HISTORY_NOTES 对应 v1..v7；之后依次是 v11..v17
    descs = list(HISTORY_NOTES)
    for key in ("v11", "v12", "v13", "v14", "v15", "v16", "v17", "v18"):
        descs.append(NOTES.get(key, ""))
    # 超出说明表的数量时，用备份自带的 note 兜底
    while len(descs) < len(staged):
        descs.append("")

    final = []
    for i, (_stamp, d, note) in enumerate(staged):
        label = f"v{i + 1}"
        desc = descs[i] if i < len(descs) and descs[i] else note
        final.append((d, label, desc))

    for d, label, note in final:
        segs = [s for s in d.name.split("_")
                if not (s.startswith("v") and s[1:].isdigit())]
        new_name = "_".join(segs[:1] + [label] + segs[1:])
        new_dir = BACKUP_ROOT / new_name
        if new_dir != d:
            if new_dir.exists():
                shutil.rmtree(new_dir, ignore_errors=True)
            d.rename(new_dir)
        for old_zip in BACKUP_ROOT.glob(f"{d.name}_source.zip"):
            old_zip.unlink(missing_ok=True)

        mf = new_dir / "BACKUP_MANIFEST.json"
        data = {}
        if mf.exists():
            try:
                data = json.loads(mf.read_text(encoding="utf-8"))
            except Exception:
                data = {}
        data["label"] = label
        data["note"] = note or NOTES.get(label, "")
        mf.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        (new_dir / "备份说明.md").write_text(
            f"# FastDownloader {label}\n\n"
            f"- 备份时间: {data.get('created', '?')}\n"
            f"- 版本说明: {data.get('note') or '(无)'}\n\n"
            "## 恢复方式\n\n"
            "```powershell\n"
            f'Copy-Item "{new_dir}\\*" "{HERE}\\" -Recurse -Force\n'
            "```\n",
            encoding="utf-8")
        zp = BACKUP_ROOT / f"{new_name}_source.zip"
        if not zp.exists():
            with zipfile.ZipFile(zp, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
                for f in new_dir.rglob("*"):
                    if f.is_file():
                        zf.write(f, f.relative_to(new_dir))
        print(f"[tag] {d.name} -> {new_name}  ({label})")


def write_index() -> None:
    dirs = _all_backup_dirs()
    # 按版本号排序（目录名里第 2 段是 vN）
    dirs.sort(key=lambda p: int(p.name.split("_")[1][1:]))
    lines = ["# FastDownloader 备份版本索引", "",
             "| 版本 | 备份目录 | 时间 | 大小 | 说明 |",
             "|---|---|---|---|---|"]
    for d in dirs:
        label, note, created = "?", "", "?"
        mf = d / "BACKUP_MANIFEST.json"
        if mf.exists():
            try:
                data = json.loads(mf.read_text(encoding="utf-8"))
                label = data.get("label", "?")
                note = data.get("note", "")
                created = data.get("created", "?")
            except Exception:
                pass
        size = sum(f.stat().st_size for f in d.rglob("*") if f.is_file()) / 1e6
        lines.append(f"| **{label}** | `{d.name}` | {created} | {size:.1f} MB | {note} |")
    lines += ["", "## 恢复", "", "```powershell",
              f'Copy-Item "{BACKUP_ROOT}\\<目录>\\*" "{HERE}\\" -Recurse -Force',
              "```", "",
              "验证备份可用性：`python verify_backup.py <目录>`", ""]
    (BACKUP_ROOT / "VERSION_INDEX.md").write_text("\n".join(lines), encoding="utf-8")
    print(f"[index] {BACKUP_ROOT / 'VERSION_INDEX.md'}")


if __name__ == "__main__":
    tag_old()
    write_index()
