"""Issue the project-local, IP-specific TLS identity. Runs on the host, outside the app."""

import argparse
import hashlib
import ipaddress
import os
import secrets
import shutil
import ssl
import subprocess
import tempfile
from pathlib import Path


def openssl(*args, check=True):
    return subprocess.run(
        ["openssl", *map(str, args)],
        check=check,
        capture_output=True,
    )


def provision(root, address, reader_uid=None):
    ip = ipaddress.ip_address(address)
    mask = ipaddress.ip_network(str(ip) + "/" + str(ip.max_prefixlen)).netmask
    root = Path(root).absolute()
    if root.resolve() != root:
        raise ValueError("The project certificate directory must not traverse symlinks")
    root.mkdir(mode=0o700, exist_ok=True)
    authority, server = root / "authority", root / "server"
    for directory in (authority, server):
        if directory.is_symlink():
            raise ValueError("Unexpected symlink in certificate directory")
    ca, ca_key = authority / "ca.crt", authority / "ca.key"
    server_pem, server_key = server / "server.crt", server / "server.key"
    if any(
        p.is_symlink() for p in (ca, ca_key, server_pem, server_key, server / "ca.crt")
    ):
        raise ValueError("Certificate files must be regular files")
    with tempfile.TemporaryDirectory(dir=root) as scratch:
        work = Path(scratch)
        conf = work / "issuing.cnf"
        # Both permitting and excluding the reserved DNS subtree prevents this
        # IP-only authority from issuing a valid certificate for any DNS name.
        conf.write_text(
            "[req]\ndistinguished_name=dn\n[dn]\n[authority]\n"
            "basicConstraints=critical,CA:TRUE,pathlen:0\nkeyUsage=critical,keyCertSign,cRLSign\n"
            "extendedKeyUsage=serverAuth\nsubjectKeyIdentifier=hash\n"
            f"nameConstraints=critical,permitted;IP:{ip}/{mask},permitted;DNS:hoshi-archive.invalid,"
            "excluded;DNS:hoshi-archive.invalid\n[server]\nbasicConstraints=critical,CA:FALSE\n"
            "keyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n"
            f"subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\nsubjectAltName=critical,IP:{ip}\n",
            encoding="ascii",
        )
        if not authority.exists():
            new_ca = work / "authority"
            new_ca.mkdir(mode=0o700)
            openssl(
                "req",
                "-new",
                "-x509",
                "-sha256",
                "-days",
                "3650",
                "-newkey",
                "rsa:3072",
                "-nodes",
                "-keyout",
                new_ca / "ca.key",
                "-out",
                new_ca / "ca.crt",
                "-config",
                conf,
                "-extensions",
                "authority",
                "-subj",
                "/CN=Hoshi Archive LAN CA " + str(ip),
            )
            (new_ca / "ca.key").chmod(0o600)
            new_ca.rename(authority)
        if not ca.is_file() or not ca_key.is_file():
            raise RuntimeError("The existing local CA is incomplete")
        server.mkdir(mode=0o755, exist_ok=True)
        # The app UID can traverse this read-only bind mount and read its leaf key.
        server.chmod(0o755)
        good = server_pem.is_file() and server_key.is_file()
        if good:
            good = not openssl(
                "x509", "-checkend", "2592000", "-in", server_pem, "-noout", check=False
            ).returncode
        if good:
            good = not openssl(
                "verify",
                "-purpose",
                "sslserver",
                "-verify_ip",
                str(ip),
                "-CAfile",
                ca,
                server_pem,
                check=False,
            ).returncode
        if good:
            try:
                ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(
                    str(server_pem), str(server_key)
                )
            except (OSError, ssl.SSLError):
                good = False
        if not good:
            key, csr, cert = (
                work / "server.key",
                work / "server.csr",
                work / "server.crt",
            )
            openssl(
                "req",
                "-new",
                "-sha256",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-keyout",
                key,
                "-out",
                csr,
                "-config",
                conf,
                "-subj",
                "/",
            )
            openssl(
                "x509",
                "-req",
                "-in",
                csr,
                "-CA",
                ca,
                "-CAkey",
                ca_key,
                "-set_serial",
                "0x" + secrets.token_hex(16),
                "-sha256",
                "-days",
                "365",
                "-extfile",
                conf,
                "-extensions",
                "server",
                "-out",
                cert,
            )
            openssl(
                "verify",
                "-purpose",
                "sslserver",
                "-verify_ip",
                str(ip),
                "-CAfile",
                ca,
                cert,
            )
            ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(str(cert), str(key))
            if os.name == "nt":
                for existing in (server_key, server_pem):
                    if existing.exists():
                        existing.chmod(0o600)
            key.chmod(0o400)
            cert.chmod(0o444)
            os.replace(key, server_key)
            os.replace(cert, server_pem)
        if reader_uid is not None and os.name == "posix":
            os.chown(server_key, reader_uid, -1)
        server_key.chmod(0o400)
        target = server / "ca.crt"
        if not target.is_file() or target.read_bytes() != ca.read_bytes():
            public = work / "public.crt"
            shutil.copyfile(ca, public)
            if os.name == "nt" and target.exists():
                target.chmod(0o644)
            public.chmod(0o444)
            os.replace(public, target)
    der = ssl.PEM_cert_to_DER_cert(ca.read_text(encoding="ascii"))
    return hashlib.sha256(der).hexdigest()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("directory")
    ap.add_argument("ip")
    ap.add_argument("--reader-uid", type=int)
    args = ap.parse_args()
    try:
        fingerprint = provision(args.directory, args.ip, args.reader_uid)
    except subprocess.CalledProcessError as error:
        raise SystemExit("OpenSSL: " + error.stderr.decode(errors="replace")[-500:]) from error
    print("Hoshi Archive LAN CA SHA-256:", fingerprint)
