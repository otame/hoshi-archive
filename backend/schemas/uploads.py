"""文件上传：multipart/form-data，文件放在 ``file`` 字段。

字幕、整季字幕包和自定义图片都发原始字节。字幕接口还收 JSON 形式的操作（选在线字幕包、
搜索论坛、选用已有候选），所以同一个接口按 Content-Type 分流：multipart 是上传，其余按
JSON 解析和校验（规则与 FastAPI 自动解析请求体时一致）。
"""

import json
from dataclasses import dataclass
from email.message import Message

from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError
from starlette.datastructures import UploadFile

FILE_FIELD = "file"


@dataclass(frozen=True)
class Upload:
    """multipart 上传的文件。

    ``data`` 最多读到上限多一个字节：超出上限时 ``too_large`` 为真，多余部分不再读进
    内存。没有 ``file`` 字段时文件名和内容都是空的，由接口按「文件名无效」等处理。
    """

    filename: str
    data: bytes
    too_large: bool


def is_multipart(request: Request) -> bool:
    kind = request.headers.get("content-type", "")
    return kind.split(";", 1)[0].strip().lower() == "multipart/form-data"


async def read_upload(request: Request, limit: int) -> Upload:
    form = await request.form(max_files=1, max_fields=16)
    try:
        item = form.get(FILE_FIELD)
        if not isinstance(item, UploadFile):
            return Upload("", b"", False)
        data = await item.read(limit + 1)
        return Upload(item.filename or "", data, len(data) > limit)
    finally:
        await form.close()


def _is_json(content_type: str | None) -> bool:
    if not content_type:
        return False
    message = Message()
    message["content-type"] = content_type
    subtype = message.get_content_subtype()
    return message.get_content_maintype() == "application" and (
        subtype == "json" or subtype.endswith("+json")
    )


async def json_body(request: Request, model: type[BaseModel]) -> BaseModel:
    """按 FastAPI 自动解析请求体的规则读 JSON 并校验：没有请求体、不是 JSON、不是对象
    都是 422。"""
    raw = await request.body()
    if not raw:
        raise RequestValidationError(
            [{"type": "missing", "loc": ("body",), "msg": "Field required", "input": None}]
        )
    value = raw
    if _is_json(request.headers.get("content-type")):
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RequestValidationError(
                [
                    {
                        "type": "json_invalid",
                        "loc": ("body", exc.pos),
                        "msg": "JSON decode error",
                        "input": {},
                        "ctx": {"error": exc.msg},
                    }
                ],
                body=exc.doc,
            ) from None
        except Exception:
            # 例如不是有效的 UTF-8：FastAPI 自动解析时也是这个 400。
            raise HTTPException(400, "There was an error parsing the body") from None
    try:
        return model.model_validate(value, from_attributes=True)
    except ValidationError as exc:
        raise RequestValidationError(
            [
                {**error, "loc": ("body", *error["loc"])}
                for error in exc.errors(include_url=False)
            ],
            body=value,
        ) from None


def file_only(limit: int):
    """依赖项：只收 multipart 上传。其他请求体和缺少 ``file`` 字段的表单一样是 422。"""

    async def payload(request: Request) -> Upload:
        if not is_multipart(request):
            raise RequestValidationError(
                [
                    {
                        "type": "missing",
                        "loc": ("body", FILE_FIELD),
                        "msg": "Field required",
                        "input": None,
                    }
                ]
            )
        return await read_upload(request, limit)

    return payload


def file_or_json(model: type[BaseModel], limit: int):
    """依赖项：multipart 请求返回 ``Upload``，其余按 ``model`` 解析成 JSON 请求体。"""

    async def payload(request: Request) -> Upload | BaseModel:
        if is_multipart(request):
            return await read_upload(request, limit)
        return await json_body(request, model)

    return payload


def file_body(file_description: str) -> dict:
    """路由的 ``openapi_extra``：只收 multipart 文件的接口。"""
    return {
        "requestBody": {
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "properties": {
                            FILE_FIELD: {
                                "type": "string",
                                "contentMediaType": "application/octet-stream",
                                "description": file_description,
                            }
                        },
                        "required": [FILE_FIELD],
                    }
                },
            },
        }
    }


def request_body(model: type[BaseModel], file_description: str) -> dict:
    """路由的 ``openapi_extra``：同一个接口既收 multipart 文件，也收 JSON。

    ``model`` 不能有嵌套模型：它的 JSON Schema 直接内联在这里。
    """
    schema = model.model_json_schema(ref_template="#/components/schemas/{model}")
    if "$defs" in schema:
        raise ValueError(f"{model.__name__} 含嵌套模型，不能内联")
    extra = file_body(file_description)
    extra["requestBody"]["content"]["application/json"] = {"schema": schema}
    return extra
