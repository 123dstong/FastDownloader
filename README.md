# FastDownloader

**Python 多线程下载器 + 网盘分享直链解析**

一个用 Python 从零实现的高速下载器：原生 socket 引擎、多线程分段加速、多源测速、
多镜像竞速、断点续传，外加**网盘分享链接直链解析**（百度 / 阿里 / 夸克 / UC /
迅雷 / 蓝奏 / 123 云盘 / 移动云盘 / 天翼云盘）。

> 界面布局参考 TDM Fast 的经典结构，但**不依赖**原版可执行文件，
> 也不涉及任何激活/破解机制。

## 亮点

### 🚀 下载引擎

- **原生 socket 引擎**（`rawhttp.py`，纯标准库实现 HTTP/1.1）
  keep-alive 连接池 / TCP_NODELAY / 自适应读块 / 停滞换连接
- **动态分片调度**：线程数超配 + worker pool，消除慢尾分片
- **多源自动测速选源**（`sources.py`）：同一文件多个源时实测吞吐，自动挑最快的
- **多镜像竞速**（`mirror.py`）：多个镜像同时拉同一文件的不同区间
- **断点续传**：`.tdmpart` + 每分片 `.state.json`，续传前校验 ETag/Last-Modified
- **自适应反限流**：418/429/503 → 全体冷却 + 并发减半，之后逐步恢复
- **串行探路 + 逐级放大**：先 1 条连接确认能出数据，再逐级加并发

实测（2026-11，Python 3.13 / Windows，100M 宽带）：

| 场景 | 连接数 | 峰值 | 稳定段 |
|---|---:|---:|---:|
| modelscope 10.3GB | 64 | **120.7 MB/s** | 11.3 MB/s（= 线路上限） |
| modelscope 1.9GB | 64 | 38.2 MB/s | 8.3 MB/s |
| hf-mirror 10.3GB | 64 | — | 7.1~8.2 MB/s |
| 本地 Range 服务器 50MB | 8 | **93.4 MB/s** | 跑满线速 |

### ☁️ 网盘支持

- **分享直链解析**（`netdisk.py`）：粘贴分享链接即可下载，目录分享自动展开成多个任务
- **弹浏览器登录**（`login_window.py`）：选网盘 → 弹浏览器登录 → **自动抓走 Cookie**
  （含 HttpOnly），不用手工复制、不用给账号密码
- **自动读取凭证**（`browser_cookies.py`）：从本机浏览器 / 网盘客户端的 Cookie 库
  直接读登录态（DPAPI + AES-256-GCM），运行时也能读
- **我的网盘**（`mydrive.py`）：列自己网盘里的文件，勾选后多线程加速下载
- 支持：百度 / 阿里 / 夸克 / UC / 迅雷 / 蓝奏 / 123 云盘 / 移动云盘 / 天翼云盘

### 🖥️ 界面

Tkinter 实现（仅标准库）：侧边栏 + 任务列表 + 详情对话框
（下载状态 / 速度限制 / 下载完成选项），带每线程分片进度条与明细表。

## 安装

### Windows 用户（推荐）

| 方式 | 文件 |
|---|---|
| 安装包 | `installer/FastDownloader-Setup-1.0.0.exe`（双击安装，含开始菜单/桌面快捷方式） |
| 便携版 | `dist/FastDownloader-1.0.0-portable.zip`（解压即用，无需安装） |

### 从源码运行

```bash
pip install -r requirements.txt
python main.py
```

> Python 3.10+。核心下载功能只依赖 `requests`；
> `cryptography` 是「浏览器 Cookie 自动读取」功能的可选依赖（不装则该功能提示缺依赖）。

## 快速上手（网盘）

1. 工具栏点 **「🔑 登录网盘」** → 选网盘 → 弹浏览器登录
   → 登录成功后 Cookie 自动抓好并存进设置（不用复制任何东西）
2. 或者点 **「📂 自动读取」** —— 从已登录的浏览器 / 网盘客户端里直接读登录态
3. 点 **「🗂 我的网盘」** —— 列自己网盘的文件，勾选后「下载选中」
4. 回到主界面 → **新建任务** → 粘贴分享链接 → 开始下载

## 命令行

```bash
python main.py                          # GUI
python main.py --download <URL> [目录] [连接数]   # 无界面下载
python main.py --selftest-browser-cookies        # 浏览器 Cookie 功能自检
python speedtest.py 40 64 [URL]         # 测速基准
python mydrive_speed.py baidu /x.zip    # 网盘下载测速（含加速通道状态）
python -m unittest discover -s tests    # 跑全部测试
```

## 文档

- [README.md](README.md) —— 本文件（功能、性能、实测记录、接口踩坑）
- [执行方案.md](执行方案.md) —— 部署、备份/恢复、验收流程

## 合规

本工具仅做「用**你自己的**账号凭证把链接换成直链」，不绕过任何风控、不破解加密、
不共享账号。请遵守各网盘的服务条款。

> ⚠ 百度网盘对**普通会员**禁用了网页版下载（下载按钮带 `is-need-level`），
> 且**按账号限速**（实测约 0.088 MB/s）。想在百度上跑满速，
> 请在**百度网盘 PC 客户端**里开启官方免费的「下载提速」
> （设置 → 传输 → 下载提速），开启后本软件会用同一账号的加速通道。

## License

MIT

## 网盘分享链接支持

直接在「添加下载任务」里粘贴分享链接（整段分享文案也行），程序会自动识别网盘类型
并换成直链下载。提取码支持 `?pwd=xxxx`、`提取码:xxxx`、`#tq=xxxx` 等写法。

| 网盘 | 域名 | 识别 | 列文件（免登录） | 取直链 |
|---|---|:--:|:--:|:--:|
| 百度网盘 | `pan.baidu.com` | ✅ | ✅ | 需 BDUSS |
| 阿里云盘 | `alipan.com` / `aliyundrive.com` | ✅ | ✅ | 需 access_token |
| 夸克网盘 | `pan.quark.cn` | ✅ | ✅ | 免登录仅图片，其余需 Cookie |
| UC 网盘 | `fast.uc.cn` / `drive.uc.cn` | ✅ | ✅ | 需 Cookie |
| 迅雷云盘 | `pan.xunlei.com` / `thunder://` | ✅ | ❌ | `thunder://` 直链可用 |
| 蓝奏云 | `lanzou*.com` | ✅ | ✅ | ✅（重定向直链） |
| 123 云盘 | `123pan.com` | ✅ | ✅ | 视分享方流量包 |
| 移动云盘 | `yun.139.com` | ✅ | ❌ | 需 Authorization |
| 天翼云盘 | `cloud.189.cn` | ✅ | ❌ | 需 AccessToken |

### 配置凭证（选项 → 网盘账号）

每行一条，`网盘名=凭证内容`：

```text
baidu=BDUSS=xxxx; STOKEN=xxxx
quark=__pus=xxxx
uc=__pus=xxxx
aliyun=refresh_token=xxxx
123pan=authorization=Bearer xxxx
```

拿 Cookie 的方法：浏览器登录网盘 → F12 开发者工具 → Console → 执行
`document.cookie` → 全选复制。

### 🔑 弹浏览器登录网盘（最省事，推荐）

不想装客户端、不想找已有登录态、或者就是想用**自己的账号**下文件 ——
点工具栏 **「🔑 登录网盘」**：

1. 选网盘（百度 / 阿里 / 夸克 / UC / 123 云盘 / 天翼 / 移动 / 迅雷）
2. 程序弹出一个**独立浏览器窗口**，直接停在网盘**登录页**
   （百度 → `https://yun.baidu.com/`）
3. 你正常登录（扫码、账号密码都行）
4. 登录成功后程序**自动抓走 Cookie（含 HttpOnly 的 `__pus`/`BDUSS`）**，
   窗口自动关闭，凭证直接写进设置
5. 回去粘贴分享链接就能下

实现：**Chrome DevTools Protocol（CDP）**，纯标准库、零第三方依赖。

| 特点 | 说明 |
|---|---|
| 独立配置目录 | 浏览器用临时 profile，**不碰你日常浏览器的登录态**，也不会串号 |
| Cookie 明文读取 | 通过 CDP 直接读，不解密浏览器数据库、不受"浏览器锁库"限制 |
| 临时目录即用即删 | 登录窗口关闭后自动清理 |
| 支持多浏览器 | Edge / Chrome / 搜狗 / 360（自动探测） |

> 为什么不用内嵌 WebView：本机没有 `WebView2Loader.dll`（只有 Runtime），
> CDP 是同等效果里最稳的纯标准库方案。

### 🌐 浏览器取直链（百度等风控严的网盘走这条）

百度的 web 端取直链要一整套**动态参数**（`bdstoken` / `logid` / `sekey` /
`sta_dx` / `sta_cs` / `csl` / `tsl` / `to` / `size`…），
其中 `sta_dx` 那组是网页版点"下载"按钮时前端**动态申请**的（走"下载提速"通道），
手工拼参数很容易 `errno 2` 撞墙。

所以：**让真实浏览器去点**。在「添加下载任务」里粘贴链接后点
**「🌐 浏览器取直链…」**：

1. 弹浏览器 → 登录（扫码/账号密码）
2. 程序自动打开分享页（带提取码）、点「下载(114.5M)」、在弹出的下载配置框里点「继续下载」
3. 从浏览器的网络响应里**抓到他拿到的直链**
4. 顺带把登录态 cookie 存进设置 → 自动开始下载

全程模拟真人操作，不猜参数。

**实测踩到的坑**（都已处理）：

| 坑 | 现象 | 处理 |
|---|---|---|
| 分享被重定向 | 打开 `/s/xxx` 后跳到 `yun.baidu.com/disk/main` | 说明这个分享**就是你自己网盘里的文件**，改成在网盘列表里点那一行的下载图标（实测 DOM：`DIV.wp-s-pan-list__file-name`，行是 `TR.wp-s-pan-table__body-row`） |
| 下载按钮悬浮才出现 | 行内找不到下载图标 | 先 `mouseover` 触发 → 点不到就点行首复选框**选中文件** → 再点顶部工具栏「下载」 |
| 弹「下载配置」框 | 点完"下载"没反应 | 还要再点**「继续下载」**（不是"普通下载"，老版界面才有那个） |
| dlink 不在请求 URL 里 | 只在 JSON 响应体里 | 用 `Network.getResponseBody` 抓**响应体**，并额外 hook 页面里的 `fetch`/`XHR` 兜底 |
| SPA 渲染慢 | 刚打开页面找不到文件行 | `wait_file_row()` 轮询等渲染完成（最多 25 秒） |

**拿到的直链长这样**（带百度"下载提速"通道参数，和 `filemetas` 给的不一样）：

```
https://d.pcs.baidu.com/file/<md5>?fid=<uk>-250528-<fsid>&rt=pr
  &sign=...&expires=1h&chkv=1&chkbd=1&chkpc=et&dp-logid=...
```

`chkv/chkbd/chkpc` 这几个参数是 web 端直链**没有**的，也是能下的关键。

**另外还可以在页面里直接调百度的 API**（`$.ajax` / `fetch`），
这样浏览器会自动带上正确的 cookie、Referer 和前端该加的隐藏参数：

```js
// 在页面上下文里发请求（eval 会自动 awaitPromise）
new Promise(function (resolve) {
  $.ajax({
    url: '/api/filemetas?dlink=1&fsids=[<fsid>]&target=<uk>&web=1',
    xhrFields: {withCredentials: true},
    success: resolve
  });
});
```

### ⚠️ 百度网页版对普通会员禁用下载（实测）

百度网盘 v20 网页版的文件行下载按钮 class 里带 **`is-need-level`**：
**普通会员（`vip_type=0`）点了没有任何反应，也不会发请求** ——
连点工具栏「下载」和弹框里的「继续下载」也一样。

| 情况 | 结果 |
|---|---|
| 游客 | 能列文件，点下载被拦 |
| **普通会员（你的账号）** | 能列文件，**点下载无反应**（按钮 `is-need-level`） |
| SVIP | 网页版可下载 |

所以**百度直链这条路对普通会员是走不通的**（不是我们程序的问题）。
可行的替代：

1. **用百度网盘客户端下载**（客户端不受网页版这个限制），本软件负责
   *解析分享 → 列出文件 → 唤起客户端下载*；
2. 换用**不限速的网盘**（阿里云盘填 `refresh_token` 后直链通常不限速、
   夸克会员才放开、蓝奏云完全免登录）。

### 🗂 我的网盘（下载自己网盘的文件 —— 换赛道，绕开分享通道的限制）

工具栏点 **「🗂 我的网盘」**：

1. 选网盘（百度 / 阿里 / 夸克 / UC / 123 云盘）
2. 列出**自己网盘**里的文件（目录可逐层进入）
3. 勾选文件 → 「下载选中」→ 选保存目录 → 自动建任务
4. 交给本软件的**原生多线程引擎**（`rawhttp.py`）分段加速

**为什么走这条道**（实测 2026-11-28）：

- 百度**分享链接**的 web 下载被会员等级卡住
  （下载按钮 class 带 `is-need-level`，普通会员点了没反应）；
- 但**自己网盘里的文件**能正常拿到直链并下载：

  ```
  GET /rest/2.0/pcs/file?method=download&path=<绝对路径>&app_id=498065
    → 302 → Location（带 sta_dx/sta_cs/csl/tsl 等提速参数，有效期 8 小时）
  ```

- 直链**可复用**（不是一次性）、**支持并发 Range** → 多线程分段加速可用
- ⚠ 必须 `Accept-Encoding: identity`（百度返回**损坏的 gzip**）
- 用**客户端 UA** 更稳：`netdisk;6.7.1.9;PC;PC-Windows;...`

**测速工具**（确认加速通道是否生效）：

```bash
python mydrive_speed.py baidu /Typora.zip
```

输出会报告 `sta_cs`（= 服务端下发的加速通道状态）：

| `sta_cs` | 含义 | 速度 |
|---|---|---|
| `0` | **未开启**客户端「下载提速」 | 普通会员约 **0.08 MB/s** |
| `1` | 已开启，走 P2P 加速 | 官方实测 **2~10 MB/s** |

**⚠ 想真正提速，只有一个办法**：在**百度网盘 PC 客户端**里开启官方免费提速 ——
设置 → 传输 → **「下载提速」** → 开启（同意《带宽共享与加速服务协议》）。
这是用你的闲置上传带宽换下载加速，**官方支持、无账号风险**。
开启后重新跑一次测速脚本，看 `sta_cs` 是否变成 1、速度是否上去。

> 客户端的提速开关状态是**加密存储 + 反篡改**（`anti_tamper=1`），
> 程序读不到也改不了，只能由你在客户端界面手动开。

### ✅ 从浏览器自动读取（不用复制，也不用你给任何账号密码）

上面的手工步骤可以整个跳过 —— 工具栏点 **「📂 自动读取」**（一步到位，读完自动保存），
或「选项 → 网盘账号 → **📂 从浏览器自动读取**」，
会直接从本机浏览器的 Cookie 库里把网盘凭证读出来填好：

| 步骤 | 说明 |
|---|---|
| 1 | 自动探测已安装的浏览器：Chrome / Edge / Brave / Opera / 360 / QQ / **搜狗** / Vivaldi，以及**网盘客户端**（百度网盘） |
| 2 | 读 `Local State` 里的 AES-256 密钥（DPAPI 解），再解 `Cookies` 库的 `v10`/`v11` 密文（客户端的 cookie 是明文，直接读） |
| 3 | 按域名筛出网盘相关的 cookie，拼成 `网盘名=凭证内容` 的配置行 |
| 4 | 覆盖全量 cookie，**HttpOnly 的也一起拿到**（`__pus` 不再取不到） |
| 5 | 多个来源**合并**（客户端给登录态 BDUSS，浏览器给游客 cookie），关键 cookie 优先 |

**你全程不需要提供账号、密码、Token**，程序只是读本机浏览器已经解密好的登录态。

实测（2026-11-28，Chrome 605 条 + 搜狗 392 条 cookie 全样本）：

- 解密依赖 `cryptography`（已进 `requirements.txt`）
- **密钥派生**：`Local State` → `os_crypt.encrypted_key` → base64 → 去 `DPAPI` 前缀
  → Windows DPAPI 解密 → 得到的 32 字节**直接**就是 AES key，
  **不做任何哈希派生**（Chrome / 搜狗 / Edge 全都实测通过）
  ⚠ 别和另一个 SHA-256 搞混：cookie 明文里带的 `sha256(host_key)` 前缀是
  **明文自带**的校验前缀，跟密钥派生无关
- 明文结构是 **`sha256(host_key) + cookie值`** —— 前 32 字节是域名的 SHA-256，
  **不是 cookie 值的一部分**；这个规则是自校验的（前缀对得上才剥，对不上原样保留），
  所以标准 Chrome 和这个变体都能正确处理
- cookie 值必须用 **latin-1** 解码：cookie 本质是字节，latin-1 能无损往返，
  保证放得进 HTTP Cookie 头（用 utf-8 解码会产生 U+FFFD，发请求时
  `UnicodeEncodeError: 'latin-1' codec can't encode`）
- 验证：11 条有公开格式规范的 cookie 全部结构正确（BAIDUID/MUID/MSCC/MSFPC…），
  全部可无损放进 HTTP 头

**搜狗高速浏览器的两个特例**（实测）：

- 用户数据在 `%APPDATA%\SogouExplorer\Webkit\`，Cookies 在 `Webkit\Default\Cookies`
  （**不是** `User Data` 结构），多 profile 是 `Profile 4294967295`（搜狗的"用户2"）
- **搜狗不独占锁 Cookie 库** —— 浏览器开着也能直接读，不用关浏览器。
  程序会先试探能否复制：能复制就直接读（搜狗），不能才提示"请先退出浏览器"
  （Chrome / Edge）

### ✅ 也能从**网盘客户端**里读（百度网盘）

实测（2026-11-28）：装了百度网盘 PC 客户端（v8.10.5）且已登录时，
程序能从它的 Chromium Cookie 库直接读出 **`BDUSS` + `STOKEN`**：

| 来源 | 路径 | 加密情况 |
|---|---|---|
| 百度网盘客户端 | `%APPDATA%\baidunetdisk\Network\Cookies` | **明文**（不用解密） |

客户端的 `PersonalSetting.xml` / `XepConfig.dat` 等是**加密**的（读不了），
但它的 Cookie 库是明文的 —— 所以走 Cookie 库这条路最省事。
客户端**运行时也能读**（不锁库），不用退出。

**客户端 + 浏览器的凭证会合并**：客户端给登录态（BDUSS/STOKEN），
浏览器给分享页解析要用的游客 cookie（BAIDUID/BDCLND/PANWEB…），
两者拼成一行 `baidu=...`，缺一个都可能取不到直链。

### ⚠️ 百度风控：分享页解析**必须用游客态**

实测：带着 `BDUSS` 访问分享页会被百度风控 —— 分享页直接 **404**、
提取码校验返回 **errno 105**；而**游客态**访问完全正常。

所以程序的做法是：

```
分享页解析（init / verify / share 页 / list / tplconfig）→ 只用游客 cookie
取直链（sharedownload / transfer / filemetas）           → 才注入 BDUSS/STOKEN
```

另外 **errno 105 = 百度风控限流**（同一 IP 短时间反复验证提取码会触发，
连别的分享链接也会一起 105），**不是提取码错误**。程序会先清 cookie 重试一次，
仍失败会明确提示"被风控限流，请等几分钟或换网络"，不会误报成提取码错误。

**✅ 已做「提取码验证缓存」**：verify 成功拿到的 `randsk`（BDCLND）**有效期约 2 小时**，
程序会缓存到 `%APPDATA%\FastDownloader\sekey_cache.json`，
2 小时内重复下同一个链接**不再打 verify**，从根上避免触发风控。

### 🔑 百度取直链必须带 `bdstoken` + `logid`

这是**抓百度前端 JS 得到的关键规则**（`disk-share/js/boot_*.js`）：

```js
var jsTokenApiRegExp = /api\/(download|sharedownload)/;
// 前端对这两个接口统一追加：
//   &channel=chunlei&web=1&app_id=250528&bdstoken=<token>&logid=<base64(BAIDUID)>
```

**缺 `bdstoken` 会一直返回 errno 2（参数错误）** —— 看起来像"签名错误"，
其实是少了这个 CSRF token。`bdstoken` 从
`GET /api/loginStatus` → `login_info.bdstoken` 取，程序已自动带上。

### 📌 百度「个人盘直链」在 web 端下不了（403 sign error）

用 `GET /api/filemetas?dlink=1&fsids=[fid]&target=<uk>` 能拿到 dlink，
但那是 `d.pcs.baidu.com` 的**个人盘直链**，web 端下载会返回：

```
403 {"error_code":31362,"error_msg":"sign error"}
```

（换成 `pan.baidu.com` 则报 `HandleReqDto.sta_dx/sta_cs/csl/tsl/to/size` 缺参数 ——
那是百度"下载提速"通道的参数，只有网页版点下载按钮时前端才会去申请。）

所以**分享直链**（走 `sharedownload` 拿到的 `d.pcs` / `pcsdata` 域）才是
web 端能下的那种。程序优先用分享直链，转存 / 个人盘直链只作兜底。

**浏览器运行时 Cookie 库被独占锁住**（Chrome / Edge：复制、sqlite 直连、
`CopyFileW` 全部 `WinError 32`）时，界面会提示并提供
**一键关闭浏览器后重读**（先温和 `taskkill /T`，2 秒后还没退就 `/F`）。

打包后可用 `FastDownloader.exe --selftest-browser-cookies` 自检模块是否就位
（验收脚本 `verify_build.py` 会自动跑这一项，避免"源码能跑、打包后缺模块"）。

### ⚠️ Cookie 里的 HttpOnly 坑（夸克/UC 必看）

夸克和 UC 的关键登录 cookie 是 **`__pus`**，它是 **HttpOnly**，
所以在 Console 执行 `document.cookie` **看不到它**！只复制 `document.cookie`
的结果会被服务端当成游客（报 `require login [guest]`）。

正确取法（任选其一）：

1. F12 → **Application(应用)** → **Cookies** → `https://pan.quark.cn` →
   复制所有条目（能看到 HttpOnly 的）
2. F12 → **Network(网络)** → 刷新页面 → 点任意请求 →
   **Request Headers** → 复制整条 `Cookie:` 头
3. 直接用软件里的 **「选项 → 网盘账号 → 粘贴浏览器 Cookie 自动识别」** 按钮，
   它会自动识别网盘、检查登录态完整性、并在缺关键 cookie 时给出取法提示

软件内置的诊断会明确告诉你缺哪个 cookie，例如：

```
缺关键 cookie __pus。
注意：__pus 通常是 HttpOnly，在 Console 执行 document.cookie 看不到！
正确取法：F12 → Application(应用) → Cookies → https://pan.quark.cn → 复制对应条目；
或 Network → 任意请求 → Request Headers → 复制整条 Cookie。
```

### 已知限制

- 百度/阿里/夸克/UC 的**直链必须登录态**，这是网盘官方策略，程序不能绕过；
  但文件列表、文件名、大小都能免登录拿到，失败时界面会明确提示要填什么。
  填了凭证后，程序会先试分享直链，失败则自动走「转存到自己网盘再取直链」的兜底路径。
- 阿里云盘「快传」链接（`/t/xxx`）不是普通分享链接，需要登录态，
  建议先用 App「保存到我的网盘」再下载。
- 夸克免登录只能下载图片；其它文件请填 Cookie。
- 123 云盘直链受分享方流量包限制（接口返回 5112）。

### 各家「直链是否要登录」速查

> **匿名直链探测结论（2026-11-28）**：把百度 10 个候选下载接口全部匿名打了一遍
> （`sharedownload` / `FILEDOWNLOAD` / `personal/file` / `filemetas` dlink / `rest/2.0/xpan/...`），
> 全部要登录（`need verify`、errno 9019/8001/2/-6）；阿里 `adrive/v2/file/get_download_url`
> 接口存在但返回 `AccessTokenInvalid: access token is blank`（匿名 `x-share-token` 只够列文件）；
> 夸克/UC 游客态下 `.7z` 直接 401。**唯一完全免登录的只有蓝奏云**（跟随重定向）。
> 换句话说：这不是本程序没做，而是官方策略如此。

| 网盘 | 免登录能做到 | 需要凭证才能做到 |
|---|---|---|
| 百度 | 校验提取码、列文件、拿文件名/大小 | 取直链 |
| 阿里 | 拿 share_token、列文件 | 取直链 |
| 夸克 | 拿 stoken、列文件、下载**图片** | 下载其它文件 |
| UC | 同夸克 | 同夸克 |
| 123 云盘 | 列文件 | 取直链（且受分享方流量包限制） |
| 蓝奏云 | **完全免登录**（跟随重定向） | — |

## Performance Tuning

### 双引擎架构

| 引擎 | 说明 |
|---|---|
| **原生套接字引擎**（默认） | `rawhttp.py`，纯标准库实现 HTTP/1.1：自己发包、自己解析、自己落盘。绕开 urllib3 的分块解码与连接池锁，收到即写盘 |
| requests 引擎 | 自动回退路径，代理场景或原生引擎不可用时启用 |

### 原生引擎的加速手段

1. **动态分片队列** — 文件切成比连接数多 4 倍的小片，worker 循环领取，慢连接不拖进度线
2. **每线程独立 Session/连接池** — 无跨线程锁竞争
3. **keep-alive 连接复用** — 连接跨分片复用，TLS 握手只付一次
4. **自适应读块** — 64KB 起（首字节快），连接快时放大到 2MB（系统调用少）
5. **Socket 调优** — `TCP_NODELAY` + 8MB `SO_RCVBUF`
6. **禁 gzip** — `Accept-Encoding: identity`
7. **串行探路 + 逐级放大** — 先 1 条连接确认能出数据，再逐级加并发。服务端常按"文件+并发数"排队（大文件尤其明显），直接开满会全部卡死
8. **快速换连接** — 停滞超时（默认 8 秒）就丢掉旧连接重建，新连接可能立刻被服务端放行（实测 hf-mirror 随机放行时这一项把速度从 5.3 提到 7.4 MB/s）
9. **不预分配文件** — 预分配 1.9GB 要 4.9 秒，改为"边下边长"，完成时补齐
10. **停滞检测** — 15 秒无数据即换连接重试
11. **自适应反限流** — 418/429/503 → 全体冷却 + 并发减半，之后逐步恢复
12. **多镜像竞速** — 多个镜像同时拉同一文件的不同区间，突破单源限速

### 实测数据（2026-11，Python 3.13 / Windows）

| 场景 | 连接数 | 峰值 | 稳定段 | 备注 |
|---|---|---|---|---|
| modelscope 10.3GB 大文件 | 64 | **120.7 MB/s** | 11.3 MB/s | 峰值是建连突发；稳定段=线路上限 |
| modelscope 1.9GB | 64 | 38.2 MB/s | 8.3 MB/s | 60 秒下 473 MB |
| modelscope 189MB | 64 | 30.1 MB/s | 7.1 MB/s | 完整下载并校验 |
| hf-mirror 10.3GB | 64 | — | 7.1-8.2 MB/s | 服务端随机放行，快速换连接后三种模式基本等价 |
| node 30MB（npmmirror） | 64 | 21.8 MB/s | — | 4.3 秒完成 |
| 本地 Range 服务器 50MB | 8 | **93.4 MB/s** | 跑满线速 | 内容哈希一致 |

### 关于速度上限（重要）

**这台机器的宽带上限约 11 MB/s（≈90 Mbps）**，已实测确认：

| 连接数 | 8 | 16 | 32 | 64 | 128 | 192 |
|---|---|---|---|---|---|---|
| 速度 MB/s | 10.93 | 11.19 | 11.31 | 11.27 | 11.41 | 11.40 |

单连接连续拉也是 10.46 MB/s —— **加连接数完全无效，撞的是线路带宽**。
引擎已经"打满带宽"（11.4 MB/s ≈ 单连接上限的 109%）。

想要 100 MB/s 持续速度，需要：千兆及以上宽带 + 不限速源（GitHub / 海外 CDN / 自家 OSS）。
瞬时峰值超过 100 MB/s 是可以做到的（新建连接时服务端会给突发额度）。

### 不同源的差异很大（实测）

同一台机器、同一个引擎，源不同差 30 倍：

| 源 | 稳定速度 | 原因 |
|---|---|---|
| modelscope | 11 MB/s | 每 IP 限速，与连接数无关 |
| hf-mirror（小文件） | 3 MB/s | 大文件排队，连接多反而被限 |
| hf-mirror（10GB） | 0.2 ~ 8.2 MB/s | 服务端随机放行 |
| GitHub（本机） | 0 | 被墙，握手 17 秒 |

所以「自动选源」和「快速换连接」是速度的关键，不是单纯加连接数。

## 网盘接口实测记录（2026-11-28）

用真实分享链接跑出来的结果，顺便记录了各家接口的坑：

| 网盘 | 实测结论 | 踩过的坑 |
|---|---|---|
| 百度 | `share/verify`（POST）✅ → 分享页抠 `shareid`/`share_uk` ✅ → `share/tplconfig` 拿 sign ✅ → `share/list` ✅ → 直链需 BDUSS | **uk 的键名是 `share_uk` 不是 `uk`**；`"uk":0` 是噪声，匹配到就报 errno -7。`share/verify` 必须 POST（GET 报 errno -12）。**分享页会返回损坏的 gzip**（声明 gzip 但内容不是），requests 直接抛 `ContentDecodingError` → 已加 `Accept-Encoding: identity` + 自动重试。**带 BDUSS 访问分享页会被风控**（404 / errno 105）→ 解析改走游客态，只在取直链时注入登录态。**取直链必须带 `bdstoken`+`logid`**（抓前端 JS 得出，缺了必 errno 2）。**errno 105 = IP 级限流**，不是提取码错 → 已加 2 小时 `randsk` 缓存 |
| 阿里 | `v2/share_link/get_share_token` ✅ → `adrive/v3/file/list` ✅ → 直链返回 **410** | 连续列目录会 **429 限流**（要退避重试）；匿名取直链已被封 |
| 夸克 | `sharepage/token` ✅ → `sharepage/detail` ✅ → **`file/download`** ✅ | 下载接口**不是** `sharepage/download`（404）；参数是 `fids_token` 不是 `share_fid_tokens`；成功包络是 `status:200`+`code:0`；**免登录只能下图片**（401 `pc web guest only allows single image`） |
| UC | 与夸克同架构 | 业务接口在 **`pc-api.uc.cn`**，不是 `drive.uc.cn`（后者只做 SPA fallback，返回 404 HTML） |
| 123 云盘 | `yun.123pan.com/b/api/share/get` ✅ → `share/download/info` ✅ | 域名是 **`yun.123pan.com`** 不是 `www.123pan.com`；有提取码时**不能传空 SharePwd**（400）；流量包用完返回 5112 |
| 蓝奏云 | 跟随重定向即可 ✅ | — |

顺带修掉一个**无限递归**隐患：服务端返回自引用目录时会无限展开，
现在有目录去重 + 20 层深度上限。

## Requirements

- Python 3.10+
- `requests` (installed via `requirements.txt`; `urllib3` comes with it)
- `cryptography` (浏览器 Cookie 自动读取用；不装则该功能在界面上提示缺依赖)

### 安装包（Inno Setup）

| 项目 | 值 |
|---|---|
| 安装包 | `installer\FastDownloader-Setup-1.0.0.exe`（~16 MB） |
| 默认目录 | `C:\Program Files\FastDownloader` |
| 卸载 | 控制面板「卸载程序」，或 `unins000.exe /VERYSILENT` |
| 便携版 | `dist\FastDownloader-1.0.0-portable.zip`，解压即用 |

**安装注意事项**：

- 改名前的旧包（`TDMFastClone`）**必须先卸载**，否则会残留旧目录
  和旧开始菜单项。新包的 `AppId` 已改，与旧包视为不同产品。
- 卸载新包时会顺带清理遗留的 `C:\Program Files\TDMFastClone`。
- 旧配置 `%APPDATA%\TDMFastClone` **不会**被删 —— 程序启动时自动迁移到
  `%APPDATA%\FastDownloader`（新目录已有数据时以新目录为准，不覆盖）。
- 安装包**不会**在安装结束时自动打开 README（`isreadme` 已被去掉）——
  自动打开在文件被占用/被杀软扫描时会报
  `ShellExecuteEx failed; code 2147746293`。

## Usage

完整中文执行方案见 **[执行方案.md](执行方案.md)**（含环境准备、调优建议、FAQ）。

```bash
pip install -r requirements.txt
python main.py          # GUI
python speedtest.py 40 64 [URL]   # headless speed benchmark
python main.py --selftest-browser-cookies   # 浏览器 Cookie 自动读取自检
python -m unittest discover -s tests -v   # run all tests
```

Windows 一键脚本：

| 脚本 | 作用 |
|---|---|
| `启动.bat` | 双击启动 GUI（自动检测 Python 与依赖） |
| `运行测试.bat` | 双击运行全部 132 个测试 |
| `运行测速.bat 30 64 [URL]` | 无界面测速 |
| `运行.ps1 -Test` / `-Speed` | PowerShell 版（自动找 py/python/python3） |

### Key Functions

- **Add Task**: "＋ 添加URL" or 任务(T) → 新建任务 (Ctrl+N)
- **Start/Pause**: 开始 (F1) / 暂停 (F2) / 恢复 (F5)
- **Detail**: 详情 (F3) or double-click a task → per-thread progress & speed
- **Rate Limiting**: 全局限速 (KB/s) in the toolbar, or per-task in 速度限制 tab
- **Completion**: 下载完成选项 tab (notify / open folder / run command)
- **Global options**: 选项(O) → 选项... (Ctrl+S) — connections, limits, default
  directory, proxy, completion action

## File Structure

- `models.py` - data models (`DownloadTask`, `Segment`, `AppSettings`), JSON stores,
  formatting helpers
- `downloader.py` - `SpeedMeter`, `RateLimiter`, `SegmentDownloader`, `Engine`
- `rawhttp.py` - **原生套接字 HTTP/1.1 引擎**（零第三方依赖，含 keep-alive 连接池）
- `mirror.py` - 多镜像竞速下载
- `sources.py` - 多源自动测速选源
- `netdisk.py` - **网盘分享直链解析**（9 家网盘的识别 / 提取码 / 文件列表 / 直链）
- `netdisk_cookies.py` - **浏览器 Cookie 导入与登录态诊断**（含 HttpOnly 检测）
- `browser_cookies.py` - **从本机浏览器自动读 Cookie**（DPAPI + AES-256-GCM 解密，
  自动关浏览器重试，输出可直接粘贴的配置行）
- `login_window.py` - **弹浏览器登录网盘**（CDP，登录后自动抓 Cookie）
- `mydrive.py` - **我的网盘**（列自己网盘文件 + 取带提速参数的直链）
- `mydrive_window.py` - 我的网盘 GUI 窗口（勾选文件 → 建下载任务）
- `mydrive_speed.py` - 网盘测速工具（报告 `sta_cs` 加速通道状态）
- `gui.py` - Tkinter UI (main window, add-task dialog, detail dialog, options dialog)
- `main.py` - entry point
- `speedtest.py` - headless benchmark against any URL
  (`python speedtest.py 30 64 [URL]`)
- `tests/test_core.py` - unit tests (segment planning, resume state, rate limiter,
  speed meter, persistence, all-settings round-trip)
- `tests/test_integration.py` - integration tests against a local Range-capable
  HTTP server (content integrity, pause/resume, rate limiting, 418 recovery,
  delete-while-downloading)
- `tests/test_netdisk.py` - 网盘识别/提取码/各网盘 Provider 离线单测（假响应）
- `tests/test_netdisk_integration.py` - 网盘链接端到端下载集成测试
- `tests/test_netdisk_cookies.py` - Cookie 导入与登录态诊断单测
- `tests/test_browser_cookies.py` - 浏览器 Cookie 自动读取单测（含真实 DPAPI 往返、
  合成 Chromium 配置库、sha256 前缀、latin-1 头安全）
- `test_live_netdisk.py` - 真实网盘 API 连通性检查（需联网，手动跑）
- `check_netdisk.py` - **网盘自检工具**（`python check_netdisk.py` 逐个网盘测直链）
- `smoke_gui.py` - GUI 冒烟测试（真实创建窗口 + 打开各对话框）
- `verify_build.py` - 打包产物验收（启动 exe + 跑测试 + 验 exe 内浏览器 Cookie 模块）
- `verify_installer.py` - **安装包验收**（静默安装 → 查目录名/文件 → 启动 exe → 卸载）

## Limitations & Notes

- Full-speed segmented download requires servers that support HTTP Range requests;
  otherwise the engine falls back to a single connection stream
- Speed is bounded by the source/server (per-connection and per-IP throttling)
- Works on Windows, macOS, and Linux
- Implemented from scratch using only `requests` + the standard library,
  without reverse-engineering or activation bypass
- **网盘直链受各家官方策略限制**：本工具做的是"用你自己的账号凭证把分享链接换成直链"，
  不绕过任何风控、不破解加密、不共享账号。请遵守各网盘的服务条款
- 阿里云盘「快传」链接（`/t/xxx`）不是普通分享链接，需要登录态，
  建议先用 App「保存到我的网盘」再下载
- 网盘直链有时效（几秒到几分钟），长任务中途可能失效 —— 下次启动会重新解析

## 快速上手（网盘）

1. 打开软件 → 点工具栏 **「🔑 登录网盘」**
   - 选网盘 → 弹出浏览器 → 登录（扫码/账号密码都行）
   - 登录成功后 Cookie 自动抓好并存进设置，**不用复制任何东西**
2. 回到主界面 → **新建任务** → 粘贴分享链接 → 开始下载
   - 不想登录也行：点 **「📂 自动读取」** 从本机浏览器/客户端读已有登录态
   - 或者点 **「网盘账号」** 手动粘贴 Cookie

想快速确认哪些网盘能用？命令行跑 `python check_netdisk.py`。
