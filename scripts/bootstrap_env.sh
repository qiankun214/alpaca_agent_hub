#!/usr/bin/env bash
# 幂等的开发环境引导：把 uv 与 Python 装进仓库内的 .tools/，不碰系统目录，不需要 root。
# 用法：bash scripts/bootstrap_env.sh [--force]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TOOLS="$ROOT/.tools"
UV_HOME="$TOOLS/uv"
PY_VERSION="$(tr -d '[:space:]' < "$ROOT/.python-version")"
FORCE="${1:-}"

export UV_INSTALL_DIR="$UV_HOME"
export UV_PYTHON_INSTALL_DIR="$TOOLS/python"
export UV_DEFAULT_INDEX="${UV_DEFAULT_INDEX:-https://pypi.tuna.tsinghua.edu.cn/simple}"
export UV_CACHE_DIR="$TOOLS/cache"

log() { printf '[bootstrap] %s\n' "$*"; }

if ! command -v curl >/dev/null 2>&1; then
  log "缺少 curl，请先安装：sudo apt install -y curl"
  exit 1
fi

if [[ "$FORCE" == "--force" || ! -x "$UV_HOME/uv" ]]; then
  log "安装 uv 到 $UV_HOME"
  if ! curl -LsSf https://astral.sh/uv/install.sh | sh; then
    log "官方安装脚本不可达（国内网络常见）。可改用镜像下载二进制："
    log "  1) 打开 https://pypi.tuna.tsinghua.edu.cn/simple/uv/ 取 uv-<版本>-py3-none-manylinux_2_17_x86_64.whl"
    log "  2) 解压到 $UV_HOME 并 chmod +x $UV_HOME/uv"
    log "  3) 重跑本脚本"
    exit 1
  fi
else
  log "uv 已存在，跳过安装（--force 可强制重装）"
fi

"$UV_HOME/uv" python install "$PY_VERSION"
"$UV_HOME/uv" sync --all-extras --directory "$ROOT"

log "完成。后续命令统一用：$UV_HOME/uv run ..."
log "或把 $UV_HOME 加进 PATH 后直接用 uv / make"
