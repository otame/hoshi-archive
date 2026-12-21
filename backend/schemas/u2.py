"""星轨直连 U2 的一次性登录输入和可公开的连接状态。"""

from typing import Literal

from pydantic import BaseModel, Field

from .base import Shape

LoginMethod = Literal["account", "cookie"]


class U2Login(BaseModel):
    method: LoginMethod
    email: str = Field("", max_length=320, repr=False)
    password: str = Field("", max_length=1024, repr=False)
    otp: str = Field("", max_length=6, repr=False)
    captcha: str = Field("", max_length=4, repr=False)
    challenge_id: str = Field("", max_length=128, repr=False)
    cookie: str = Field("", max_length=16384, repr=False)


class U2Status(Shape):
    connected: bool
    method: LoginMethod | None = None
    username: str | None = None
    expired: bool = False


class U2Captcha(Shape):
    challenge_id: str
    image: str = Field(description="验证码图片的 data URL")
