"""制作应用内更新用的分层更新包和签名清单（发布工作流调用，也可以在本机运行）。

    python -m scripts.release_update keygen <私钥文件>
        生成一对 Ed25519 密钥：私钥写进文件（只有自己能读），公钥加入
        backend/selfupdate/trusted_keys.json。私钥内容存成 GitHub Secret HOSHI_UPDATE_SIGNING_KEY。

    python -m scripts.release_update pack <输出文件夹> --vendor x86_64=<依赖文件夹> [--notes <文件>]
        按当前代码打出 app、bangumi、vendor 三层和 update-manifest.json，要先构建好前端。

    python -m scripts.release_update sign <输出文件夹>
        用环境变量 HOSHI_UPDATE_SIGNING_KEY 里的私钥签名，再按应用的规则完整核对一遍。

打包和签名分成两步，安装依赖、构建前端的步骤拿不到私钥。同一个提交打出的包逐字节相同。
"""

import argparse
import base64
import gzip
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from datetime import UTC, datetime
from pathlib import Path

from backend import __version__
from backend.selfupdate import manifest
from backend.selfupdate.layout import LAUNCHER_PROTOCOL, lock_hash, version_key

ROOT = Path(__file__).resolve().parents[1]
INDEX = Path("backend/catalog/data/bangumi.sqlite3")
SECRET = "HOSHI_UPDATE_SIGNING_KEY"
PYTHON = "3.14"
# 能装上这一版更新的最低底座版本。改了 Dockerfile 里的系统依赖（如 FFmpeg）或套件的启动脚本、
# 新代码又离不开这些改动时，改成首个带上它们的版本，更旧的安装会提示更新镜像或套件。
MIN_BASE_VERSION = "0.8.0"


def _commit_time():
    result = subprocess.run(
        ["git", "log", "-1", "--format=%ct"], cwd=ROOT, capture_output=True, text=True
    )
    return int(result.stdout) if result.returncode == 0 and result.stdout.strip() else 0


def _files(folder):
    return sorted(
        p for p in folder.rglob("*")
        if p.is_file() and not p.is_symlink() and "__pycache__" not in p.parts
    )


def _describe(path, unpacked):
    with open(path, "rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    return {"file": path.name, "sha256": digest, "size": path.stat().st_size, "unpacked": unpacked}


def _tar(target, entries, mtime):
    """entries 是 (包内路径, 文件)。只写普通文件，时间、归属和权限固定。"""
    total = 0
    with (
        open(target, "wb") as raw,
        gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as packed,
        tarfile.open(fileobj=packed, mode="w", format=tarfile.PAX_FORMAT) as tar,
    ):
        for name, path in entries:
            data = path.read_bytes()
            info = tarfile.TarInfo(name)
            info.size, info.mtime, info.mode = len(data), mtime, 0o644
            tar.addfile(info, io.BytesIO(data))
            total += len(data)
    return _describe(target, total)


def pack(out, *, vendors, notes="", root=ROOT, version=__version__, min_base=MIN_BASE_VERSION):
    root, out = Path(root), Path(out)
    index = root / INDEX
    dist = root / "frontend" / "dist"
    if not (dist / "index.html").is_file():
        raise SystemExit("没有 frontend/dist：请先运行 npm --prefix frontend run build")
    content = index.read_bytes()
    if content[:15] != b"SQLite format 3":
        raise SystemExit(f"{INDEX} 不是 SQLite 文件（多半是 Git LFS 指针）：请运行 git lfs pull")
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        raise SystemExit(f"输出文件夹不是空的：{out}")
    mtime = _commit_time()
    code = [p for p in _files(root / "backend") if p != index] + _files(dist)
    app = _tar(
        out / f"app-{version}.tar.gz", [(p.relative_to(root).as_posix(), p) for p in code], mtime
    )
    digest = hashlib.sha256(content).hexdigest()
    packed = out / f"bangumi-{digest[:16]}.sqlite3.gz"
    packed.write_bytes(gzip.compress(content, mtime=0))
    lock = lock_hash((root / "uv.lock").read_text(encoding="utf-8"))
    files = {}
    for arch, folder in vendors.items():
        entries = [(p.relative_to(folder).as_posix(), p) for p in _files(Path(folder))]
        if not entries:
            raise SystemExit(f"依赖文件夹是空的：{folder}")
        name = f"vendor-{arch}-py{PYTHON.replace('.', '')}-{lock}.tar.gz"
        files[arch] = _tar(out / name, entries, mtime)
    data = {
        "format": manifest.FORMAT,
        "product": manifest.PRODUCT,
        "version": version,
        "channel": "prerelease" if version_key(version)[3] != (1,) else "stable",
        "released_at": datetime.fromtimestamp(mtime, UTC).isoformat(),
        "notes": notes[:20000],
        "min_runtime_abi": {
            "python": PYTHON, "launcher": LAUNCHER_PROTOCOL, "base_version": min_base,
        },
        "layers": {
            "app": app,
            "bangumi": {**_describe(packed, len(content)), "content_sha256": digest},
            "vendor": {"lockhash": lock, "files": files},
        },
    }
    (out / manifest.NAME).write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return data


def generate_key():
    """返回 (私钥, 公钥)，都是 32 字节原文的 base64。"""
    from Cryptodome.PublicKey import ECC

    key = ECC.generate(curve="Ed25519")
    public = key.public_key().export_key(format="raw")
    return base64.b64encode(key.seed).decode(), base64.b64encode(public).decode()


def sign(out, private, keys=None):
    """签名并按应用的规则核对：公钥要在程序里，每个文件的哈希都要对得上。"""
    from Cryptodome.Signature import eddsa

    out = Path(out)
    raw = (out / manifest.NAME).read_bytes()
    try:
        key = eddsa.import_private_key(base64.b64decode(private.strip(), validate=True))
    except ValueError:
        raise SystemExit(f"{SECRET} 不是有效的 Ed25519 私钥") from None
    signature = base64.b64encode(eddsa.new(key, "rfc8032").sign(raw)) + b"\n"
    try:
        data = manifest.load(raw, signature, json.loads(raw)["version"], keys)
    except manifest.ManifestError as exc:
        raise SystemExit(
            f"签名后核对失败：{exc}。请确认私钥对应的公钥在 backend/selfupdate/trusted_keys.json 里"
        ) from None
    layers = data["layers"]
    for layer in (layers["app"], layers["bangumi"], *layers["vendor"]["files"].values()):
        found = _describe(out / layer["file"], layer["unpacked"])
        if any(found[k] != layer[k] for k in found):
            raise SystemExit(f"{layer['file']} 与清单不一致")
    (out / manifest.SIGNATURE).write_bytes(signature)


def keygen(path):
    private, public = generate_key()
    # 已有同名文件时直接失败：覆盖掉正在使用的私钥就再也签不出可信的更新了。
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with open(fd, "w", encoding="ascii") as handle:
        handle.write(private + "\n")
    keys = json.loads(manifest.KEYS.read_text(encoding="utf-8"))
    manifest.KEYS.write_text(json.dumps([*keys, public], indent=2) + "\n", encoding="utf-8")
    print(f"私钥已写入 {path}：把内容存成 GitHub Secret {SECRET}，再离线保存一份，不要提交。")
    print(f"公钥 {public} 已加入 {manifest.KEYS.relative_to(ROOT)}，请提交这个改动。")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m scripts.release_update")
    commands = ap.add_subparsers(dest="command", required=True)
    commands.add_parser("keygen", help="生成签名密钥").add_argument("path")
    p = commands.add_parser("pack", help="打出三层更新包和清单")
    p.add_argument("out")
    p.add_argument("--vendor", action="append", default=[], metavar="架构=文件夹")
    p.add_argument("--notes", help="更新说明（Markdown 文件）")
    commands.add_parser("sign", help="签名并核对").add_argument("out")
    args = ap.parse_args(argv)
    if args.command == "keygen":
        keygen(args.path)
    elif args.command == "pack":
        vendors = dict(item.split("=", 1) for item in args.vendor)
        notes = Path(args.notes).read_text(encoding="utf-8") if args.notes else ""
        data = pack(args.out, vendors=vendors, notes=notes)
        print(json.dumps(data["layers"], indent=2))
    else:
        private = os.environ.get(SECRET, "")
        if not private:
            sys.exit(f"没有设置 {SECRET}")
        sign(args.out, private)
        print("签名完成")


if __name__ == "__main__":
    main()
