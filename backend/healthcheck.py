"""Container health probe. Fails when the HTTP server or the background worker is down."""

import os
import sys
import urllib.request


def main():
    port = os.environ.get("ANIMEBD_LISTEN_PORT", "8787")
    host = (os.environ.get("ANIMEBD_LISTEN_HOST") or "").strip()
    if host in ("", "0.0.0.0", "::", "[::]"):
        target = "127.0.0.1"
    elif ":" in host and not host.startswith("["):
        target = f"[{host}]"
    else:
        target = host
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://{target}:{port}/healthz", timeout=5) as reply:
            return 0 if reply.status == 200 else 1
    except OSError:
        return 1


if __name__ == "__main__":
    sys.exit(main())
