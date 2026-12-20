import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.app import FrontendFiles

pytestmark = pytest.mark.integration


def client(tmp_path):
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "index-abc123.js").write_text("console.log(1)")
    (tmp_path / "art").mkdir()
    (tmp_path / "art" / "poster.jpg").write_bytes(b"\xff\xd8\xff")
    (tmp_path / "index.html").write_text("<!doctype html><title>星轨片库</title>")
    (tmp_path / "licenses.html").write_text("<!doctype html>")
    app = FastAPI()
    app.mount("/", FrontendFiles(directory=tmp_path, html=True), name="ui")
    return TestClient(app)


def test_hashed_assets_are_cached_for_a_year(tmp_path):
    response = client(tmp_path).get("/assets/index-abc123.js")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "public, max-age=31536000, immutable"


def test_html_is_revalidated_on_every_load(tmp_path):
    http = client(tmp_path)
    for path in ("/", "/index.html", "/licenses.html"):
        response = http.get(path)
        assert response.status_code == 200, path
        assert response.headers["cache-control"] == "no-cache", path
    # 带 ETag 回来时仍是 304，同样要求下次再确认。
    etag = http.get("/").headers["etag"]
    revalidated = http.get("/", headers={"If-None-Match": etag})
    assert revalidated.status_code == 304
    assert revalidated.headers["cache-control"] == "no-cache"


def test_other_files_and_missing_files_keep_default_headers(tmp_path):
    http = client(tmp_path)
    assert "cache-control" not in http.get("/art/poster.jpg").headers
    missing = http.get("/assets/missing.js")
    assert missing.status_code == 404
    assert "cache-control" not in missing.headers
