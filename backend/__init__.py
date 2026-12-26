"""Animation Blu-ray library manager."""

__version__ = "1.0.2"

# 向外部服务自报身份时用的同一个名字。只有两处另写：Bangumi 要求带上开发者和主页（bangumi.py），
# OpenList 的下载链接和取链接时的 User-Agent 绑在一起，不能随版本变（transfers/openlist.py）。
USER_AGENT = f"HoshiArchive/{__version__}"
