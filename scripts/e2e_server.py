"""Start the browser test server: the offline simulation on an isolated, fictional library.

The app itself always runs for real. This script and tests/conftest.py are the only ways
into the simulation (fictional records, simulated downloads and publishing).
"""

import os
import tempfile
from pathlib import Path

import uvicorn

from backend.app import create_app

if __name__ == "__main__":
    for key in list(os.environ):
        if key.startswith("ANIMEBD_") and key != "ANIMEBD_E2E_PORT":
            del os.environ[key]
    with tempfile.TemporaryDirectory(prefix="hoshi-browser-") as directory:
        uvicorn.run(
            create_app(Path(directory), mode="demo"),
            host="127.0.0.1",
            port=int(os.environ.get("ANIMEBD_E2E_PORT", "18879")),
            access_log=False,
        )
