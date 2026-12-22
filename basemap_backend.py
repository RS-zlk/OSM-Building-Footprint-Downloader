"""Discover optional TiffGetter backends for the GUI and its PyInstaller build."""

from __future__ import annotations

import sys
import warnings
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import Any, Callable


@dataclass
class BasemapBackend:
    sources: list[Any]
    api: Any = None
    client: Any = None
    legacy_fetcher: Any = None


_SOURCE_FIELDS = ("name", "display_name", "supports_history", "min_zoom", "max_zoom", "attribution", "usage_note", "experimental")
_API = ("Client", "FetchRequest", "FetchOptions", "OutputOptions", "Point", "CancelToken")
_MODULES = {"tiffgetter", "providers", "core", "utils", "config", "coordinate_loader", "satellite_processor"}


def _sources(provider: Any) -> list[Any]:
    sources = list(provider.list_sources())
    if not sources:
        raise ValueError("数据源为空")
    for info in sources:
        for field in _SOURCE_FIELDS:
            if not hasattr(info, field):
                raise ValueError(f"数据源缺少 {field}")
        if not isinstance(info.name, str) or not info.name.strip():
            raise ValueError("数据源名称无效")
    return sources


def _fetcher(module: str) -> Any:
    # core.fetch changes global warning filters at import time.
    with warnings.catch_warnings():
        fetcher = import_module(module).ImageFetcher
    if not callable(fetcher) or not callable(getattr(fetcher, "fetch_all", None)):
        raise ImportError(f"{module}.ImageFetcher 或 fetch_all 不可用")
    return fetcher


def _load(legacy: bool) -> BasemapBackend:
    if legacy:
        fetcher = _fetcher("satellite_processor")
        return BasemapBackend(_sources(import_module("providers.registry")), legacy_fetcher=fetcher)
    api = import_module("tiffgetter")
    for name in _API:
        if not callable(getattr(api, name, None)):
            raise ImportError(f"tiffgetter.{name} 不可用")
    client = api.Client()
    if not callable(getattr(client, "fetch", None)):
        raise ImportError("Client.fetch 不可用")
    sources = _sources(client)
    # Client.list_sources() only probes the registry. The download engine is lazy.
    _fetcher("core.fetch")
    return BasemapBackend(sources, api=api, client=client)


def load_backend(home: Path, check: Callable[[BasemapBackend, Path | None], None] | None = None) -> BasemapBackend:
    """Only keep a candidate on the import path after validation and optional collection."""
    home = home.resolve()
    candidates: list[tuple[str, Path | None, bool]] = [("安装包", None, False)]
    if (home / "python" / "tiffgetter").is_dir():
        candidates.append(("新版源码", home / "python", False))
    if (home / "satellite_processor.py").is_file() and (home / "providers" / "registry.py").is_file():
        candidates.append(("旧版源码", home, True))
    elif getattr(sys, "frozen", False):
        candidates.append(("内置旧版", None, True))

    errors = []
    for label, directory, legacy in candidates:
        previous = sys.modules.copy()
        old_path = sys.path.copy()
        # A previously imported namesake (including its submodules) can mask local source.
        if directory:
            local = {name for name in _MODULES if (directory / name).is_dir() or (directory / f"{name}.py").is_file()}
            for name in previous:
                if name.partition(".")[0] in local:
                    sys.modules.pop(name, None)
            sys.path[:] = [str(directory), *(p for p in old_path if p != str(directory))]
        try:
            backend = _load(legacy)
            if check:
                check(backend, directory)
            return backend
        except Exception as error:
            errors.append(f"{label}：{error}")
            sys.path[:] = old_path
            # Do not clear unrelated libraries loaded while probing a candidate.
            for name, module in sys.modules.copy().items():
                if name in previous:
                    continue
                origin = getattr(module, "__file__", None)
                if name.partition(".")[0] in _MODULES or (directory and isinstance(origin, str) and Path(origin).is_relative_to(directory)):
                    sys.modules.pop(name, None)
            for name, module in previous.items():
                if name.partition(".")[0] in _MODULES:
                    sys.modules[name] = module
    raise ImportError("未找到可用的 TiffGetter。" + "；".join(errors))
