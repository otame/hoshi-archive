"""应用内更新：检查 GitHub Release、下载并验签分层更新包、装进 A/B 槽位、请引导器换槽重启。

和 ``backend/upgrade``（片源洗版）无关。各模块的分工：

* layout.py   持久化目录、版本比较、运行时兼容检查。引导器也用它，只依赖标准库。
* manifest.py 更新清单的 Ed25519 验签和逐项校验。
* releases.py 访问 GitHub：发行列表、清单和更新包下载，按设置走代理或镜像。
* service.py  一次更新的完整过程和进度；routes.py 是它的接口。
* restart.py  让当前进程优雅退出并交给引导器换槽。

目录布局（状态文件夹下的 updates/）::

    blobs/                  按内容命名的 Bangumi 索引和依赖包，几个版本共用
    slots/<版本>/app/       backend/ 与 frontend/dist/
    slots/<版本>/vendor/    依赖有变化时才有
    slots/<版本>/slot.json  这个槽位需要的运行时
    current、previous       正在用的和上一个版本号，"base" 是镜像或套件自带的那份
    state.json              待切换、试运行和最近一次更新的结果
    check.json              最近一次检查更新的缓存
"""
