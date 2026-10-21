# 构建沙箱运行时镜像（Windows 原生，不依赖 WSL / Git Bash）
#
# 用法：
#   powershell -ExecutionPolicy Bypass -File .\scripts\build_image.ps1
#   powershell -ExecutionPolicy Bypass -File .\scripts\build_image.ps1 -Image my-runtime:py313
#
# 为什么需要这个脚本：PowerShell 里的 `bash` 默认指向 WSL 的 bash，
# 而 Docker Desktop 的 Hyper-V 后端不会把 docker CLI 注入 WSL 发行版（WSL1 更不支持），
# 于是 `bash scripts/build_image.sh` 会报 "The command 'docker' could not be found"。

param(
    [string]$Image = "sandbox-agent-runtime:py313",
    [string]$IndexUrl = "https://pypi.tuna.tsinghua.edu.cn/simple"
)

$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $PSScriptRoot
$dockerfile = Join-Path $root "docker\Dockerfile"
$context = Join-Path $root "docker"

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    throw "找不到 docker 命令：请先启动 Docker Desktop，并确认 docker.exe 在 PATH 中。"
}

$engine = (& docker version --format '{{.Server.Version}}' 2>&1) -join " "
if ($LASTEXITCODE -ne 0) {
    throw "Docker 守护进程未响应（$engine）。请确认 Docker Desktop 已启动（右下角鲸鱼图标为运行状态）。"
}
Write-Host "==> Docker Engine $engine" -ForegroundColor DarkGray

Write-Host "==> 构建 $Image（依赖源 $IndexUrl）" -ForegroundColor Cyan
docker build --build-arg "PIP_INDEX_URL=$IndexUrl" -f $dockerfile -t $Image $context
if ($LASTEXITCODE -ne 0) {
    throw "docker build 失败（exit $LASTEXITCODE）。若卡在拉基础镜像，见 README 故障排查。"
}

Write-Host "==> 自检：断网容器内导入依赖" -ForegroundColor Cyan
docker run --rm --network none $Image python -c "import pandas, numpy, openpyxl, matplotlib, pyarrow, IPython; print('runtime ok', pandas.__version__)"
if ($LASTEXITCODE -ne 0) {
    throw "镜像自检失败（exit $LASTEXITCODE）"
}

Write-Host "==> 完成：$Image" -ForegroundColor Green
