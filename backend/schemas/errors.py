"""请求校验失败（422）时的中文说明。

FastAPI 默认把 pydantic 的错误列表原样返回（英文 msg、带 loc 和 input）。前端只显示
detail，这里改成一句指明字段的中文；也不再回显客户端发来的取值。
"""

from fastapi import HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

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


class CodedError(HTTPException):
    """detail 照旧是一句中文，另在响应顶层给出 code，调用方不用靠文字判断原因。"""

    def __init__(self, status_code, code, detail):
        super().__init__(status_code, detail)
        self.code = code


def inactive(detail="请先恢复片单") -> CodedError:
    """片单已暂停或停止跟踪，恢复后才能操作。"""
    return CodedError(409, "INACTIVE", detail)


async def http_error(request: Request, exc: StarletteHTTPException):
    """detail 保持各接口原来的样子；知道原因代码的，统一在顶层再给一份 code。"""
    response = await http_exception_handler(request, exc)
    detail = exc.detail
    code = getattr(exc, "code", None) or (detail.get("code") if isinstance(detail, dict) else None)
    if not code:
        return response
    return JSONResponse({"detail": detail, "code": code}, exc.status_code, headers=exc.headers)


class SettingsError(HTTPException):
    """保留 HTTPException 的字符串 detail，把定位信息放到响应顶层。"""

    def __init__(self, detail, field, *related, index=None, status_code=422, code=None, unknown=False):
        # 在这里导入：settings_ui 的面板字段来自设置项登记表，登记表的校验函数又要用本类。
        from ..settings_ui import settings_metadata

        super().__init__(status_code, detail)
        self.metadata = settings_metadata(field, *related, index=index)
        if unknown:
            # 例如 PUT /settings 中的 token 是未知字段，不能误指向独立的 OpenList 表单。
            self.metadata.pop("settings", None)
        if code is not None:
            self.metadata["code"] = code


async def settings_error(_request: Request, exc: SettingsError) -> JSONResponse:
    return JSONResponse({"detail": exc.detail, **exc.metadata}, exc.status_code)


_BAIDU_BODIES = {"/api/baidu/connection", "/api/baidu/connection/test"}
_SETTINGS_BODIES = {
    *_BAIDU_BODIES,
    "/api/settings", "/api/settings/naming-preview", "/api/settings/test",
    "/api/settings/test-sites", "/api/catalog-refresh", "/api/openlist", "/api/openlist/test",
}


async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    from ..settings_ui import settings_metadata

    errors = exc.errors()
    body = {"detail": summary(errors)}
    if errors and request.url.path in _SETTINGS_BODIES:
        loc = tuple(errors[0].get("loc") or ())
        if loc[:2] == ("body", "draft"):
            loc = ("body", *loc[2:])
        # JSON 解析失败时 loc[1] 是解析位置，不能当成列表下标。
        if len(loc) > 1 and loc[0] == "body" and isinstance(loc[1], str):
            index = next((part for part in loc[2:] if isinstance(part, int)), None)
            field = loc[1]
            if request.url.path in _BAIDU_BODIES and field in {"url", "token", "folder"}:
                field = "baidu_" + field
            body.update(settings_metadata(field, index=index))
    return JSONResponse(body, 422)
