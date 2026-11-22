"""Populate the pre-season-only download format for compatibility checks."""

from backend import catalog


def seed_order(library, body):
    ref = body["work_ref"]
    order = body.get("order", "aired")
    provider, kind, sid = ref["provider"], ref["kind"], ref["source_id"]
    config = {**library.config(), "data_dir": library.folder}
    work = catalog.get_work(config, provider, kind, sid)
    targets = [
        t
        for t in catalog.get_episodes(config, provider, kind, sid, order)
        if t["key"] in body["keys"]
    ]
    assert {t["key"] for t in targets} == set(body["keys"])
    policy = {
        "preview": False,
        "strict_simplified": False,
        "text_only": False,
        "allow_traditional": True,
        **body.get("policy", {}),
    }
    return library.create(work, order, targets, policy, body.get("subject_id"))
