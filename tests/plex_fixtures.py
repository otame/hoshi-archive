"""Plex response format and sync completion shared by the local Plex servers."""

import json
import time
from http.server import BaseHTTPRequestHandler

import pytest


class PlexHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def send_container(self, body):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"MediaContainer": body}).encode())

    def send_page(self, rows, query, *, default_size=None):
        if default_size is None:
            start = int(query["X-Plex-Container-Start"][0])
            size = int(query["X-Plex-Container-Size"][0])
        else:
            start = int(query.get("X-Plex-Container-Start", ["0"])[0])
            size = int(query.get("X-Plex-Container-Size", [default_size])[0])
        page = rows[start : start + size]
        self.send_container({
            "size": len(page),
            "offset": start,
            "totalSize": len(rows),
            "Metadata": page,
        })


def settled(client):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        status = client.get("/api/plex/status").json()
        if not status.get("syncing"):
            return status
        time.sleep(0.01)
    pytest.fail("Plex sync did not finish")
