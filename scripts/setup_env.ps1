# 初始化开发环境（Windows 原生）
#
# 做三件事：
#   1. 在 C 盘创建 venv（企业安全客户端只允许 C 盘可执行文件访问 Docker 命名管道）
#   2. 把项目内的 .venv 建成指向它的目录联接（junction），让 `uv run` / `uv sync` 直接用对
#   3. 同步依赖并跑一次环境自检
#
# 用法：powershell -ExecutionPolicy Bypass -File .\scripts\setup_env.ps1
# 自定义位置：... -VenvPath D:\envs\sandbox-agent   （不推荐放 D 盘）

param(
    [string]$VenvPath = "$env:USERPROFILE\.venvs\sandbox-agent"
)

$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $PSScriptRoot
$link = Join-Path $root ".venv"

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    throw "找不到 uv：请先安装 https://docs.astral.sh/uv/"
}

Push-Location $root
try {
    if (-not (Test-Path $VenvPath)) {
        Write-Host "==> 在 $VenvPath 创建虚拟环境" -ForegroundColor Cyan
        uv venv $VenvPath
        if ($LASTEXITCODE -ne 0) { throw "uv venv 失败（exit $LASTEXITCODE）" }
    } else {
        Write-Host "==> 复用已有环境 $VenvPath" -ForegroundColor DarkGray
    }

    if (Test-Path $link) {
        $item = Get-Item $link -Force
        if ($item.LinkType -ne "Junction") {
            throw ".venv 已存在且不是目录联接（很可能是 uv 在 D 盘建的真实环境，Docker 会拒绝访问）。请先删除：Remove-Item .venv -Recurse -Force，再重跑本脚本。"
        }
        $current = @($item.Target)[0]
        if ($current -ne $VenvPath) {
            Write-Host "==> 修正 .venv 联接指向：$current -> $VenvPath" -ForegroundColor Yellow
            Remove-Item $link -Force
            New-Item -ItemType Junction -Path $link -Target $VenvPath | Out-Null
        } else {
            Write-Host "==> .venv 联接已正确指向 $VenvPath" -ForegroundColor DarkGray
        }
    } else {
        Write-Host "==> 创建 .venv 联接 -> $VenvPath" -ForegroundColor Cyan
        New-Item -ItemType Junction -Path $link -Target $VenvPath | Out-Null
    }

    Write-Host "==> 同步依赖" -ForegroundColor Cyan
    uv sync
    if ($LASTEXITCODE -ne 0) { throw "uv sync 失败（exit $LASTEXITCODE）" }

    Write-Host "==> 环境自检" -ForegroundColor Cyan
    uv run sandbox-agent --doctor
    if ($LASTEXITCODE -ne 0) { throw "自检未通过（exit $LASTEXITCODE）" }

    Write-Host "==> 就绪。启动：uv run sandbox-agent -f data\samples\sales_2024.xlsx" -ForegroundColor Green
}
finally {
    Pop-Location
}
