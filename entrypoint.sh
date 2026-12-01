#!/bin/sh
# Drop root before anything parses downloaded media. The account is PUID:PGID when given,
# otherwise the owner of the media volume, so that files can be published and removed.
set -eu

state="${ANIMEBD_STATE:-/state}"
media="${ANIMEBD_MEDIA_DIR:-/data}"

if [ "$(id -u)" != 0 ]; then
    if [ -z "${HOME:-}" ] || [ ! -w "${HOME:-}" ]; then
        export HOME=/tmp
    fi
    exec "$@"
fi

uid="${PUID:-}"
gid="${PGID:-}"
if [ -z "$uid" ]; then
    uid="$(stat -c %u "$media" 2>/dev/null || echo 0)"
    gid="${gid:-$(stat -c %g "$media" 2>/dev/null || echo 0)}"
    if [ "$uid" = 0 ] && [ -z "$(ls -A "$media" 2>/dev/null)" ]; then
        # A fresh installation: Docker has just created the empty folder as root.
        uid=1000
        gid="${PGID:-1000}"
        mkdir -p "$media"
        chown "$uid:$gid" "$media"
    fi
fi
gid="${gid:-$uid}"

if [ "$uid" = 0 ]; then
    echo "以 root 运行：$media 属于 root。建议设置 PUID/PGID 为媒体文件的所有者。" >&2
    exec "$@"
fi

mkdir -p "$state"
# Only chown entries on the state volume itself; skip read-only bind mounts such as /state/tls:ro.
find "$state" -xdev \( ! -user "$uid" -o ! -group "$gid" \) -exec chown "$uid:$gid" {} +
export HOME=/tmp
exec setpriv --reuid "$uid" --regid "$gid" --clear-groups --no-new-privs "$@"
