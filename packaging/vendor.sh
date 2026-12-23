#!/bin/sh
# 按 uv.lock 下载 Linux x86_64 的运行时依赖，展开到一个文件夹。
# 群晖套件（packaging/synology/build.sh）和应用内更新的依赖包（release.yml）共用，两边内容一致。
#
#   packaging/vendor.sh <目标文件夹>
set -eu

target="${1:?用法：vendor.sh <目标文件夹>}"
repo="$(cd "$(dirname "$0")/.." && pwd)"
PYTHON_VERSION="${PYTHON_VERSION:-3.14}"

requirements="$(mktemp)"
trap 'rm -f "${requirements:?}"' EXIT
# 版本取 uv.lock 里锁定的那一套，只要运行时依赖；锁文件和 pyproject.toml 对不上时直接失败。
uv export --quiet --project "${repo}" --locked --no-dev --no-emit-project \
    --output-file "${requirements}"
uv pip install --quiet --target "${target}" \
    --python-platform x86_64-manylinux_2_28 --python-version "${PYTHON_VERSION}" \
    --only-binary :all: --no-compile \
    -r "${requirements}"
# 命令行入口用不上。
rm -rf "${target:?}/bin"
