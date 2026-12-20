"""RAR subtitle packs unpack like ZIP and 7z packs, under the same safety rules."""

import base64
import json

import pytest
from rar_builder import VOLUME, member, rar5
from subtitle_packs import order, srt

from backend.media import network, pack_sources, rar, subtitles
from backend.media.core import MediaError
from backend.media.subtitles import TEXT, unpack


def season(folder="简体/", password=None):
    """A whole season. With `password`, names and contents are encrypted (-hp)."""
    return rar5(
        *[
            member(
                f"{folder}{i:02d}.chs.srt", srt(f"第{i}集的对白。"), password=password
            )
            for i in range(1, 13)
        ],
        password=password,
    )


def test_rar_pack_unpacks_subtitles_in_chinese_folders():
    blob = rar5(
        ("简体/", None),
        ("简体/魔王2099 - 01.chs.srt", srt("简体对白")),
        ("繁體/魔王2099 - 01.cht.srt", srt("繁體對白")),
        ("说明.txt", b"readme"),
    )
    assert unpack("魔王2099 SC.rar", blob, TEXT) == [
        ("简体/魔王2099 - 01.chs.srt", srt("简体对白")),
        ("繁體/魔王2099 - 01.cht.srt", srt("繁體對白")),
    ]


@pytest.mark.parametrize(
    "blob, message",
    [
        (rar5(("../evil.srt", srt("x"))), "非安全路径"),
        (rar5(("/etc/evil.srt", srt("x"))), "非安全路径"),
        (rar5(("a.srt", srt("x")), ("A.SRT", srt("y"))), "重复条目"),
        (rar5(member("a.srt", link="/etc/passwd")), "链接"),
        (rar5(("inner.zip", b"PK")), "嵌套"),
        (rar5(member("a.srt", srt("x"), split=True)), "分卷"),
        (rar5(("a.srt", srt("x")), archive_flags=VOLUME), "分卷"),
    ],
    ids=[
        "parent",
        "absolute",
        "duplicate",
        "link",
        "nested",
        "split",
        "volume",
    ],
)
def test_rar_pack_refuses_unsafe_members(blob, message):
    with pytest.raises(MediaError) as caught:
        unpack("pack.rar", blob, TEXT)
    assert caught.value.code == "ARCHIVE_UNSAFE" and message in caught.value.message


def test_rar_pack_limits_hold_before_and_during_unpacking(tmp_path):
    huge = rar5(member("a.srt", srt("x"), size=subtitles.LIMIT_FILE + 1))
    with pytest.raises(MediaError) as caught:
        unpack("pack.rar", huge, TEXT)
    assert caught.value.code == "ARCHIVE_LIMIT"
    # The streaming bound is a second guard behind the header sizes.
    path = tmp_path / "pack.rar"
    path.write_bytes(rar5(("a.srt", srt("一" * 100)), ("b.srt", srt("二" * 100))))
    for limit_file, limit_total in [(10, 10**6), (10**6, 400)]:
        with pytest.raises(MediaError) as caught:
            rar.read(path, ["a.srt", "b.srt"], limit_file, limit_total)
        assert caught.value.code == "ARCHIVE_LIMIT"
    assert rar.read(path, ["b.srt"], 10**6, 10**6) == [("b.srt", srt("二" * 100))]


def test_damaged_rar_pack_is_reported_as_invalid():
    for blob in [
        rar5(member("a.srt", srt("x"), crc=1)),
        rar5(member("a.srt", srt("x"), size=5)),
    ]:
        with pytest.raises(MediaError) as caught:
            unpack("pack.rar", blob, TEXT)
        assert caught.value.code == "SUBTITLE_INVALID"


@pytest.mark.integration
def test_uploaded_rar_pack_previews_the_whole_season(tmp_path):
    client, base = order(tmp_path)
    upload = {
        "source": "upload",
        "filename": "整季.chs.rar",
        "content_base64": base64.b64encode(season()).decode(),
    }
    draft = client.post(base + "/preview", json=upload).json()
    assert len(draft["rows"]) == 12 and all(r["selected"] for r in draft["rows"])


@pytest.mark.integration
def test_nekomoe_rar_pack_is_listed_downloaded_and_previewed(tmp_path, monkeypatch):
    client, base = order(tmp_path)
    address = pack_sources.GROUP_PREFIX + "Show_BD_SC.rar"

    def read(url, *_):
        if url == pack_sources.GROUP_ASSETS:
            return f'<a href="{address}">Show_BD_SC.rar</a>'.encode()
        assert url == address
        return season("")

    monkeypatch.setattr(network, "_read", read)
    # The demo instance lists a fixed pack, so read the public index directly.
    listed = pack_sources.group_packages(tmp_path, {"work": {"title": "Show"}})
    assert [item["label"] for item in listed["items"]] == ["Show_BD_SC.rar"]
    draft = client.post(
        base + "/preview",
        json={"source": "nekomoe", "post": pack_sources.GROUP_PAGE, "url": address},
    ).json()
    assert len(draft["rows"]) == 12 and all(r["selected"] for r in draft["rows"])


@pytest.mark.parametrize(
    "blob",
    [
        rar5(
            member("简体/01.srt", srt("对白"), password="字幕组"),
            ("说明.srt", srt("公开")),
        ),
        rar5(member("简体/01.srt", srt("对白"), password="字幕组"), password="字幕组"),
    ],
    ids=["contents", "names-and-contents"],
)
def test_encrypted_rar_pack_opens_only_with_its_password(blob):
    for password, code in [
        ("", "ARCHIVE_PASSWORD"),
        ("wrong", "ARCHIVE_PASSWORD_WRONG"),
    ]:
        with pytest.raises(MediaError) as caught:
            unpack("pack.rar", blob, TEXT, password)
        assert caught.value.code == code
    members = dict(unpack("pack.rar", blob, TEXT, "字幕组"))
    assert members["简体/01.srt"] == srt("对白")


@pytest.mark.integration
def test_uploaded_encrypted_rar_asks_for_its_password(tmp_path):
    client, base = order(tmp_path)
    upload = {
        "source": "upload",
        "filename": "整季.chs.rar",
        "content_base64": base64.b64encode(season(password="字幕组")).decode(),
    }
    for extra, code in [
        ({}, "ARCHIVE_PASSWORD"),
        ({"password": "x"}, "ARCHIVE_PASSWORD_WRONG"),
    ]:
        response = client.post(base + "/preview", json={**upload, **extra})
        assert response.status_code == 422
        assert response.json()["detail"]["code"] == code
    for bad in [123, "x" * 128, "a\x00b", "\ud800"]:
        # json.dumps escapes the lone surrogate, as a browser would.
        payload = json.dumps({**upload, "password": bad})
        response = client.post(
            base + "/preview",
            content=payload,
            headers={"Content-Type": "application/json"},
        )
        assert (
            response.status_code == 422 and response.json()["detail"] == "解压密码无效"
        )
    draft = client.post(base + "/preview", json={**upload, "password": "字幕组"}).json()
    assert len(draft["rows"]) == 12 and all(r["selected"] for r in draft["rows"])


def _kept(path):
    """What the file holds now. SQLite deletes a database's -wal and -shm files when a
    background thread closes the last connection, so a file listed a moment ago may be
    gone: a file that no longer exists keeps nothing."""
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return b""


@pytest.mark.integration
def test_forum_pack_password_retry_downloads_again_and_is_never_stored(
    tmp_path, monkeypatch
):
    client, base = order(tmp_path)
    post = "https://bbs.acgrip.com/thread-15-1-1.html"
    attachment = "https://bbs.acgrip.com/attachment.php?id=10"
    secret = "暗号-7Qx"
    downloads = []

    def read(url, *_):
        if url == post:
            return "<a href='attachment.php?id=10'>整季 SC.rar</a>".encode()
        downloads.append(url)
        return season(password=secret)

    monkeypatch.setattr(network, "_read", read)
    body = {"source": "vcb", "post": post, "url": attachment}
    for extra, code in [
        ({}, "ARCHIVE_PASSWORD"),
        ({}, "ARCHIVE_PASSWORD"),
        ({"password": "wrong"}, "ARCHIVE_PASSWORD_WRONG"),
    ]:
        response = client.post(base + "/preview", json={**body, **extra})
        assert response.json()["detail"]["code"] == code
    draft = client.post(base + "/preview", json={**body, "password": secret}).json()
    assert len(draft["rows"]) == 12 and all(r["selected"] for r in draft["rows"])
    # The repeat without a password came from the cache; password attempts skip it.
    assert downloads == [attachment] * 3
    stored = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert stored and not [p for p in stored if secret.encode() in _kept(p)]
