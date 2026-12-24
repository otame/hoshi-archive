"""Read torrent identity without re-encoding its info dictionary or private links."""

import base64
import binascii
import hashlib
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

from ..media.core import AUDIO_SUFFIXES, VIDEO_SUFFIXES

_VIDEO_SUFFIX_BYTES = tuple(ext.encode("ascii") for ext in VIDEO_SUFFIXES)
_SUBTITLE_SUFFIX_BYTES = (b".ass", b".ssa", b".srt", b".vtt", b".sup")
_AUDIO_SUFFIX_BYTES = tuple(ext.encode("ascii") for ext in sorted(AUDIO_SUFFIXES))
_ARCHIVE_SUFFIX_BYTES = (b".zip", b".rar", b".7z")


class TransferError(ValueError):
    def __init__(
        self, code, message, status=400, *, field=None, coverage=None, meta=None, http_status=None
    ):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status
        self.field = field
        # 文件清单没通过核对时，逐个文件的对应结果（见 season_pack.coverage）。
        self.coverage = coverage
        self.meta = dict(meta) if meta else None
        self.http_status = http_status  # 外部服务答复的状态码


@dataclass(frozen=True)
class Payload:
    hashes: tuple
    private: bool
    name: str
    raw: bytes = b""
    magnet: str = ""
    video_paths: tuple[str, ...] = ()
    stop_at_metadata: bool = False
    start_stopped: bool = False
    category: str = ""
    managed_seeding: bool = False
    subtitle_paths: tuple[str, ...] = ()
    total_bytes: int = 0
    audio_paths: tuple[str, ...] = ()
    archive_paths: tuple[str, ...] = ()
    file_sizes: tuple[tuple[str, int], ...] = ()


def magnet_payload(uri):
    if (
        not isinstance(uri, str)
        or len(uri) > 65536
        or not uri.lower().startswith("magnet:?")
        or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in uri)
    ):
        raise TransferError("INVALID_MAGNET", "请输入完整的 BitTorrent 磁力链接")
    params = parse_qs(urlsplit(uri).query)
    ids = set()
    for xt in params.get("xt", []):
        prefix, _, digest = xt.lower().rpartition(":")
        if prefix == "urn:btih" and re.fullmatch("[0-9a-f]{40}", digest):
            ids.add(digest)
        elif prefix == "urn:btih" and re.fullmatch("[a-z2-7]{32}", digest):
            try:
                ids.add(base64.b32decode(digest.upper()).hex())
            except binascii.Error:
                pass
        elif prefix == "urn:btmh" and re.fullmatch("1220[0-9a-f]{64}", digest):
            ids.add(digest[4:])
    if not ids:
        raise TransferError("INVALID_MAGNET", "磁力缺少可确认的 v1 或 v2 标识")
    return Payload(
        tuple(sorted(ids)), False, params.get("dn", ["手动磁力"])[0][:255], magnet=uri
    )


def _all_entries(info):
    def v2_entries(tree, prefix=()):
        for name, branch in tree.items():
            if not isinstance(name, bytes) or not isinstance(branch, dict):
                continue
            leaf = branch.get(b"")
            if isinstance(leaf, dict):
                length = leaf.get(b"length")
                yield (*prefix, name), length if isinstance(length, int) else 0
            elif name:
                yield from v2_entries(branch, (*prefix, name))

    if isinstance(info.get(b"files"), list):
        entries = (
            (
                f.get(b"path.utf-8") or f.get(b"path"),
                f.get(b"length") if isinstance(f.get(b"length"), int) else 0,
            )
            for f in info[b"files"]
            if isinstance(f, dict)
        )
    elif isinstance(info.get(b"file tree"), dict):
        entries = v2_entries(info[b"file tree"])
    else:
        length = info.get(b"length")
        entries = [
            (
                (info.get(b"name.utf-8") or info.get(b"name"),),
                length if isinstance(length, int) else 0,
            )
        ]
    found = []
    path_bytes = 0
    for path, size in entries:
        if (
            not isinstance(path, (list, tuple))
            or not path
            or not all(isinstance(part, bytes) for part in path)
        ):
            continue
        length = sum(len(part) + 1 for part in path)
        path_bytes += length
        if length > 4096 or path_bytes > 16 * 1024 * 1024:
            raise ValueError
        found.append((path[-1].lower(), "/".join(part.decode("utf-8", "replace") for part in path), size))
    return found


def _member_paths(info, suffixes):
    return tuple(rel for leaf, rel, _ in _all_entries(info) if leaf.endswith(suffixes))


def video_paths(info):
    return _member_paths(info, _VIDEO_SUFFIX_BYTES)


def _total_bytes(info):
    """种子里全部文件的大小；写法不认识时为 0。"""
    def v2_sizes(tree):
        for branch in tree.values():
            if isinstance(branch, dict):
                leaf = branch.get(b"")
                yield from [leaf.get(b"length")] if isinstance(leaf, dict) else v2_sizes(branch)

    if isinstance(info.get(b"files"), list):
        sizes = [f.get(b"length") for f in info[b"files"] if isinstance(f, dict)]
    elif isinstance(info.get(b"file tree"), dict):
        sizes = list(v2_sizes(info[b"file tree"]))
    else:
        sizes = [info.get(b"length")]
    return sum(n for n in sizes if isinstance(n, int))


def torrent_payload(raw, force_private=False):
    """Decode bounded bencode and hash the exact wire slice required by BEP 3/52."""
    if not isinstance(raw, bytes) or not 0 < len(raw) <= 16 * 1024 * 1024:
        raise TransferError("INVALID_TORRENT", "种子为空或超出 16 MiB 限制")
    offset, count, info_slice = 0, 0, None

    def parse(depth=0):
        nonlocal offset, count, info_slice
        if depth > 64 or count >= 250000 or offset >= len(raw):
            raise ValueError
        count += 1
        first = raw[offset : offset + 1]
        if first.isdigit():
            end = raw.index(b":", offset, offset + 12)
            length = int(raw[offset:end])
            offset = end + 1
            if length < 0 or offset + length > len(raw):
                raise ValueError
            value = raw[offset : offset + length]
            offset += length
            return value
        offset += 1
        if first == b"i":
            end = raw.index(b"e", offset, offset + 32)
            value = int(raw[offset:end])
            offset = end + 1
            return value
        if first not in (b"l", b"d"):
            raise ValueError
        value = [] if first == b"l" else {}
        while raw[offset : offset + 1] != b"e":
            if first == b"l":
                value.append(parse(depth + 1))
            else:
                key = parse(depth + 1)
                if not isinstance(key, bytes) or key in value:
                    raise ValueError
                start = offset
                value[key] = parse(depth + 1)
                if depth == 0 and key == b"info":
                    info_slice = raw[start:offset]
        offset += 1
        return value

    try:
        root = parse()
        info = root[b"info"]
        if offset != len(raw) or not isinstance(info, dict) or not info_slice:
            raise ValueError
        ids = []
        if isinstance(info.get(b"pieces"), bytes) and len(info[b"pieces"]) % 20 == 0:
            ids.append(hashlib.sha1(info_slice).hexdigest())
        if info.get(b"meta version") == 2 and isinstance(info.get(b"file tree"), dict):
            ids.append(hashlib.sha256(info_slice).hexdigest())
        if not ids:
            raise ValueError
        name = info.get(b"name.utf-8", info.get(b"name", b"")).decode(
            "utf-8", "replace"
        )[:255]
        entries = _all_entries(info)
        videos = tuple(rel for leaf, rel, _ in entries if leaf.endswith(_VIDEO_SUFFIX_BYTES))
        subtitles = tuple(rel for leaf, rel, _ in entries if leaf.endswith(_SUBTITLE_SUFFIX_BYTES))
        audios = tuple(rel for leaf, rel, _ in entries if leaf.endswith(_AUDIO_SUFFIX_BYTES))
        archives = tuple(rel for leaf, rel, _ in entries if leaf.endswith(_ARCHIVE_SUFFIX_BYTES))
        sizes = tuple((rel, size) for _, rel, size in entries if size > 0)
        return Payload(
            tuple(ids),
            bool(force_private or info.get(b"private")),
            name or "手动种子",
            raw=raw,
            video_paths=videos,
            subtitle_paths=subtitles,
            total_bytes=_total_bytes(info),
            audio_paths=audios,
            archive_paths=archives,
            file_sizes=sizes,
        )
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, OverflowError):
        raise TransferError(
            "INVALID_TORRENT", "文件不是可识别的 BitTorrent 种子"
        ) from None
