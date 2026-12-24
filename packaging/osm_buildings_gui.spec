# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 配置：把桌面界面打包为 Windows 单文件可执行程序或 macOS .app 应用包。"""

import importlib.util
import os
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

# SPECPATH 是 spec 文件所在目录（packaging），仓库根目录为其上一级
ROOT = Path(SPECPATH).resolve().parent
home = Path(os.environ.get("TIFFGETTER_HOME", ROOT.parent / "TiffGetter")).resolve()
pathex = [str(ROOT)]
# Keep optional image codecs separate from backend discovery.
hiddenimports = []
datas = collect_data_files("customtkinter") + collect_data_files("certifi")

sys.path.insert(0, str(ROOT))
try:
    from basemap_backend import load_backend
finally:
    sys.path.pop(0)


def collect_backend(backend, directory):
    # collect_submodules 的子进程继承 sys.path。全部成功后才提交给 Analysis。
    modules = []
    files = []
    if backend.api is not None:
        if directory and not (directory / "tiffgetter" / "client.py").is_file():
            raise ImportError("缺少 tiffgetter/client.py")
        if importlib.util.find_spec("tiffgetter.client") is None:
            raise ImportError("缺少 tiffgetter.client")
        client_module = importlib.import_module("tiffgetter.client")
        if not callable(getattr(client_module, "Client", None)):
            raise ImportError("tiffgetter.client.Client 不可用")
        modules.extend(collect_submodules("tiffgetter", on_error="raise"))
        if "tiffgetter.client" not in modules:
            raise ImportError("未收集到 tiffgetter.client")
    else:
        modules.append("satellite_processor")
    for package in ("core", "providers", "utils"):
        if importlib.util.find_spec(package) is not None:
            modules.extend(collect_submodules(package, on_error="raise"))
    if backend.api is not None and "core.fetch" not in modules:
        raise ImportError("未收集到 core.fetch")
    if backend.api is None and "providers.registry" not in modules:
        raise ImportError("未收集到 providers.registry")
    for module in ("coordinate_loader", "config"):
        if importlib.util.find_spec(module) is not None:
            modules.append(module)
    if importlib.util.find_spec("rasterio") is not None:
        modules.extend(collect_submodules("rasterio", on_error="raise"))
        files.extend(collect_data_files("rasterio"))
    if directory:
        pathex.append(str(directory))
    hiddenimports.extend(modules)
    datas.extend(files)


try:
    load_backend(home, collect_backend)
except ImportError as error:
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    print(f"Skipping optional basemap backend: {error}".encode(encoding, "replace").decode(encoding))

EXCLUDES = [
    "PyInstaller",
    "mypy",
    "ruff",
    "pytest",
    "_pytest",
    "pip",
    "tkinter.test",
    "lib2to3",
    "pydoc",
    "doctest",
    "matplotlib",
    "scipy",
    "pandas",
]

if sys.platform == "darwin":
    a_cli = Analysis(
        [str(ROOT / "download_buildings.py")],
        pathex=[str(ROOT)],
        binaries=[],
        datas=collect_data_files("certifi"),
        hiddenimports=["certifi"],
        hookspath=[],
        hooksconfig={},
        runtime_hooks=[],
        excludes=EXCLUDES,
        noarchive=False,
    )
    pyz_cli = PYZ(a_cli.pure)

a = Analysis(
    [str(ROOT / "gui.py")],
    pathex=pathex,
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[str(ROOT / "packaging" / "hooks")],
    hooksconfig={},
    runtime_hooks=[],
    excludes=EXCLUDES,
    noarchive=False,
)

pyz = PYZ(a.pure)

if sys.platform == "darwin":
    # Build CLI executable separately (placed into Contents/MacOS/ by build_dmg.sh) so BUNDLE
    # keeps osm-buildings-gui as CFBundleExecutable and does NOT set LSBackgroundOnly=true.
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="osm-buildings-gui",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=False,
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
    )
    exe_cli = EXE(
        pyz_cli,
        a_cli.scripts,
        [],
        exclude_binaries=True,
        name="osm-buildings-cli",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=True,
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.datas,
        a_cli.binaries,
        a_cli.datas,
        strip=False,
        upx=False,
        upx_exclude=[],
        name="osm-buildings-gui",
    )
    app = BUNDLE(
        coll,
        name="OSM Building Downloader.app",
        icon=None,
        bundle_identifier="io.github.rs-zlk.osm-building-downloader",
        info_plist={
            "CFBundleDisplayName": "OSM 建筑轮廓下载器",
            "CFBundleShortVersionString": "2.1.0",
            "CFBundleVersion": "2.1.0",
            "NSHighResolutionCapable": True,
        },
    )
else:
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        [],
        name="osm-buildings-gui",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        upx_exclude=[],
        runtime_tmpdir=None,
        console=False,
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
    )
