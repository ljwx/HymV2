"""应用组装入口按需加载，导入纯规格不应加载所有插件和运行层。"""

from importlib import import_module

__all__ = ["AppRegistry", "create_default_registry"]


def __getattr__(name):
    if name not in __all__:
        raise AttributeError(name)
    value = getattr(import_module("hym.apps.registry"), name)
    globals()[name] = value
    return value
