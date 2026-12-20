"""Public BD file listings at the shared manifest, organizer and Plex entry points."""

import json
import re
from pathlib import Path, PurePosixPath

import pytest

from backend.media import apply_plan, build_plan
from backend.media.core import classify, source_keys
from backend.media.release_assets import association
from backend.media.subtitles import language
from backend.release_groups import GROUP_NAMES, credited_groups, preferred_name
from backend.transfers import search, sources
from backend.transfers.season_pack import manifest_status

HERE = Path(__file__).parent
SAMPLES = [
    item
    for path in sorted((HERE / "fixtures").glob("bd_groups_*.json"))
    for item in json.loads(path.read_text(encoding="utf-8-sig"))
]
VIDEO = HERE.parent / "backend/media/fixtures/sample.mkv"
SUBTITLE = "1\n00:00:00,100 --> 00:00:01,600\n这是简体中文字幕。\n".encode()


def numbers(member):
    return member["episodes"] if "episodes" in member else [member["episode"]]


def collection(sample, members):
    season = sample["season"]
    targets = [
        {"key": f"S{season:02d}E{ep:02d}", "season": season, "episode": ep}
        for ep in sorted({ep for member in members for ep in numbers(member)})
    ]
    return {
        "id": "order",
        "order": "aired",
        "policy": {"season_pack": True},
        "work": {
            "title": sample["title"],
            "aliases": sample.get("aliases", []),
            "provider": "tmdb",
            "source_id": "123",
            "kind": "tv",
        },
        "targets": targets,
    }


def test_each_suggested_group_has_a_public_file_listing():
    assert len(set(GROUP_NAMES)) == len(GROUP_NAMES) == 20
    assert {s["group"] for s in SAMPLES} == set(GROUP_NAMES)
    for s in SAMPLES:
        assert s["source_url"].startswith("https://") and s["episodes"]
        assert s["group"] in credited_groups(s["release"])
        assert sources.classify(s["release"]) == "bdrip"


def test_search_credits_aliases_and_source_type():
    assert credited_groups("【字幕组＆VCB Studio】作品 BDRip") == ["VCB-Studio"]
    assert credited_groups("[Snow-Raws,Rev] Show") == ["Snow-Raws"]
    assert credited_groups("Show (BD 1080p)-ANK-Raws.mkv") == ["ANK-Raws"]
    assert credited_groups("[Doki x UTW] Show") == ["Doki", "UTW"]
    assert credited_groups("[Orbit] Show") == ["Orbit"]
    assert preferred_name("Mozzi2") == preferred_name("Moozzi2")
    assert not credited_groups("Doki-Doki Literature Club [1080p]")
    assert not credited_groups("[1080p] The Story of Judas")
    assert sources.classify("[Judas] Show S01 1080p WEB-DL") == "web"
    assert sources.classify("[Doki] Show [Blu-ray 1080p REMUX]") == "remux"
    assert sources.classify("[VCB-Studio] Show [BDMV]") == "disc"
    assert sources.classify("[EMBER] Show 1080p") == "unknown"


def test_search_preference_uses_joint_credits_and_saved_alias(tmp_path, monkeypatch):
    def result(tag, seeders, digit):
        return sources.make_item(
            "nyaa",
            f"{tag} Show [01-12] BDRip",
            "",
            "magnet:?xt=urn:btih:" + digit * 40,
            seeds=seeders,
        )

    items = [result("[Judas]", 120, "1"), result("[Subs & Moozzi2]", 8, "2")]
    monkeypatch.setattr(search.demo, "search", lambda *_: (items, False))
    order = collection({"title": "Show", "season": 1}, [{"episode": 1}])
    cfg = {"mode": "demo", "release_group": "Mozzi2"}
    ranked = search.start(tmp_path, cfg, order, {"sources": ["nyaa"]})["items"]
    assert [r["group"] for r in ranked] == ["Moozzi2", "Judas"]
    assert "发行组" in ranked[0]["preference_matches"]


@pytest.mark.parametrize("sample", SAMPLES, ids=[s["group"] for s in SAMPLES])
def test_real_manifest_and_library_agree(sample):
    members = sample["episodes"]
    order = collection(sample, members)
    others = [*sample.get("extras", []), *sample.get("subtitles", [])]
    for m in members:
        keys = [f"S{sample['season']:02d}E{e:02d}" for e in numbers(m)]
        assert classify(m["path"], sample["season"]) == "video"
        assert source_keys(m["path"], order, release=sample["release"])[0] == keys
    assert manifest_status([m["path"] for m in members] + others, order) == "season"
    assert manifest_status(others, order) == "incompatible"
    for path in sample.get("extras", []):
        assert classify(path, sample["season"]) == "extra"
    videos = [
        (Path(m["path"]), f"S{sample['season']:02d}E{e:02d}", m["path"])
        for m in members
        for e in numbers(m)
    ]
    for sub, episode in zip(
        sample["subtitles"], sample.get("subtitle_episodes", []), strict=True
    ):
        expected_key = f"S{sample['season']:02d}E{episode:02d}"
        expected = next(path for path, key, _ in videos if key == expected_key)
        assert association(sub, videos, order) == expected


# Every group's names are checked against the manifest and library rules above, which is
# cheap. Publishing runs only for a plain pack, one without extras, and DBD-Raws, whose
# named bilingual tracks take their own path.
PUBLISHED = [s for s in SAMPLES if s["group"] in {"VCB-Studio", "EMBER", "DBD-Raws"}]


@pytest.mark.integration
@pytest.mark.parametrize("sample", PUBLISHED, ids=[s["group"] for s in PUBLISHED])
def test_automatic_plex_publication_with_group_filename(tmp_path, sample):
    # The listing supplies names. Our bundled video and Chinese sidecar supply bytes.
    member = sample["episodes"][0]
    order = collection(sample, [member])
    root = tmp_path / "downloads"
    root.mkdir()
    cfg = {
        "mode": "demo",
        "download_root": str(root),
        "publish_mode": "auto",
        "tv_root": str(tmp_path / "TV"),
        "movie_root": str(tmp_path / "Movies"),
    }
    assets = []

    def place(relative, contents):
        leaf = re.sub(r'[<>:"/\\|?*]', "_", PurePosixPath(relative).name)
        path = root / leaf
        path.write_bytes(contents)
        assets.append(
            {
                "relative": relative,
                "path": str(path),
                "transfer_id": "release",
                "release": sample["release"],
            }
        )
        return path

    source = place(member["path"], VIDEO.read_bytes())
    # DBD's named bilingual tracks exercise the real group convention in place of .chs.srt.
    if sample["group"] == "DBD-Raws":
        from backend.transfers.demo import ASS

        sub_bytes = ASS.format(first="这是一段简体对白。", last="第二段对白。").encode()
        sc, tc = sample["subtitles"]
        assert [language(PurePosixPath(p).name) for p in (sc, tc)] == [
            "zh-Hans",
            "zh-Hant",
        ]
        sub = place(sc, sub_bytes)
        traditional = place(
            tc, ASS.format(first="這是繁體對白。", last="第二段對白。").encode()
        )
    else:
        sub_bytes = SUBTITLE
        sub = place(
            str(PurePosixPath(member["path"]).with_suffix(".chs.srt")), sub_bytes
        )
    extras = sample.get("extras", [])[:1]
    extra = place(extras[0], VIDEO.read_bytes()) if extras else None
    plan = build_plan(tmp_path, cfg, order, assets)
    assert plan["issues"] == []
    assert all(row.get("local_simplified") for row in plan["rows"]), plan["rows"]
    applied = apply_plan(tmp_path, cfg, order, plan)
    assert not applied["issues"]
    assert set(applied["published"]) == {t["key"] for t in order["targets"]}
    destinations = {Path(f["source"]): Path(f["destination"]) for f in plan["files"]}
    episode = destinations[source]
    assert episode.parent.name == f"S{sample['season']:02d}"
    assert episode.parent.parent.name.endswith("{tmdb-123}")
    assert order["targets"][0]["key"] in episode.name
    assert (
        destinations[sub].parent == episode.parent
        and destinations[sub].read_bytes() == sub_bytes
    )
    if sample["group"] == "DBD-Raws":
        assert destinations[traditional].parent == episode.parent
        assert destinations[traditional] != destinations[sub]
    if extra:
        assert destinations[extra].parent == episode.parent / "Other"
    assert all(dst.is_file() for dst in destinations.values())
