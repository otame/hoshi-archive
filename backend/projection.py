"""``fields`` 参数：只返回调用方点名的字段。片单和入库预览完整时有几十 KB，脚本和 agent 多半只要几项。"""

from typing import Annotated

from fastapi import HTTPException, Query

Fields = Annotated[
    str | None,
    Query(
        max_length=500,
        description="只返回这些字段，逗号分隔，用点号取下一层，例如 id,state,report.issues；"
        "列表按每一项取。不填返回全部",
    ),
]


def _tree(fields):
    tree = {}
    for name in filter(None, (part.strip() for part in fields.split(","))):
        node, whole = tree, False
        parts = name.split(".")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
            if node is None:  # 已经点名要整个上层，下层不用再挑。
                whole = True
                break
        if not whole:
            node[parts[-1]] = None
    if not tree:
        raise HTTPException(422, "fields 需要至少一个字段名")
    return tree


def _pick(value, tree):
    if tree is None:
        return value
    if isinstance(value, list):
        return [_pick(item, tree) for item in value]
    if not isinstance(value, dict):
        return value
    return {key: _pick(value[key], sub) for key, sub in tree.items() if key in value}


def project(value, fields):
    """第一层写错的字段名报 422；更深的字段随片单状态时有时无，没有就省略。"""
    if fields is None:
        return value
    tree = _tree(fields)
    first = value[0] if isinstance(value, list) and value else value
    if isinstance(first, dict) and (unknown := [key for key in tree if key not in first]):
        raise HTTPException(
            422, f"没有字段 {'、'.join(unknown)}，可用的有 {'、'.join(sorted(first))}"
        )
    return _pick(value, tree)
