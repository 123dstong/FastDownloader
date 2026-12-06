## FastDownloader v1.0.0

Python 多线程下载器 + 网盘分享直链解析。

原生 socket 下载引擎（纯标准库实现 HTTP/1.1）+ 网盘登录态自动获取。

### 下载

| 文件 | 说明 |
|---|---|
| `FastDownloader-Setup-1.0.0.exe` | Windows 安装包（双击安装，含开始菜单 / 桌面快捷方式） |
| `FastDownloader-1.0.0-portable.zip` | 便携版（解压即用，无需安装） |

安装目录：`C:\Program Files\FastDownloader`

### 功能

**下载引擎**

- 原生 socket 引擎（`rawhttp.py`，纯标准库 HTTP/1.1）：keep-alive 连接池 / TCP_NODELAY / 自适应读块 / 停滞换连接
- 动态分片调度（线程超配 + worker pool，消除慢尾分片）
- 多源自动测速选源（`sources.py`）
- 多镜像竞速（`mirror.py`）
- 断点续传（`.tdmpart` + 每分片 `.state.json`，续传前校验 ETag / Last-Modified）
- 自适应反限流（418/429/503 → 冷却 + 并发减半，之后逐步恢复）
- 串行探路 + 逐级放大（先 1 条连接确认能出数据，再逐级加并发）

**网盘**

- 分享直链解析：百度 / 阿里 / 夸克 / UC / 迅雷 / 蓝奏 / 123云盘 / 移动云盘 / 天翼云盘，目录分享自动展开成多个任务
- **弹浏览器登录网盘**（CDP，纯标准库）：选网盘 → 弹浏览器登录 → 自动抓走 Cookie（含 HttpOnly），不用手工复制、不用给账号密码
- **自动读取凭证**：从本机浏览器 / 网盘客户端的 Cookie 库直接读登录态（DPAPI + AES-256-GCM），浏览器运行时也能读
- **我的网盘**：列自己网盘里的文件，勾选后多线程加速下载

### 实测性能（2026-11，Python 3.13 / Windows，100M 宽带）

| 场景 | 连接数 | 峰值 | 稳定段 |
|---|---:|---:|---:|
| modelscope 10.3GB | 64 | **120.7 MB/s** | 11.3 MB/s（= 线路上限） |
| modelscope 1.9GB | 64 | 38.2 MB/s | 8.3 MB/s |
| modelscope 189MB | 64 | 30.1 MB/s | 8.4 MB/s |
| hf-mirror 10.3GB | 64 | — | 7.1~8.2 MB/s |
| node 30MB | 64 | 21.8 MB/s | — |
| 本地 Range 服务器 50MB | 8 | **93.4 MB/s** | 跑满线速 |

### 使用

```bash
pip install -r requirements.txt
python main.py
```

命令行：

```bash
python main.py --download <URL> [目录] [连接数]   # 无界面下载
python main.py --selftest-browser-cookies        # 浏览器 Cookie 功能自检
python speedtest.py 40 64 [URL]                 # 测速基准
python mydrive_speed.py baidu /x.zip            # 网盘测速（含加速通道状态）
python -m unittest discover -s tests            # 全部测试
```

### 注意

- 百度网盘对**普通会员**禁用了网页版下载（下载按钮带 `is-need-level`），
  且**按账号限速**（实测约 0.088 MB/s）。想在百度上跑满速，请在
  **百度网盘 PC 客户端**里开启官方免费的「下载提速」
  （设置 → 传输 → 下载提速），开启后本软件会用同一账号的加速通道。
- 需要 Python 3.10+。核心下载只依赖 `requests`；
  `cryptography` 是「浏览器 Cookie 自动读取」的可选依赖。

### 合规

本工具仅做「用**你自己的**账号凭证把链接换成直链」，不绕过任何风控、不破解加密、
不共享账号。请遵守各网盘的服务条款。

MIT License
