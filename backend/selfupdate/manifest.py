"""更新清单：先验 Ed25519 签名，再逐项校验内容。

清单（update-manifest.json）和签名（update-manifest.json.sig，签名原文的 base64）由
scripts/release_update.py 在发布时生成。公钥随程序发布，写在 trusted_keys.json 里；换密钥时
先发布同时带新旧公钥的版本，再改用新私钥签名。

清单里的 SHA-256 决定了每个更新包的内容，所以只要签名可信，更新包从哪个镜像下载都一样。
"""

import base64
import binascii
import json
import os
import re
from pathlib import Path

from .layout import LAUNCHER_PROTOCOL, python_version, version_key

NAME = "update-manifest.json"
SIGNATURE = NAME + ".sig"
FORMAT = 1
PRODUCT = "hoshi-archive"
KEYS = Path(__file__).with_name("trusted_keys.json")

# 单个文件的上限，只为挡住明显离谱的清单；实际大小以清单为准，下载和解压都按它截断。
MAX_FILE = 512 * 1024**2
MAX_UNPACKED = 2 * 1024**3

_FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,150}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_LOCK = re.compile(r"[0-9a-f]{16}")


class ManifestError(ValueError):
    """清单不可信或内容不对；消息直接给用户看。"""


def trusted_keys():
    """随程序发布的公钥（32 字节原文的 base64）。没有时不能在应用内更新。"""
    return [base64.b64decode(key, validate=True) for key in json.loads(KEYS.read_text("utf-8"))]


def verify(raw, signature, keys):
    """任意一把公钥能验过就算可信。"""
    from Cryptodome.Signature import eddsa

    try:
        signature = base64.b64decode(signature.strip(), validate=True)
    except binascii.Error:
        raise ManifestError("更新清单的签名格式无效") from None
    for key in keys:
        try:
            eddsa.new(eddsa.import_public_key(key), "rfc8032").verify(raw, signature)
            return
        except ValueError:
            continue
    raise ManifestError("更新清单的签名无效，已拒绝这次更新")


def _need(condition, what):
    if not condition:
        raise ManifestError(f"更新清单的 {what} 无效")


def _integer(value, limit):
    return isinstance(value, int) and not isinstance(value, bool) and 0 < value <= limit


def _layer(layer, name):
    _need(isinstance(layer, dict), name)
    _need(isinstance(layer.get("file"), str) and _FILE.fullmatch(layer["file"]), f"{name}.file")
    _need(isinstance(layer.get("sha256"), str) and _SHA256.fullmatch(layer["sha256"]), f"{name}.sha256")
    _need(_integer(layer.get("size"), MAX_FILE), f"{name}.size")
    _need(_integer(layer.get("unpacked"), MAX_UNPACKED), f"{name}.unpacked")


def load(raw, signature, version, keys=None):
    """验签并校验，返回清单。version 是请求的版本，防止拿别的版本的清单顶替。"""
    verify(raw, signature, trusted_keys() if keys is None else keys)
    try:
        data = json.loads(raw)
    except ValueError:
        raise ManifestError("更新清单不是有效的 JSON") from None
    _need(isinstance(data, dict) and data.get("product") == PRODUCT, "product")
    if data.get("format") != FORMAT:
        raise ManifestError("更新清单的格式比当前版本新，请更新镜像或套件")
    _need(data.get("version") == version, "version")
    version_key(version)
    _need(data.get("channel") in ("stable", "prerelease"), "channel")
    _need(isinstance(data.get("notes"), str), "notes")
    abi = data.get("min_runtime_abi")
    _need(isinstance(abi, dict), "min_runtime_abi")
    _need(isinstance(abi.get("python"), str), "min_runtime_abi.python")
    _need(_integer(abi.get("launcher"), 1000), "min_runtime_abi.launcher")
    try:
        version_key(abi.get("base_version"))
    except ValueError:
        raise ManifestError("更新清单的 min_runtime_abi.base_version 无效") from None
    layers = data.get("layers")
    _need(isinstance(layers, dict), "layers")
    _layer(layers.get("app"), "layers.app")
    _layer(layers.get("bangumi"), "layers.bangumi")
    content = layers["bangumi"].get("content_sha256")
    _need(isinstance(content, str) and _SHA256.fullmatch(content), "layers.bangumi.content_sha256")
    vendor = layers.get("vendor")
    _need(isinstance(vendor, dict) and isinstance(vendor.get("files"), dict), "layers.vendor")
    _need(
        isinstance(vendor.get("lockhash"), str) and _LOCK.fullmatch(vendor["lockhash"]),
        "layers.vendor.lockhash",
    )
    for arch, layer in vendor["files"].items():
        _layer(layer, f"layers.vendor.{arch}")
    return data


def full_upgrade_reason(data, *, base_version, base_lock, arch):
    """不能只换应用层、必须更新镜像或套件的原因；可以应用内更新时为空串。"""
    abi, vendor = data["min_runtime_abi"], data["layers"]["vendor"]
    if abi["python"] != python_version():
        return f"新版本需要 Python {abi['python']}，当前是 {python_version()}"
    # 子进程可能用的是新槽位代码，常驻引导器仍是底座里的那份。
    try:
        launcher = int(os.environ.get("HOSHI_LAUNCHER", LAUNCHER_PROTOCOL))
    except ValueError:
        launcher = 0
    if abi["launcher"] > min(LAUNCHER_PROTOCOL, launcher):
        return "新版本需要更新的引导器"
    if version_key(abi["base_version"]) > version_key(base_version):
        return f"新版本需要 {abi['base_version']} 或更高版本的镜像或套件"
    if vendor["lockhash"] != base_lock and arch not in vendor["files"]:
        return f"新版本更换了依赖，但没有提供 {arch} 架构的依赖包"
    return ""
