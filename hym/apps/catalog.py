"""兼容旧导入；新的 App 业务规格统一放在 app_specs 独立文件中。"""

from hym.apps.app_specs import (
    baidu_lite_spec,
    baidu_audio_spec,
    douyin_spec,
    fanqie_audio_spec,
    fanqie_novel_spec,
    hema_theater_spec,
    hongguo_comic_spec,
    hongguo_short_drama_spec,
    huolong_comic_spec,
    kuaishou_spec,
    qutoutiao_spec,
    toutiao_lite_spec,
    wukong_browser_spec,
    xifan_theater_spec,
    ximalaya_spec,
)

__all__ = (
    "kuaishou_spec",
    "douyin_spec",
    "qutoutiao_spec",
    "ximalaya_spec",
    "fanqie_novel_spec",
    "toutiao_lite_spec",
    "fanqie_audio_spec",
    "baidu_lite_spec",
    "baidu_audio_spec",
    "wukong_browser_spec",
    "hema_theater_spec",
    "hongguo_short_drama_spec",
    "huolong_comic_spec",
    "hongguo_comic_spec",
    "xifan_theater_spec",
)
