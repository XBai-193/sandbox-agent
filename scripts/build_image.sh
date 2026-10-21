#!/usr/bin/env bash
# 构建沙箱运行时镜像。
# 用法：./scripts/build_image.sh [镜像名] [PyPI 镜像源]
set -euo pipefail

# WSL 的 bash 里没有 docker（Docker Desktop 的 Hyper-V 后端不会注入 CLI，WSL1 更不支持）。
# 在这里提前拦掉，避免报出令人误解的 "The command 'docker' could not be found"。
if grep -qi microsoft /proc/version 2>/dev/null; then
  echo "错误：当前运行在 WSL 的 bash 中，这里没有 docker。" >&2
  echo "请在 PowerShell 中执行：" >&2
  echo "  powershell -ExecutionPolicy Bypass -File .\\scripts\\build_image.ps1" >&2
  echo "或改用 Git Bash（不是 WSL）：\"C:\\Program Files\\Git\\bin\\bash.exe\" scripts/build_image.sh" >&2
  exit 1
fi


IMAGE="${1:-sandbox-agent-runtime:py313}"
INDEX_URL="${2:-https://pypi.tuna.tsinghua.edu.cn/simple}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

echo "==> 构建 ${IMAGE}（依赖源 ${INDEX_URL}）"
docker build \
  --build-arg "PIP_INDEX_URL=${INDEX_URL}" \
  -f "${ROOT}/docker/Dockerfile" \
  -t "${IMAGE}" \
  "${ROOT}/docker"

echo "==> 自检"
docker run --rm --network none "${IMAGE}" \
  python -c "import pandas, numpy, openpyxl, matplotlib, pyarrow, IPython; print('ok', pandas.__version__)"

echo "==> 完成：${IMAGE}"
