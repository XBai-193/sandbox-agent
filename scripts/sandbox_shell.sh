#!/usr/bin/env bash
# 启动一个与运行时完全同规格的调试容器，用来手工验证隔离效果。
# 用法：./scripts/sandbox_shell.sh [镜像名]
set -euo pipefail

if grep -qi microsoft /proc/version 2>/dev/null; then
  echo "错误：当前运行在 WSL 的 bash 中，这里没有 docker。" >&2
  echo "请改用：powershell -ExecutionPolicy Bypass -File .\\scripts\\sandbox_shell.ps1" >&2
  exit 1
fi


IMAGE="${1:-sandbox-agent-runtime:py313}"

echo "==> 进入隔离容器（断网 / 丢弃能力 / 非 root 镜像 / 2GB 内存 / 128 PIDs）"
echo "==> 退出请执行 exit；容器会自动删除"
docker run --rm -it \
  --network none \
  --memory 2g \
  --pids-limit 256 \
  --cap-drop ALL \
  --cap-add DAC_OVERRIDE \
  --security-opt no-new-privileges:true \
  --tmpfs /tmp:rw,nosuid,size=128m \
  --init \
  "${IMAGE}" bash
