"""不属于某个业务包的接口，按领域拆成 APIRouter：

- ``system``：健康检查、局域网 CA 证书、登录页壁纸（路径写全，挂载时不加前缀）；
- ``settings``：设置读写、命名预览和连接测试（挂在 ``/api`` 下）；
- ``collections``：片单列表、详情和各种操作（挂在 ``/api`` 下）。

处理函数通过 ``request.app.state`` 拿到 create_app 建好的服务。登录校验是
``backend.auth`` 里按路径判断的中间件，与路由注册在哪个模块无关。
"""
