"""Resolve AstrBot's data.plugins imports exclusively from the selected code slot."""
from __future__ import annotations

from importlib.machinery import ModuleSpec
from importlib.util import module_from_spec
from pathlib import Path
import sys


def bind_plugin_namespace(plugin_dir: str) -> None:
    """Keep discovery, normal imports and reloads on the same plugin directory.

    The CLI prepends the writable data root to sys.path. In a layered install
    it can still contain legacy plugins. A static package path also excludes
    those modules after importlib invalidates the namespace cache.
    """
    plugins = Path(plugin_dir).resolve(strict=True)
    if not plugins.is_dir():
        raise NotADirectoryError(plugins)
    for name, path in (("data", plugins.parent), ("data.plugins", plugins)):
        loaded = sys.modules.get(name)
        if loaded is not None:
            roots = tuple(Path(item).resolve() for item in getattr(loaded, "__path__", ()))
            if roots != (path,):
                raise ImportError(f"{name} 已从其他目录加载，请完全退出回复引擎后重试。")
            continue
        spec = ModuleSpec(name, loader=None, is_package=True)
        spec.submodule_search_locations = [str(path)]
        package = module_from_spec(spec)
        sys.modules[name] = package
        if name == "data.plugins":
            sys.modules["data"].plugins = package
