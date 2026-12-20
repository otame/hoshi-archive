"""Encrypted ZIP (ZipCrypto, WinZip AES) and 7z subtitle packs open with their password.

RAR passwords are covered in test_rar_subtitles.py.
"""

import base64
import io
import struct
import zipfile

import py7zr
import pytest
import pyzipper
from rar_builder import member, rar5
from subtitle_packs import order, srt
from zip_builder import BZIP2, zipcrypto

from backend.media.core import WRONG_OR_DAMAGED, MediaError
from backend.media.subtitles import (
    TEXT,
    import_subtitles,
    read_zip_bounded,
    stream_zip_bounded,
    unpack,
)

PASSWORD = "字幕组"
UTF8, GBK = PASSWORD.encode("utf-8"), PASSWORD.encode("gb18030")
FILES = [("简体/01.chs.srt", srt("对白" * 300)), ("说明.txt", b"readme")]
SEASON = [(f"简体/{i:02d}.chs.srt", srt(f"第{i}集的对白。")) for i in range(1, 13)]


def aes_zip(password, method=pyzipper.ZIP_DEFLATED, files=FILES):
    buffer = io.BytesIO()
    with pyzipper.AESZipFile(
        buffer, "w", compression=method, encryption=pyzipper.WZ_AES
    ) as archive:
        archive.setpassword(password)
        for name, data in files:
            archive.writestr(name, data)
    return buffer.getvalue()


def seven(header_encryption, files=FILES):
    buffer = io.BytesIO()
    with py7zr.SevenZipFile(
        buffer, "w", password=PASSWORD, header_encryption=header_encryption
    ) as archive:
        for name, data in files:
            archive.writestr(data, name)
    return buffer.getvalue()


@pytest.mark.parametrize(
    "ext, blob",
    [
        (".zip", zipcrypto(FILES, UTF8)),
        # Chinese Windows tools encode a ZipCrypto password in the system code page.
        (".zip", zipcrypto(FILES, GBK, BZIP2)),
        (".zip", aes_zip(UTF8)),
        (".zip", aes_zip(UTF8, pyzipper.ZIP_LZMA)),
        (".zip", aes_zip(GBK, pyzipper.ZIP_BZIP2)),
        (".7z", seven(header_encryption=False)),
        (".7z", seven(header_encryption=True)),
    ],
    ids=[
        "zipcrypto",
        "zipcrypto-gbk-bzip2",
        "aes",
        "aes-lzma",
        "aes-gbk-bzip2",
        "7z",
        "7z-names",
    ],
)
def test_encrypted_pack_opens_only_with_its_password(ext, blob):
    for password, code in [
        ("", "ARCHIVE_PASSWORD"),
        ("wrong", "ARCHIVE_PASSWORD_WRONG"),
    ]:
        with pytest.raises(MediaError) as caught:
            unpack("pack" + ext, blob, TEXT, password)
        assert caught.value.code == code
    assert unpack("pack" + ext, blob, TEXT, PASSWORD) == FILES[:1]


def test_encrypted_bzip2_and_lzma_members_keep_their_size_bound():
    for method in (pyzipper.ZIP_LZMA, pyzipper.ZIP_BZIP2):
        blob = aes_zip(b"pw", method, [("a.srt", bytes(1 << 20))])
        with pyzipper.AESZipFile(io.BytesIO(blob)) as archive:
            with pytest.raises(MediaError) as caught:
                read_zip_bounded(archive, archive.infolist()[0], 4096, password="pw")
        assert caught.value.code == "ARCHIVE_LIMIT"


def test_damaged_aes_member_fails_its_authentication_code():
    blob = bytearray(aes_zip(b"pw", pyzipper.ZIP_LZMA, [("a.srt", srt("对白" * 300))]))
    name_size, extra_size = struct.unpack("<HH", blob[26:30])
    # Past the local header, the 16-byte salt and the 2-byte password check value.
    blob[30 + name_size + extra_size + 18 + 10] ^= 0xFF
    with pytest.raises(MediaError) as caught:
        unpack("pack.zip", bytes(blob), TEXT, "pw")
    assert caught.value.code == "ARCHIVE_PASSWORD_WRONG"
    assert caught.value.message == WRONG_OR_DAMAGED


@pytest.mark.parametrize(
    "ext, blob",
    [
        (".zip", aes_zip(UTF8)),
        (".7z", seven(header_encryption=True)),
        (".rar", rar5(member("a.srt", srt("x"), password=PASSWORD), password=PASSWORD)),
    ],
    ids=["zip", "7z", "rar"],
)
def test_packs_nobody_can_unlock_are_refused_as_before(tmp_path, ext, blob):
    # Packs bundled in a release are read without anyone to ask for a password.
    with pytest.raises(MediaError) as caught:
        unpack("pack" + ext, blob, TEXT)
    assert (caught.value.code, caught.value.message) == (
        "ARCHIVE_UNSAFE",
        "不支持加密压缩包",
    )
    collection = {"id": "bundle", "work": {"title": "演示"}, "subtitle_preview": True}
    result = import_subtitles(tmp_path, collection, "Subs" + ext, blob, "bundled")
    assert [i["code"] for i in result["issues"]] == ["ARCHIVE_UNSAFE"]


def test_callers_without_a_password_prompt_still_refuse_encrypted_members():
    # The font collector reads archives with the standard zipfile and no password.
    blob = zipcrypto([("a.ttf", b"font")], b"pw")
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        with pytest.raises(MediaError) as caught:
            list(stream_zip_bounded(archive, archive.infolist()[0], 1 << 20))
    assert caught.value.code == "ARCHIVE_UNSAFE"


@pytest.mark.integration
@pytest.mark.parametrize(
    "filename, blob",
    [
        ("整季.chs.zip", aes_zip(UTF8, files=SEASON)),
        ("整季.chs.zip", zipcrypto(SEASON, GBK)),
        ("整季.chs.7z", seven(header_encryption=True, files=SEASON)),
    ],
    ids=["aes-zip", "zipcrypto-gbk", "7z-names"],
)
def test_uploaded_encrypted_pack_previews_after_its_password(tmp_path, filename, blob):
    client, base = order(tmp_path)
    upload = {
        "source": "upload",
        "filename": filename,
        "content_base64": base64.b64encode(blob).decode(),
    }
    for extra, code in [
        ({}, "ARCHIVE_PASSWORD"),
        ({"password": "x"}, "ARCHIVE_PASSWORD_WRONG"),
    ]:
        response = client.post(base + "/preview", json={**upload, **extra})
        assert response.status_code == 422
        assert response.json()["detail"]["code"] == code
    draft = client.post(base + "/preview", json={**upload, "password": PASSWORD}).json()
    assert len(draft["rows"]) == 12 and all(r["selected"] for r in draft["rows"])
