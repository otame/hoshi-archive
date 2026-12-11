"""接口契约：请求体与主要响应的模型、校验失败时的中文提示、文件上传。

- ``requests``：请求体模型。字段写进 /api/docs 和导出的 OpenAPI，供前端对照类型；
  校验却不比原来的 ``dict`` 更严（见 ``base.JsonBody``），处理函数照旧自己检查并给出
  中文提示。
- ``responses``：主要 GET 接口返回的形状，只通过路由的 ``responses={200: ...}`` 写进
  文档，不过滤也不改写返回值。tests/test_api_contract.py 用真实响应核对它们。
- ``errors``：请求校验失败（422）时给出中文说明。
- ``uploads``：multipart/form-data 文件上传，兼容旧页面发来的 base64 JSON。
"""
