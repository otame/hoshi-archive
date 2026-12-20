#!/bin/sh
# 把星轨片库打成群晖套件（.spk），不需要群晖的打包工具链。
#
#   packaging/synology/build.sh
#
# 套件直接跑在 DSM 上：Python 和 ffmpeg 用 NAS 上已装的 python314、ffmpeg8 套件，
# 其余 Python 依赖在这里按 NAS 的平台下载好，随套件带上，安装时不用联网。
#
# 端口和共享文件夹在打包时定下来（环境变量可改）：
#   PORT=8787 VOLUME=/volume1
#   DOWNLOAD_SHARE=Download TV_SHARE=Animes MOVIE_SHARE=Movies TRACKING_SHARE=bangumi
# TRACKING_SHARE 留空表示追番和剧集放在同一个目录。
set -eu

here="$(cd "$(dirname "$0")" && pwd)"
repo="$(cd "${here}/../.." && pwd)"
out="${OUT:-${repo}/dist}"

PORT="${PORT:-8787}"
VOLUME="${VOLUME:-/volume1}"
DOWNLOAD_SHARE="${DOWNLOAD_SHARE:-Download}"
TV_SHARE="${TV_SHARE:-Animes}"
MOVIE_SHARE="${MOVIE_SHARE:-Movies}"
TRACKING_SHARE="${TRACKING_SHARE-bangumi}"
PYTHON_VERSION="${PYTHON_VERSION:-3.14}"
# DSM 按「数字.数字-构建号」判断新旧，构建号取提交数，保证后打的包比先打的新。
# 预发布版（1.2.0-rc.1）去掉后缀：DSM 不认多出来的连字符，有构建号已经能区分。
if [ -z "${VERSION:-}" ]; then
    if [ "$(git -C "${repo}" rev-parse --is-shallow-repository)" = true ]; then
        echo "浅克隆数不出提交数，构建号会变小、DSM 当成降级：请完整克隆（CI 里 fetch-depth: 0），或用 VERSION 指定" >&2
        exit 1
    fi
    app_version="$(sed -n 's/.*"version": *"\([^"]*\)".*/\1/p' "${repo}/frontend/package.json" | head -1)"
    VERSION="${app_version%%-*}-$(git -C "${repo}" rev-list --count HEAD)"
fi

case "${PORT}" in '' | *[!0-9]*) echo "PORT 需要是数字" >&2; exit 1 ;; esac
for name in "${DOWNLOAD_SHARE}" "${TV_SHARE}" "${MOVIE_SHARE}" "${TRACKING_SHARE}"; do
    case "${name}" in *[\"\'/\\{}]*) echo "共享文件夹名里有不支持的字符：${name}" >&2; exit 1 ;; esac
done

work="$(mktemp -d)"
trap 'rm -rf "${work}"' EXIT
target="${work}/target"
spk="${work}/spk"
mkdir -p "${target}/app/frontend" "${target}/ui/images" "${spk}/scripts" "${spk}/conf" "${spk}/WIZARD_UIFILES" "${out}"

# 索引走 Git LFS，没拉取时只有指针文件，打出来的套件会缺数据。
if [ "$(head -c 15 "${repo}/backend/catalog/data/bangumi.sqlite3")" != "SQLite format 3" ]; then
    echo "仓库里还有 Git LFS 指针文件：请安装 git-lfs 后运行 git lfs pull" >&2
    exit 1
fi

echo "==> 构建前端"
if [ "${SKIP_UI_BUILD:-}" != 1 ]; then
    [ -d "${repo}/frontend/node_modules" ] || npm --prefix "${repo}/frontend" ci --no-audit --no-fund
    npm --prefix "${repo}/frontend" run build >/dev/null
fi
cp -R "${repo}/frontend/dist" "${target}/app/frontend/dist"

echo "==> 拷贝后端"
# 只带运行需要的源码。
(cd "${repo}" && find backend -name '__pycache__' -prune -o -type f -print | COPYFILE_DISABLE=1 tar cf - -T -) | tar xf - -C "${target}/app"

echo "==> 下载 Python ${PYTHON_VERSION} / Linux x86_64 的依赖"
# 版本取 uv.lock 里锁定的那一套，只要运行时依赖；锁文件和 pyproject.toml 对不上时直接失败。
uv export --quiet --project "${repo}" --locked --no-dev --no-emit-project \
    --output-file "${work}/requirements.txt"
uv pip install --quiet --target "${target}/vendor" \
    --python-platform x86_64-manylinux_2_28 --python-version "${PYTHON_VERSION}" \
    --only-binary :all: --no-compile \
    -r "${work}/requirements.txt"
rm -rf "${target}/vendor/bin"

echo "==> 写入端口和目录"
root_of() { [ -n "$1" ] && printf '%s/%s' "${VOLUME}" "$1" || true; }
cat > "${target}/package.env" <<ENV
# 打包时生成（packaging/synology/build.sh）。
PORT='${PORT}'
PYTHON='/var/packages/python314/target/bin/python3'
FFPROBE='/var/packages/ffmpeg8/target/bin/ffprobe'
DOWNLOAD_ROOT='$(root_of "${DOWNLOAD_SHARE}")'
TV_ROOT='$(root_of "${TV_SHARE}")'
MOVIE_ROOT='$(root_of "${MOVIE_SHARE}")'
TRACKING_ROOT='$(root_of "${TRACKING_SHARE}")'
ENV

fill() { sed -e "s|@PORT@|${PORT}|g" -e "s|@VERSION@|${VERSION}|g" -e "s|@SHARE_LIST@|${share_list}|g" "$1"; }

# 套件账号需要读写的共享文件夹：去重，写进 conf/resource 和向导说明。
shares="$(printf '%s\n' "${DOWNLOAD_SHARE}" "${TV_SHARE}" "${MOVIE_SHARE}" "${TRACKING_SHARE}" | awk 'NF && !seen[$0]++')"
share_json="$(printf '%s\n' "${shares}" | awk '{printf "%s      {\"name\": \"%s\", \"permission\": {\"rw\": [\"hoshi-archive\"]}}", (NR > 1 ? ",\n" : ""), $0}')"
label() { [ -n "$2" ] && printf '%s：<b>%s</b><br>' "$1" "$2" || true; }
share_list="$(label 下载目录 "${DOWNLOAD_SHARE}")$(label 剧集库 "${TV_SHARE}")$(label 电影库 "${MOVIE_SHARE}")$(label 追番目录 "${TRACKING_SHARE}")"

cat > "${spk}/conf/resource" <<JSON
{
  "data-share": {
    "shares": [
${share_json}
    ]
  },
  "port-config": {
    "protocol-file": "ui/hoshi-archive.sc"
  },
  "systemd-unit": {}
}
JSON
cp "${here}/conf/privilege" "${spk}/conf/privilege"
cp "${here}"/scripts/* "${spk}/scripts/"
fill "${here}/ui/config.in" > "${target}/ui/config"
fill "${here}/ui/hoshi-archive.sc.in" > "${target}/ui/hoshi-archive.sc"
fill "${here}/WIZARD_UIFILES/install_uifile.in" > "${spk}/WIZARD_UIFILES/install_uifile"
cp "${here}"/icons/icon_*.png "${target}/ui/images/"
cp "${here}/icons/icon_64.png" "${spk}/PACKAGE_ICON.PNG"
cp "${here}/icons/icon_256.png" "${spk}/PACKAGE_ICON_256.PNG"

chmod 755 "${spk}"/scripts/*
chmod 644 "${spk}"/conf/* "${spk}"/WIZARD_UIFILES/*
find "${target}" -type d -exec chmod 755 {} +
find "${target}" -type f -exec chmod 644 {} +

echo "==> 打包"
# 归属统一写成 root，不带 macOS 的扩展属性；DSM 安装时会改成套件账号。
if tar --version 2>/dev/null | grep -q bsdtar; then
    pack() { COPYFILE_DISABLE=1 tar --no-xattrs --no-mac-metadata --format ustar --uid 0 --gid 0 --uname root --gname root "$@"; }
else
    pack() { tar --format=ustar --owner=0 --group=0 --numeric-owner "$@"; }
fi
(cd "${target}" && pack -czf "${spk}/package.tgz" app vendor ui package.env)

fill "${here}/INFO.in" > "${spk}/INFO"
{
    # extractsize 的单位是 KB。
    echo "extractsize=\"$(du -sk "${target}" | cut -f1)\""
    echo "checksum=\"$( (md5sum "${spk}/package.tgz" 2>/dev/null || md5 -r "${spk}/package.tgz") | cut -d' ' -f1)\""
    echo "create_time=\"$(date +%Y%m%d-%H:%M:%S)\""
} >> "${spk}/INFO"
chmod 644 "${spk}/INFO"

file="${out}/hoshi-archive-${VERSION}-x86_64.spk"
(cd "${spk}" && pack -cf "${file}" INFO package.tgz scripts conf WIZARD_UIFILES PACKAGE_ICON.PNG PACKAGE_ICON_256.PNG)
echo "==> ${file} ($(du -h "${file}" | cut -f1))"
