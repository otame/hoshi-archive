"""离线测试环境的字幕包：搜索结果里的一条，和按片单集数现做的压缩包。"""

import io
import zipfile


def packs():
    return [
        {
            "label": "演示整季字幕包.zip",
            "source": "demo",
            "title": "本地演示字幕",
            "url": "demo-season",
            "post": "",
            "script": "zh-Hans",
        }
    ]


def pack(c):
    name = c["work"]["title"] + ".BD.chs.zip"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for target in c["targets"]:
            key = target["key"]
            archive.writestr(
                key + ".chs.srt",
                f"1\n00:00:00,100 --> 00:00:02,000\n{key} 演示对白。\n",
            )
    return name, buf.getvalue()
