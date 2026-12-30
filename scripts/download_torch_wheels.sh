#!/usr/bin/env bash
# 下载 full 模式所需的 torch（CUDA 版）wheel 到 torch_wheels/（进入 Docker 构建上下文）。
#
# 为什么要离线 wheel：Docker 构建容器无法使用宿主机代理，从公共 PyPI 镜像
# 下载 nvidia-* 分解包（cudnn 等）在国内网络下极慢；宿主机走代理下载好再离线安装，
# 又快又稳，且 torch 层与 lite 基础层完全解耦。
#
# 用法（宿主机，代理默认 http://127.0.0.1:7890，可通过 PROXY 覆盖）：
#   bash scripts/download_torch_wheels.sh

set -e
cd "$(dirname "$0")/.."
mkdir -p torch_wheels

PROXY="${PROXY:-http://127.0.0.1:7890}"
export HTTP_PROXY="$PROXY" HTTPS_PROXY="$PROXY" NO_PROXY="localhost,127.0.0.1"

PY_VER="${PY_VER:-311}"   # 容器内 python 3.11 → 311
PLAT="${PLAT:-manylinux1_x86_64}"   # PyPI 的 Linux torch wheel 标签（cu124）
TORCH_VERSION="${TORCH_VERSION:-2.6.0}"   # 必须 ≥2.6：transformers 的 torch.load 安全限制
ST_VERSION="${ST_VERSION:-5.7.0}"          # 与开发机一致；需 transformers<5

echo ">>> 下载 torch $TORCH_VERSION（Linux wheel，约 766MB，走代理 $PROXY）"
# PyPI 的 Linux 默认 wheel 即 CUDA 12.4 构建，nvidia-* 依赖在 Docker 构建时按
# PIP_INDEX_URL 拉取（约 2.5GB），这里只离线 torch 本体。
pip download "torch==$TORCH_VERSION" \
  --platform "$PLAT" --python-version "$PY_VER" \
  --only-binary=:all: --no-deps -d torch_wheels

echo ">>> 下载 sentence-transformers $ST_VERSION（本体，依赖安装时从 PIP_INDEX_URL 拉取）"
pip download "sentence-transformers==$ST_VERSION" --no-deps --only-binary=:all: -d torch_wheels

echo ">>> 完成："
ls -la torch_wheels
