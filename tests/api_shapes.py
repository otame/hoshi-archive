"""接口文档里写的响应形状，和真实响应对得上。

``returns(...)`` 和 ``JsonBody`` 只把形状写进文档，不校验也不过滤，所以要靠测试来对：conftest 让每个
测试里经过 TestClient 的请求都过一遍 ``check_documented``。
"""

import json
import re
import types
import typing
from functools import cache
from weakref import WeakKeyDictionary

from fastapi import FastAPI
from pydantic import BaseModel, TypeAdapter, ValidationError

from backend.schemas.base import Shape


def _options(annotation):
    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        return [a for a in typing.get_args(annotation) if a is not type(None)]
    return [annotation]


def _undocumented(annotation, value, path, found):
    """响应里有、模型里没写的字段（模型允许额外字段，校验本身发现不了）。"""
    for option in _options(annotation):
        origin = typing.get_origin(option)
        if isinstance(option, type) and issubclass(option, BaseModel) and isinstance(value, dict):
            for key, item in value.items():
                if key in option.model_fields:
                    _undocumented(option.model_fields[key].annotation, item, f"{path}.{key}", found)
                else:
                    found.add(f"{path}.{key}")
        elif origin is list and isinstance(value, list):
            (inner,) = typing.get_args(option) or (typing.Any,)
            for item in value:
                _undocumented(inner, item, path + "[]", found)
        elif origin is dict and isinstance(value, dict) and typing.get_args(option):
            for item in value.values():
                _undocumented(typing.get_args(option)[1], item, path + "{}", found)


def check_shape(model, data):
    model.model_validate(data)
    found = set()
    _undocumented(model, data, model.__name__, found)
    assert not found, f"响应里有文档没写的字段，请补进 backend/schemas/responses.py：{sorted(found)}"


def _models():
    """文档里出现的模型，按名字找类。"""
    found, todo = {}, [Shape]
    while todo:
        model = todo.pop()
        found.setdefault(model.__name__, model)
        todo.extend(model.__subclasses__())
    return found


def _named(models, schema):
    ref = (schema or {}).get("$ref", "")
    return models.get(ref.rpartition("/")[2])


_documented = {}
_isolated = WeakKeyDictionary()


def _operations(app):
    """[(方法, 地址的正则, 200 响应的模型, 请求体的模型)]，顺序和路由表一致；取自接口文档。"""
    # create_app 创建的完整片库共用一套路由。独立测试应用即使路由数相等，
    # 也可能分别挂了一个接口和一整个路由组，按实例缓存并随实例释放。
    if hasattr(app.state, "library") and hasattr(app.state, "updater"):
        documented, key = _documented, (app.title, app.version, len(app.routes))
    else:
        documented, key = _isolated, app
    if key not in documented:
        models, found = _models(), []
        for template, operations in app.openapi()["paths"].items():
            pattern = re.compile(re.sub(r"\\\{[^}]*\\\}", "[^/]+", re.escape(template)))
            for method, operation in operations.items():
                reply = operation.get("responses", {}).get("200", {}).get("content", {})
                body = operation.get("requestBody", {}).get("content", {})
                found.append((
                    method.upper(), pattern,
                    _named(models, reply.get("application/json", {}).get("schema")),
                    _named(models, body.get("application/json", {}).get("schema")),
                ))
        documented[key] = found
    return documented[key]


def _operation(app, method, path):
    if not isinstance(app, FastAPI):
        return None, None
    found = [
        (pattern.pattern.count("[^/]+"), reply, body)
        for verb, pattern, reply, body in _operations(app)
        if verb == method and pattern.fullmatch(path)
    ]
    # 写死的地址优先于带参数的（/api/collections/batch 不是 /api/collections/{cid}），和路由表一致。
    return min(found, key=lambda match: match[0])[1:] if found else (None, None)


def documented_get(client, route, model, *, cid=None, params=None):
    """在业务请求中固定文档声明的响应模型，实际字段由 TestClient 统一核对。"""
    response = client.get(route.format(cid=cid), params=params)
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/json")
    assert documented_model(client.app, "GET", response.request.url.path) is model
    documented = client.app.openapi()["paths"][route]["get"]["responses"]["200"]
    schema = documented["content"]["application/json"]["schema"]
    assert schema == {"$ref": f"#/components/schemas/{model.__name__}"}
    return response.json()


def documented_model(app, method, path):
    """这个请求落到的路由在文档里写的 200 响应模型；没写的返回 None。"""
    return _operation(app, method.upper(), path)[0]


@cache
def _field_types(model):
    return {
        field.alias or name: TypeAdapter(field.annotation) for name, field in model.model_fields.items()
    }


def check_body(model, body):
    """服务端收下的请求体里，写进文档的字段都是文档说的类型。

    请求体的字段只写文档、运行时不校验（见 backend/schemas/base.py 的 JsonBody），
    文档写错了没有别的地方会发现。
    """
    wrong, documented = {}, _field_types(model)
    for key, value in body.items():
        if key in documented:
            try:
                documented[key].validate_python(value)
            except ValidationError as exc:
                wrong[key] = exc.errors()[0]["msg"]
    assert not wrong, f"请求体和文档里的类型对不上，请改 backend/schemas/requests.py 的 {model.__name__}：{wrong}"


def check_documented(app, method, response):
    """一次请求：收下的请求体、200 的响应，都和接口文档对一遍。"""
    if not response.is_success:
        return
    reply, body = _operation(app, method.upper(), response.request.url.path)
    sent = response.request.headers.get("content-type", "")
    if body is not None and sent.startswith("application/json"):
        try:
            payload = json.loads(response.request.content)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            check_body(body, payload)
    if (
        reply is not None
        and response.status_code == 200
        and response.headers.get("content-type", "").startswith("application/json")
        # ?fields= 只取其中几个字段，本来就不是完整的形状。
        and "fields" not in response.request.url.params
    ):
        check_shape(reply, response.json())
