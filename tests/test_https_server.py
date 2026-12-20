import hashlib
import os
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import time
from pathlib import Path

import httpx2
import pytest

from backend.lan_certificate import provision

pytestmark = [pytest.mark.integration, pytest.mark.slow]


@pytest.mark.skipif(
    not shutil.which("openssl"), reason="Local certificate issuance needs OpenSSL"
)
def test_verified_https_and_http_share_one_lifespan_and_port(tmp_path):
    root = tmp_path / "tls"
    ip = "127.0.0.1"
    fingerprint = provision(root, ip)
    server = root / "server"
    original = (server / "server.crt").read_bytes()
    assert (
        provision(root, ip) == fingerprint
        and (server / "server.crt").read_bytes() == original
    )
    assert {p.name for p in server.iterdir()} == {"server.crt", "server.key", "ca.crt"}
    ctx = ssl.create_default_context(cafile=str(server / "ca.crt"))
    with socket.socket() as free:
        free.bind((ip, 0))
        port = free.getsockname()[1]
    password = secrets.token_urlsafe(18)
    env = {
        **os.environ,
        "ANIMEBD_MODE": "demo",
        "ANIMEBD_STATE": str(tmp_path / "state"),
        "ANIMEBD_ADMIN_PASSWORD": password,
        "ANIMEBD_LISTEN_HOST": ip,
        "ANIMEBD_LISTEN_PORT": str(port),
        "ANIMEBD_TLS_CERTFILE": str(server / "server.crt"),
        "ANIMEBD_TLS_KEYFILE": str(server / "server.key"),
        "ANIMEBD_TLS_CA_CERTFILE": str(server / "ca.crt"),
        "FORWARDED_ALLOW_IPS": ip,
    }
    process = subprocess.Popen(
        [sys.executable, "-m", "backend.server"],
        env=env,
        cwd=Path(__file__).resolve().parents[1],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 25
        https = f"https://{ip}:{port}"
        with (
            httpx2.Client(base_url=https, trust_env=False, verify=ctx) as browser,
            httpx2.Client(base_url=f"http://{ip}:{port}", trust_env=False) as plain,
        ):
            while True:
                if process.poll() is not None:
                    pytest.fail(process.stderr.read().decode(errors="replace")[-1500:])
                try:
                    if browser.get("/healthz").status_code == 200:
                        break
                except httpx2.ConnectError:
                    pass
                assert time.monotonic() < deadline
                time.sleep(0.1)
            # Idle plain or partial TLS clients must not block subsequent real requests.
            with (
                socket.create_connection((ip, port), timeout=3),
                socket.create_connection((ip, port), timeout=3) as partial,
            ):
                partial.sendall(b"\x16")
                assert (
                    plain.get("/healthz").json()
                    == browser.get("/healthz").json()
                    == {"status": "ok"}
                )
                public = plain.get("/tls/ca.crt")
                assert (
                    public.status_code == 200
                    and hashlib.sha256(public.content).hexdigest() == fingerprint
                )
                assert browser.get("/api/settings").status_code == 401
            data = {"username": "admin", "password": password}
            assert (
                browser.post(
                    "/api/auth/login",
                    headers={"Origin": "https://other.invalid"},
                    json=data,
                ).status_code
                == 403
            )
            auth = browser.post("/api/auth/login", headers={"Origin": https}, json=data)
            assert (
                auth.status_code == 200
                and "secure" in auth.headers["set-cookie"].lower()
            )
            assert browser.get("/api/settings").status_code == 200
            # Desktop clients can keep using plain HTTP; a trusted TLS-terminating
            # reverse proxy must preserve Host and send X-Forwarded-Proto.
            routed = plain.post(
                "/api/auth/login",
                headers={
                    "Origin": "https://hoshi.example.test",
                    "Host": "hoshi.example.test",
                    "X-Forwarded-Proto": "https",
                },
                json=data,
            )
            assert (
                routed.status_code == 200
                and "secure" in routed.headers["set-cookie"].lower()
            )
            new_password = secrets.token_urlsafe(18)
            assert (
                browser.post(
                    "/api/auth/password",
                    headers={"Origin": https},
                    json={
                        "current_password": password,
                        "new_password": new_password,
                        "confirm_password": new_password,
                    },
                ).status_code
                == 200
            )
            assert browser.get("/api/settings").status_code == 200
            with (
                socket.create_connection((ip, port), timeout=3) as raw,
                pytest.raises(ssl.SSLCertVerificationError),
            ):
                ctx.wrap_socket(raw, server_hostname="192.0.2.8")
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        process.stderr.close()
