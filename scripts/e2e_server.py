"""Start the browser test server with an isolated demo library."""

import os
import tempfile
from pathlib import Path

import uvicorn

from backend.app import create_app

if __name__ == "__main__":
    # The browser suite runs on the fictional records; ANIMEBD_E2E_PACK=showcase serves
    # the scraped catalogue that people see.
    pack = os.environ.get("ANIMEBD_E2E_PACK", "fixtures")
    for key in list(os.environ):
        if key.startswith("ANIMEBD_") and key != "ANIMEBD_E2E_PORT":
            del os.environ[key]
    os.environ["ANIMEBD_DEMO_PACK"] = pack
    with tempfile.TemporaryDirectory(prefix="hoshi-browser-") as directory:
        uvicorn.run(
            create_app(Path(directory), mode="demo"),
            host="127.0.0.1",
            port=int(os.environ.get("ANIMEBD_E2E_PORT", "18879")),
            access_log=False,
        )
