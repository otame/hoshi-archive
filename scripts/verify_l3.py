"""Opt-in real-client smoke test. No user torrents, profiles or libraries required.

Windows example from the project root:
  python scripts/verify_l3.py --qb C:/portable/qbittorrent.exe --second-volume D:/
Use --copy-only to verify the real cross-volume publisher independently of qBittorrent.
"""

import argparse
import base64
import hashlib
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from urllib.parse import urlencode

from requests.cookies import RequestsCookieJar

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
# 脚本直接以 python scripts/verify_l3.py 运行，要先把仓库根目录放进 sys.path 才能导入 backend。
from backend.db import release_connections  # noqa: E402
from backend.library import Library  # noqa: E402
from backend.media import apply_plan, build_plan  # noqa: E402
from backend.transfers import service  # noqa: E402
from backend.transfers.client import QBittorrent  # noqa: E402
from backend.transfers.torrents import TransferError, torrent_payload  # noqa: E402
from backend.transfers.transport import Http  # noqa: E402

NAME = "Orbit - S01E01 [BD 1080p].mkv"
COLLECTION = {
    "id": "isolated-l3",
    "order": "aired",
    "policy": {},
    "decisions": {"waivers": ["S01E01"]},
    "work": {
        "provider": "tmdb",
        "source_id": "900001",
        "kind": "tv",
        "title": "Orbit",
        "year": 2023,
    },
    "targets": [{"key": "S01E01", "title": "Orbit", "season": 1, "episode": 1}],
}


def bencode(value):
    if isinstance(value, dict):
        return (
            b"d"
            + b"".join(bencode(k) + bencode(value[k]) for k in sorted(value))
            + b"e"
        )
    if isinstance(value, int):
        return b"i" + str(value).encode() + b"e"
    return str(len(value)).encode() + b":" + value


def wait_for(fn, label, timeout=25):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        value = fn()
        if value:
            return value
        time.sleep(0.3)
    raise RuntimeError("timed out: " + label)


def ports(n):
    with ExitStack() as stack:
        sockets = [stack.enter_context(socket.socket()) for _ in range(n)]
        for s in sockets:
            s.bind(("127.0.0.1", 0))
        return [s.getsockname()[1] for s in sockets]


@contextmanager
def instance(exe, folder, api_port, peer_port):
    profile = folder / "profile"
    config_folder = profile / "qBittorrent/config"
    config_folder.mkdir(parents=True)
    downloads = folder / "downloads"
    downloads.mkdir()
    ini = config_folder / "qBittorrent.ini"
    password = secrets.token_urlsafe(24)
    salt = os.urandom(16)
    key = hashlib.pbkdf2_hmac("sha512", password.encode(), salt, 100000, 64)
    encoded = (base64.b64encode(salt) + b":" + base64.b64encode(key)).decode("ascii")
    ini.write_text(
        "[WebUI]\nEnabled=true\nAddress=127.0.0.1\nLocalHostAuth=true\nUseUPnP=false\n"
        f'Username=local-test\nPassword_PBKDF2="@ByteArray({encoded})"\n'
        "[Preferences]\nAdvanced\\updateCheck=false\nConnection\\ResolvePeerCountries=false\n"
        "General\\StartMinimized=true\nGeneral\\CloseToTray=false\n"
        "[BitTorrent]\nSession\\InterfaceAddress=127.0.0.1\nSession\\DHTEnabled=false\n"
        "Session\\LSDEnabled=false\nSession\\PeXEnabled=false\n"
        f"Session\\DefaultSavePath={downloads.as_posix()}\n"
        "[Network]\nPortForwardingEnabled=false\n",
        encoding="utf-8",
    )
    win = subprocess.STARTUPINFO()
    win.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    win.wShowWindow = 0
    output = (folder / "process.log").open("wb")
    proc = subprocess.Popen(
        [
            str(exe),
            "--confirm-legal-notice",
            "--no-splash",
            f"--profile={profile}",
            f"--webui-port={api_port}",
            f"--torrenting-port={peer_port}",
        ],
        startupinfo=win,
        creationflags=subprocess.CREATE_NO_WINDOW,
        cwd=folder,
        stdout=output,
        stderr=output,
    )
    output.close()
    cfg = {
        "mode": "live",
        "qb_url": f"http://127.0.0.1:{api_port}",
        "download_root": str(downloads),
        "path_mappings": [],
    }
    qb = None

    def started():
        nonlocal qb
        if proc.poll() is not None:
            raise RuntimeError("isolated qBittorrent exited: " + str(proc.returncode))
        try:
            # The application only speaks API keys. Signing in with the profile's
            # password happens here, once, to issue the key for this temporary WebUI.
            candidate = QBittorrent(cfg)
            candidate.http = Http(direct=True, rate_limit=False, cookie_jar=RequestsCookieJar())
            candidate.http.send(
                candidate.base + "auth/login",
                urlencode({"username": "local-test", "password": password}).encode(),
                candidate.headers,
            )
            version = candidate.version()
            qb = candidate
            return version
        except TransferError:
            return ""

    try:
        try:
            version = wait_for(started, "isolated qBittorrent initialization")
        except RuntimeError:
            for log in folder.rglob("*.log"):
                rows = log.read_text(encoding="utf-8", errors="replace").splitlines()
                print(
                    log.name,
                    " / ".join(s for s in rows[-16:] if "password" not in s.lower()),
                    flush=True,
                )
            names = [str(f.relative_to(folder)) for f in folder.rglob("*.ini")]
            print("Isolated config files:", names, flush=True)
            raise
        prefs = json.loads(qb.http.get(qb.base + "app/preferences", headers=qb.headers))
        assert (
            prefs["web_ui_address"] == "127.0.0.1" and prefs["listen_port"] == peer_port
        )
        assert prefs["current_interface_address"] == "127.0.0.1"
        assert not (prefs["dht"] or prefs["pex"] or prefs["lsd"])
        assert (
            Path(prefs["save_path"]).resolve() == downloads.resolve()
            and not qb.torrents()
        )
        # Bootstrap only this temporary WebUI profile. Use a fresh Bearer-only
        # client for every download operation, including the application's submission.
        issued = json.loads(qb.http.send(qb.base + "app/rotateAPIKey", b"", qb.headers))
        cfg["qb_api_key"] = issued["apiKey"]
        qb = QBittorrent(cfg)
        assert qb.version() == version and not qb.torrents()
        yield qb, cfg, version
    finally:
        if proc.poll() is None:
            try:
                if qb is None:
                    proc.terminate()
                else:
                    qb.http.send(qb.base + "app/shutdown", b"", qb.headers)
                proc.wait(timeout=8)
            except (TransferError, subprocess.TimeoutExpired):
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=8)


def publish_copy(source, scratch, second_volume, assets=None):
    base = Path(second_volume).resolve(strict=True)
    if base.stat().st_dev == source.stat().st_dev:
        raise ValueError("second volume must be a different mounted filesystem")
    with tempfile.TemporaryDirectory(dir=base, prefix="animebd-l3-") as tmp:
        target = Path(tmp).resolve()
        assert target.parent == base and target.name.startswith("animebd-l3-")
        config = {
            "mode": "live",
            "download_root": str(source.parent),
            "tv_root": str(target / "TV Shows"),
            "movie_root": str(target / "Movies"),
            "path_mappings": [],
        }
        if assets is None:
            assets = [
                {
                    "path": str(source),
                    "relative": source.name,
                    "release": "Orbit BDRip",
                    "transfer_id": "local",
                }
            ]
        plan = build_plan(scratch, config, COLLECTION, assets, COLLECTION["decisions"])
        assert len(plan["files"]) == 1, plan["issues"]
        item = plan["files"][0]
        assert item["mode"] == "copy"
        result = apply_plan(scratch, config, COLLECTION, plan)
        assert result["published"] == ["S01E01"], result["issues"]
        dest = Path(item["destination"])
        assert (
            dest.resolve().is_relative_to(target)
            and dest.stat().st_dev != source.stat().st_dev
        )
        assert dest.read_bytes() == source.read_bytes()
        return {
            "cross_volume": "passed",
            "from": source.drive,
            "to": dest.drive,
            "bytes": dest.stat().st_size,
            "sha256": hashlib.sha256(dest.read_bytes()).hexdigest(),
        }


def transfer(exe, scratch, second_volume):
    p1, p2, p3, p4 = ports(4)
    fixture = ROOT / "backend/media/fixtures/sample.mkv"
    raw = fixture.read_bytes()
    pieces = b"".join(
        hashlib.sha1(raw[i : i + 16384]).digest() for i in range(0, len(raw), 16384)
    )
    torrent = bencode(
        {
            b"info": {
                b"length": len(raw),
                b"name": NAME.encode(),
                b"piece length": 16384,
                b"pieces": pieces,
                b"private": 1,
            }
        }
    )
    payload = torrent_payload(torrent)
    target_volume = Path(second_volume).resolve(strict=True)
    assert target_volume.stat().st_dev != scratch.stat().st_dev
    with (
        tempfile.TemporaryDirectory(prefix="animebd-l3-", dir=target_volume) as tmp,
        instance(exe, scratch / "seed", p1, p2) as (seed, scfg, ver),
        instance(exe, scratch / "leech", p3, p4) as (leech, lcfg, _),
    ):
        original = Path(scfg["download_root"]) / NAME
        original.write_bytes(raw)
        seed.add(payload, "local-seed")
        wait_for(
            lambda: any(
                t["progress"] == 1 and t["state"].endswith("UP")
                for t in seed.torrents()
            ),
            "seed recheck",
        )
        target = Path(tmp)
        lib = Library(scratch / "app", "live")
        lib.configure({
            **{k: v for k, v in lcfg.items() if k != "mode"},
            "tv_root": str(target/"TV"), "movie_root": str(target/"Movies"),
        })
        order = lib.create(COLLECTION["work"], "aired", COLLECTION["targets"], {})
        lib.decide(order["id"], "waive", {"key": "S01E01"})
        service.submit(
            lib.folder, lib.config(), order,
            {"torrent_base64": base64.b64encode(torrent).decode()},
        )
        lib.downloads.step()
        wait_for(
            lambda: any(t["hash"] == payload.hashes[0] for t in leech.torrents()),
            "leech accepted application submission",
        )

        def peers(qb, port):
            qb.http.send(
                qb.base + "torrents/addPeers",
                urlencode(
                    {"hashes": payload.hashes[0], "peers": f"127.0.0.1:{port}"}
                ).encode(),
                qb.headers,
            )

        peers(leech, p2)
        peers(seed, p4)

        def finished():
            lib.downloads.step()
            result = service.load_assets(lib.folder, lib.config(), order)
            return result["assets"]

        assets = wait_for(finished, "BitTorrent peer transfer", timeout=50)
        downloaded = Path(assets[0]["path"])
        assert downloaded.read_bytes() == raw

        def counter(qb, key):
            row = qb.torrents()[0]
            return max(row.get(key, 0), row.get(key + "_session", 0))

        wait_for(
            lambda: counter(leech, "downloaded") >= len(raw), "download byte accounting"
        )
        wait_for(
            lambda: counter(seed, "uploaded") >= len(raw), "upload byte accounting"
        )
        sentinel = downloaded.parent / "unmanaged.txt"
        sentinel.write_bytes(b"keep existing downloads")
        lib.start()
        try:
            def retired():
                status = lib.collection(order["id"])
                return (status["report"].get("complete") and not downloaded.exists()
                        and not any(t["hash"] == payload.hashes[0] for t in leech.torrents()))

            wait_for(retired, "verified library copy, source retirement and qB removal", timeout=85)
            dest = Path(lib.collection(order["id"])["report"]["rows"][0]["destination"])
            assert dest.is_relative_to(target) and dest.stat().st_dev == target_volume.stat().st_dev
            assert dest.read_bytes() == raw and original.read_bytes() == raw
            assert sentinel.read_bytes() == b"keep existing downloads"
            return {"qBittorrent": ver, "removed_torrents": 1, "source_deleted": True,
                    "cross_volume": "passed", "bytes": dest.stat().st_size,
                    "sha256": hashlib.sha256(raw).hexdigest()}
        finally:
            lib.close()
            release_connections()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--qb", type=Path)
    parser.add_argument("--copy-only", action="store_true")
    parser.add_argument("--second-volume", type=Path, required=True)
    args = parser.parse_args()
    base = ROOT / ".work/qb-live"
    base.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=base, prefix="run-") as tmp:
        scratch = Path(tmp).resolve()
        assert scratch.parent == base.resolve() and scratch.name.startswith("run-")
        if args.copy_only:
            src = scratch / "downloads" / NAME
            src.parent.mkdir()
            shutil.copyfile(ROOT / "backend/media/fixtures/sample.mkv", src)
            result = publish_copy(src, scratch, args.second_volume)
        else:
            if not args.qb or os.name != "nt":
                parser.error(
                    "provide a Windows portable --qb executable or --copy-only"
                )
            result = transfer(args.qb.resolve(strict=True), scratch, args.second_volume)
        print(json.dumps(result, ensure_ascii=True))
