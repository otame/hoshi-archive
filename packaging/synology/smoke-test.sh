#!/bin/sh
# 在普通的 Linux x86_64 上（CI）模拟 DSM 装一遍套件，再启停一次：
#   核对 INFO 和 package.tgz 的校验和 → 解包到 /var/packages → 用 postinst 写入向导密码
#   → start-stop-status 启动到健康检查通过 → status → stop。
# 能查出的问题：随包的依赖在 Python 3.14 上导入不了、启动脚本和 package.env 对不上、
# 前端没打进去。查不出的：DSM 自己的部分（套件账号、共享文件夹授权、安装向导）。
#
#   packaging/synology/smoke-test.sh <套件.spk> <Python 3.14 的路径>
#
# 启动脚本里写死了 /var/packages，所以这里也装到那里：需要它可写，CI 上先用 sudo 建好交给当前用户。
# 不要在群晖上运行：已经装了星轨片库或 python314 套件时会直接退出。
set -eu

spk="${1:?用法：smoke-test.sh <套件.spk> <python3.14>}"
python="${2:?用法：smoke-test.sh <套件.spk> <python3.14>}"
pkg="hoshi-archive"
packages="/var/packages"
home="${packages}/${pkg}"
python_home="${packages}/python314"

for dir in "${home}" "${python_home}"; do
    if [ -e "${dir}" ]; then
        echo "${dir} 已存在：这台机器上像是装过套件，冒烟测试不会动它" >&2
        exit 1
    fi
done

work="$(mktemp -d)"
cleanup() {
    [ -x "${work}/scripts/start-stop-status" ] && "${work}/scripts/start-stop-status" stop >/dev/null 2>&1
    rm -rf "${work}" "${home}" "${python_home}"
}
trap cleanup EXIT

echo "==> 解开 $(basename "${spk}")"
tar -xf "${spk}" -C "${work}"
for key in package version arch os_min_ver install_dep_packages adminport extractsize checksum; do
    grep -q "^${key}=\"[^\"]" "${work}/INFO" || { echo "INFO 缺少 ${key}" >&2; exit 1; }
done
checksum="$(sed -n 's/^checksum="\(.*\)"$/\1/p' "${work}/INFO")"
actual="$(md5sum "${work}/package.tgz" | cut -d' ' -f1)"
[ "${checksum}" = "${actual}" ] || { echo "INFO 里的 checksum ${checksum} 与 package.tgz 的 ${actual} 不一致" >&2; exit 1; }
# DSM 按「数字.数字-构建号」比较新旧版本，多一个连字符或带字母都没法升级。
version="$(sed -n 's/^version="\(.*\)"$/\1/p' "${work}/INFO")"
echo "${version}" | grep -Eq '^[0-9]+(\.[0-9]+)*-[0-9]+$' || { echo "INFO 里的版本号 ${version} 不是 DSM 认的格式" >&2; exit 1; }

echo "==> 装到 ${home}"
mkdir -p "${home}/target" "${home}/var" "${python_home}/target/bin"
tar -xzf "${work}/package.tgz" -C "${home}/target"
[ -f "${home}/target/app/frontend/dist/index.html" ] || { echo "套件里没有前端（app/frontend/dist/index.html）" >&2; exit 1; }
[ -f "${home}/target/app/uv.lock" ] || { echo "套件里没有 uv.lock，应用内更新无法判断依赖是否一致" >&2; exit 1; }
# 代替 SynoCommunity 的 python314 套件。
ln -s "$(command -v "${python}")" "${python_home}/target/bin/python3"
"${python_home}/target/bin/python3" -c 'import sys; assert sys.version_info[:2] == (3, 14), sys.version'

# 安装向导填的密码由套件中心以环境变量交给 postinst；局域网监听没有密码时应用拒绝启动。
SYNOPKG_PKGVAR="${home}/var" wizard_admin_password="smoke-test-password" "${work}/scripts/postinst"
[ -s "${home}/var/bootstrap-password" ] || { echo "postinst 没有写入向导密码" >&2; exit 1; }

echo "==> 启动"
if ! "${work}/scripts/start-stop-status" start; then
    cat "${home}/var/${pkg}.log" >&2 || true
    exit 1
fi
"${work}/scripts/start-stop-status" status || { echo "启动后 status 不是运行中" >&2; exit 1; }
# PID 文件记的是引导器，服务是它的子进程；停止时两个都要退出。
launcher="$(cat "${home}/var/${pkg}.pid")"
tr '\0' ' ' < "/proc/${launcher}/cmdline" | grep -q "backend.launcher" || { echo "PID 文件里不是引导器" >&2; exit 1; }
server="$(cat "/proc/${launcher}/task/${launcher}/children" | tr -d ' ')"
tr '\0' ' ' < "/proc/${server}/cmdline" | grep -q "backend.server" || { echo "引导器没有拉起 backend.server" >&2; exit 1; }

echo "==> 停止"
"${work}/scripts/start-stop-status" stop
if "${work}/scripts/start-stop-status" status; then
    echo "停止后 status 仍是运行中" >&2
    exit 1
fi
for pid in "${launcher}" "${server}"; do
    if [ -d "/proc/${pid}" ]; then
        echo "停止后进程 ${pid} 还在运行" >&2
        exit 1
    fi
done
grep -q "Application shutdown complete" "${home}/var/${pkg}.log" || { echo "服务没有优雅退出" >&2; exit 1; }
echo "==> 套件 ${version} 能装上、启动并通过健康检查"
