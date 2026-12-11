"""请求校验失败（422）时的中文说明。

FastAPI 默认把 pydantic 的错误列表原样返回（英文 msg、带 loc 和 input）。前端只显示
detail，这里改成一句指明字段的中文；也不再回显客户端发来的取值。
"""

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

_PLACES = {"query": "查询参数", "path": "路径参数", "header": "请求头", "cookie": "Cookie"}


def _where(loc) -> str:
    """出错的位置，例如「字段 feeds[0].type 」「查询参数 page 」「请求体」。"""
    place, *rest = tuple(loc or ("body",))
    name = ""
    for part in rest:
        name += f"[{part}]" if isinstance(part, int) else (f".{part}" if name else str(part))
    if place == "body":
        return f"字段 {name} " if name else "请求体"
    label = _PLACES.get(place, "参数")
    return f"{label} {name} " if name else label


def _choices(expected) -> str:
    # pydantic 写成 "'a', 'b' or 'c'"
    return "、".join(
        part.strip() for part in str(expected).replace(" or ", ", ").split(", ") if part.strip()
    )


def describe(error: dict) -> str:
    """一条 pydantic 错误的中文说明。"""
    kind = error.get("type", "")
    ctx = error.get("ctx") or {}
    if kind == "json_invalid":
        return "请求内容不是有效的 JSON"
    where = _where(error.get("loc"))
    if kind == "missing":
        text = f"缺少{where}"
    elif kind in {"dict_type", "model_type", "model_attributes_type"}:
        text = f"{where}需要是 JSON 对象"
    elif kind == "string_type":
        text = f"{where}需要是文本"
    elif kind in {"int_type", "int_parsing", "int_from_float"}:
        text = f"{where}需要是整数"
    elif kind in {"float_type", "float_parsing", "finite_number"}:
        text = f"{where}需要是数字"
    elif kind in {"bool_type", "bool_parsing"}:
        text = f"{where}需要是 true 或 false"
    elif kind in {"list_type", "tuple_type", "set_type"}:
        text = f"{where}需要是列表"
    elif kind in {"literal_error", "enum"} and "expected" in ctx:
        text = f"{where}只能是 {_choices(ctx['expected'])}"
    elif kind == "string_too_long":
        text = f"{where}最多 {ctx.get('max_length')} 个字符"
    elif kind == "string_too_short":
        text = f"{where}至少需要 {ctx.get('min_length')} 个字符"
    elif kind == "too_long":
        text = f"{where}最多 {ctx.get('max_length')} 项"
    elif kind == "too_short":
        text = f"{where}至少需要 {ctx.get('min_length')} 项"
    elif kind == "greater_than_equal":
        text = f"{where}不能小于 {ctx.get('ge')}"
    elif kind == "greater_than":
        text = f"{where}需要大于 {ctx.get('gt')}"
    elif kind == "less_than_equal":
        text = f"{where}不能大于 {ctx.get('le')}"
    elif kind == "less_than":
        text = f"{where}需要小于 {ctx.get('lt')}"
    elif kind == "extra_forbidden":
        text = f"不支持{where}"
    else:
        text = f"{where}格式无效"
    return text.strip()


def summary(errors) -> str:
    """多条错误合成一句，去掉重复，最多列五条。"""
    texts = list(dict.fromkeys(describe(error) for error in errors))
    return "；".join(texts[:5]) or "请求参数有误"


async def validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse({"detail": summary(exc.errors())}, 422)
