"""Shared helpers for the subtitle package tests."""

from fastapi.testclient import TestClient

from backend.app import create_app


def srt(text):
    return f"1\n00:00:00,100 --> 00:00:02,000\n{text}\n".encode()


def order(folder):
    """A demo app with a 12-episode order; returns the client and its pack API base."""
    client = TestClient(create_app(folder, "demo", start_worker=False))
    response = client.post(
        "/api/collections",
        json={
            "work_ref": {"provider": "tmdb", "kind": "tv", "source_id": "900001"},
            "keys": [f"S01E{i:02d}" for i in range(1, 13)],
        },
    )
    response.raise_for_status()
    return client, "/api/collections/" + response.json()["id"] + "/subtitle-packs"
