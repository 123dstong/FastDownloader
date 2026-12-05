<#
    FastDownloader - 一键启动（PowerShell 版）
    用法: 右键 "运行.ps1" → 使用 PowerShell 运行
          或在终端执行: powershell -ExecutionPolicy Bypass -File "运行.ps1"

    - 自动检测 Python（支持 py / python / python3）
    - 缺失依赖时自动 pip install
    - 附加参数会透传给 main.py
#>
param(
    [switch]$Test,      # 运行测试而不是 GUI
    [int]$Seconds = 30, # 测速时长（配合 -Speed）
    [int]$Connections = 64,
    [switch]$Speed      # 只做测速
)

$ErrorActionPreference = "Continue"
Set-Location -Path $PSScriptRoot

function Find-Python {
    foreach ($cand in @("py", "python", "python3")) {
        $cmd = Get-Command $cand -ErrorAction SilentlyContinue
        if ($cmd) {
            # py 需要 -3 参数
            if ($cand -eq "py") { return @("py", "-3") }
            return @($cand)
        }
    }
    return $null
}

$py = Find-Python
if (-not $py) {
    Write-Host "[错误] 未找到 Python。" -ForegroundColor Red
    Write-Host "请安装 Python 3.10+ 并勾选 Add to PATH: https://www.python.org/downloads/" -ForegroundColor Yellow
    Read-Host "按回车退出"
    exit 1
}

$exe = $py[0]
$prefix = if ($py.Count -gt 1) { $py[1..($py.Count - 1)] } else { @() }

Write-Host "[检查] 依赖 requests ..." -ForegroundColor Cyan
& $exe @prefix -c "import requests" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "[安装] pip install -r requirements.txt" -ForegroundColor Cyan
    & $exe @prefix -m pip install -r requirements.txt
}

Write-Host "[检查] 依赖 cryptography（浏览器 Cookie 自动读取）..." -ForegroundColor Cyan
& $exe @prefix -c "import cryptography" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "[安装] pip install cryptography" -ForegroundColor Cyan
    & $exe @prefix -m pip install cryptography 2>$null
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[警告] cryptography 安装失败，浏览器 Cookie 自动读取将不可用。" -ForegroundColor Yellow
    }
}

if ($Test) {
    Write-Host "[测试] 运行全部测试 ..." -ForegroundColor Green
    & $exe @prefix -m unittest discover -s tests -v
    Read-Host "按回车退出"
    exit $LASTEXITCODE
}

if ($Speed) {
    Write-Host "[测速] $Seconds 秒 / $Connections 连接" -ForegroundColor Green
    & $exe @prefix -u speedtest.py $Seconds $Connections
    Read-Host "按回车退出"
    exit $LASTEXITCODE
}

Write-Host "[启动] FastDownloader ..." -ForegroundColor Green
& $exe @prefix main.py
if ($LASTEXITCODE -ne 0) {
    Write-Host "[错误] 程序异常退出（退出码 $LASTEXITCODE）" -ForegroundColor Red
    Read-Host "按回车退出"
}
