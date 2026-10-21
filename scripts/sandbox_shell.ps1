# 启动一个与运行时同规格的调试容器（Windows 原生）
#
# 用法：powershell -ExecutionPolicy Bypass -File .\scripts\sandbox_shell.ps1
# 退出：容器内执行 exit，容器自动删除。

param(
    [string]$Image = "sandbox-agent-runtime:py313"
)

$ErrorActionPreference = "Stop"

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    throw "找不到 docker 命令：请先启动 Docker Desktop。"
}

Write-Host "==> 进入隔离容器（断网 / 丢弃能力 / 2GB 内存 / 256 PIDs）" -ForegroundColor Cyan
docker run --rm -it `
    --network none `
    --memory 2g `
    --pids-limit 256 `
    --cap-drop ALL `
    --cap-add DAC_OVERRIDE `
    --security-opt no-new-privileges:true `
    --tmpfs /tmp:rw,nosuid,size=128m `
    --init `
    $Image bash

if ($LASTEXITCODE -ne 0) {
    throw "容器启动失败（exit $LASTEXITCODE）"
}
