"""Exercise byte progress and download controls against an isolated local qBittorrent."""

import argparse
import base64
import hashlib
import json
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

from backend.app import create_app
from backend.db import release_connections
from backend.transfers import service
from backend.transfers.torrents import torrent_payload
from scripts.verify_l3 import COLLECTION, ROOT, bencode, instance, ports, wait_for


def verify(exe, directory):
    api_port, peer_port = ports(2)
    size = 16384
    name = "Orbit Archive S01 Complete.mkv"
    pieces = [b"A" * size, b"B" * size]
    torrent = bencode(
        {
            b"info": {
                b"name": name.encode(),
                b"private": 1,
                b"length": 2 * size,
                b"piece length": size,
                b"pieces": b"".join(hashlib.sha1(piece).digest() for piece in pieces),
            }
        }
    )
    digest = torrent_payload(torrent).hashes[0]
    app = create_app(directory / "app", "live", start_worker=False)
    with (
        TestClient(app) as client,
        instance(exe, directory / "qb", api_port, peer_port) as (qb, config, version),
    ):
        lib = app.state.library
        lib.configure({k: v for k, v in config.items() if k != "mode"})
        c = lib.create(COLLECTION["work"], "aired", COLLECTION["targets"], {})
        cid = c["id"]
        prefix = "/api/collections/" + cid
        dest = Path(config["download_root"]) / name
        # Only piece 1 verifies. With peer discovery disabled this stays an active 50% transfer.
        original = pieces[0] + b"X" * size
        dest.write_bytes(original)
        service.submit(
            lib.folder,
            lib.config(),
            c,
            {"torrent_base64": base64.b64encode(torrent).decode()},
        )

        def remote():
            return next((t for t in qb.torrents() if t["hash"] == digest), {})

        def observed():
            lib.downloads.step()
            res = client.get(prefix)
            res.raise_for_status()
            progress = res.json()["download_progress"]
            return (
                progress
                if progress["completed_bytes"] == size
                and progress["total_bytes"] == 2 * size
                else None
            )

        progress = wait_for(observed, "verified per-job byte counts", 45)
        for op, expected in (("pause", "paused"), ("resume", "active")):
            r = client.post(f"{prefix}/{op}")
            r.raise_for_status()
            assert r.json()["state"] == expected

            def confirmed(operation=op):
                state = remote().get("state", "")
                return state and (
                    state.startswith(("paused", "stopped"))
                    if operation == "pause"
                    else state.endswith("DL")
                    and not state.startswith(("paused", "stopped"))
                )

            wait_for(confirmed, op + " visible in qBittorrent")
        removed = client.delete(prefix)
        removed.raise_for_status()
        assert removed.json()["state"] == "deleted"
        wait_for(lambda: not remote(), "qBittorrent removed the target registration")
        assert client.get(prefix).status_code == 404
        assert dest.read_bytes() == original
        return {
            "version": version,
            "completed_bytes": progress["completed_bytes"],
            "total_bytes": progress["total_bytes"],
            "remote_pause_resume_delete": True,
            "file_preserved": True,
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--qb", type=Path, required=True)
    exe = parser.parse_args().qb.resolve(strict=True)
    base = ROOT / ".work/qb-live"
    base.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="controls-", dir=base) as tmp:
        try:
            print(json.dumps(verify(exe, Path(tmp)), ensure_ascii=True))
        finally:
            release_connections()
