"""请求体和响应模型共用的基类。"""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator


class Shape(BaseModel):
    """只用来描述形状的模型：嵌套在请求体字段里的结构，以及响应模型。

    多出来的字段一律保留（``extra="allow"``），文档里也照实写成允许额外字段。
    """

    model_config = ConfigDict(extra="allow")


class JsonBody(Shape):
    """JSON 请求体的基类：字段只写文档，处理函数拿 ``raw()`` 照旧自己校验。

    这些接口原来收 ``dict``，由处理函数和下游服务自己检查每个字段、给出中文提示。
    换成模型后行为必须完全不变，所以：

    - 子类的字段一律用 ``SkipValidation[...]`` 声明：类型写进文档，运行时不校验，
      也就不会把原来能过的请求挡下来，或把 ``"1"`` 转成 ``1`` 之类改掉取值；
    - ``extra="allow"``：没声明的键照样收下；
    - 只有请求体不是 JSON 对象（数组、字符串、null 等）时才是 422，和 ``dict`` 一样；
    - ``raw()`` 交出客户端发来的那个 JSON 对象本身：键的顺序、缺省和显式 ``null``
      的区别都原样保留，下游的 ``"key" in body`` 判断照旧成立。
    """

    _raw: dict[str, Any] = PrivateAttr(default_factory=dict)

    @model_validator(mode="wrap")
    @classmethod
    def _keep_raw(cls, value, handler):
        model = handler(value)
        if isinstance(value, dict):
            model._raw = value
        return model

    def raw(self) -> dict[str, Any]:
        """客户端发来的 JSON 对象，原样。"""
        return self._raw


def returns(model: type[BaseModel], description: str = "成功") -> dict:
    """路由的 ``responses=``：只把 200 的响应形状写进文档。

    不用 ``response_model=``：那会按模型过滤、转换返回值，接口的实际输出就变了。
    """
    return {200: {"model": model, "description": description}}


class CodedDetail(Shape):
    code: str = Field(description="错误代码，例如 NOT_SEASON_PACK")
    message: str = Field(description="给用户看的中文说明")


class ApiError(Shape):
    """出错时的响应。"""

    detail: str | CodedDetail = Field(
        description="给用户看的中文说明；部分下载接口在这里给出 code 和 message"
    )
    code: str | None = Field(None, description="部分接口附带的错误代码")


# create_app 传给 FastAPI(responses=...)：422 的 detail 是一句中文（见 backend/schemas/errors.py），
# 不是 FastAPI 默认的错误列表。
ERRORS = {422: {"model": ApiError, "description": "参数或请求体有误，detail 是中文说明"}}
