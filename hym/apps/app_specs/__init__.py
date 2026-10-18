"""各 App 独立的业务流程与页面标记声明。"""

from importlib import import_module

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


def __getattr__(name):
    if name not in __all__:
        raise AttributeError(name)
    value = getattr(import_module(f"hym.apps.app_specs.{name.removesuffix('_spec')}"), name)
    globals()[name] = value
    return value
