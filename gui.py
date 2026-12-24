#!/usr/bin/env python3
"""Modern desktop interface for the OSM building footprint downloader."""

from __future__ import annotations

import ctypes
import hashlib
import logging
import math
import os
import queue
import re
import subprocess
import sys
import threading
import time
from calendar import monthrange
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

import tkinter as tk
from tkinter import filedialog, messagebox

import customtkinter as ctk

from basemap_backend import BasemapBackend, load_backend

from desktop import Layout, PAPER, PAPER_LIGHT, PAPER_DISABLED, INK, MUTED, RULE, RULE_STRONG, OCHRE, ERROR, HOVER
from download_buildings import load_polygon_wkt, protect_study_area
from task_model import Plan, Progress, preferences, parse_box
from map_view import extract_building_rings, preview, shape_key
from dataclasses import replace

if sys.platform == "win32":
    ctypes.windll.shcore.SetProcessDpiAwareness(2)


def _project_dir() -> Path:
    """确定相对路径与默认输出的基准目录：macOS .app 落在用户文档目录，其余打包落在可执行文件目录。"""
    if not getattr(sys, "frozen", False):
        return APP_DIR
    executable = Path(sys.executable).resolve()
    if (
        executable.parent.name == "MacOS"
        and executable.parent.parent.name == "Contents"
        and executable.parent.parent.parent.suffix == ".app"
    ):
        return Path.home() / "Documents" / "OSM-Building-Downloader"
    return executable.parent


APP_DIR = Path(__file__).resolve().parent
PROJECT_DIR = _project_dir()
DOWNLOADER = APP_DIR / "download_buildings.py"
TIFFGETTER_HOME = Path(os.environ.get("TIFFGETTER_HOME", str(PROJECT_DIR.parent / "TiffGetter")))
BASEMAP_INSTALL = '请运行 pip install -e ".[gui,gpkg,basemap]"，详见 README。'
OUTPUT_FORMATS = ("GeoJSON (.geojson)", "Shapefile (.shp)", "GeoPackage (.gpkg)")

MOSS = OCHRE
HOVER_SOFT = PAPER_DISABLED
OCHRE_DARK = HOVER
FONT_SCALE = 1
UI_FAMILY, MONO_FAMILY = {"darwin": ("PingFang SC", "Menlo"), "win32": ("Microsoft YaHei UI", "Consolas")}.get(
    sys.platform, ("Noto Sans CJK SC", "DejaVu Sans Mono")
)


def _draw_aoi_preview(canvas, bbox):
    canvas.delete("all")
    if bbox:
        s, w, n, e = bbox
        canvas.create_text(
            8, 10, anchor="w", text=f"{(e - w) * 111320 * math.cos(math.radians((s + n) / 2)):.0f} × {(n - s) * 111320:.0f} m"
        )
        canvas.create_text(8, 35, anchor="w", text=f"{s}–{n}°N · {w}–{e}°E")


PRESET_TABS = (
    ("最新", "最新数据"),
    ("自定义", "自定义日期时间"),
    ("1 天", "1 天前"),
    ("7 天", "7 天前"),
    ("30 天", "30 天前"),
    ("90 天", "90 天前"),
    ("1 年", "1 年前"),
)
BASEMAP_DEFAULT_SOURCE = "wayback"
BASEMAP_DEFAULT_ZOOM = "18"
BASEMAP_DEFAULT_OUTPUT = "data/basemap"


def _scaled(size: int) -> int:
    """按统一比例放大字号，供 Canvas 原生字体与控件尺寸使用。"""
    return max(7, round(size * FONT_SCALE))


def bbox_center_and_radius(bbox: tuple[float, float, float, float]) -> tuple[float, float, int]:
    """把研究区范围换算为 TiffGetter 需要的中心点与米制缓冲半径。"""
    south, west, north, east = bbox
    center_lat = (south + north) / 2
    center_lon = (west + east) / 2
    half_latitude = (north - south) / 2 * 111320.0
    half_longitude = (east - west) / 2 * 111320.0 * max(math.cos(math.radians(center_lat)), 1e-6)
    radius = max(50, int(math.ceil(math.hypot(half_longitude, half_latitude))))
    return center_lat, center_lon, radius


def load_tiffgetter() -> BasemapBackend:
    return load_backend(TIFFGETTER_HOME)


def basemap_run_directory(base_dir: Path, source: str, center_lat: float, center_lon: float, radius: int, zoom: int) -> Path:
    """Keep full float precision and distinguish names that collide on Windows."""
    label = re.sub(r"[^A-Za-z0-9_-]", "_", source)[:24]
    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()[:24]
    lat, lon = float(center_lat) or 0.0, float(center_lon) or 0.0
    return base_dir / f"map_{label}_{digest}_{lat!r}_{lon!r}_r{radius}_z{zoom}"


@dataclass
class BasemapSummary:
    status: str
    counts: Counter[str]

    @property
    def text(self) -> str:
        label = {"success": "完成", "partial": "部分完成", "cancelled": "已取消", "failed": "失败"}[self.status]
        c = self.counts
        if self.status == "cancelled" and not c:
            return "底图任务已取消（尚无结果）"
        return (
            f"底图{label} · 新增成功 {c['success']} · 已有 {c['existing']} · 去重跳过 {c['duplicate']}"
            f" · 失败 {c['failed']} · 取消 {c['cancelled']}"
        )


def diagnostic_summary(values):
    labels = {
        "invalid_geometry": "无效几何",
        "incomplete_relation": "不完整关系",
        "non_polygon": "非面要素",
        "duplicate_member_way": "重复成员线",
        "unsupported_element": "不支持的元素",
        "filtered_elements": "按类型过滤",
    }
    return "丢弃与过滤统计  " + " · ".join(f"{labels.get(k, k)} {v}" for k, v in values.items())


def basemap_summary(result: Any) -> BasemapSummary:
    """Normalize FetchResult and legacy per-release dictionaries without counting events."""
    overall = getattr(result, "status", None)
    counts: Counter[str] = Counter()
    for item in result if isinstance(result, list) else result.items:
        if isinstance(item, dict):
            status, failure = item.get("status"), item.get("failure_kind")
        else:
            status, failure = item.status, getattr(item, "failure_kind", None)
        if status == "failed" and getattr(failure, "value", failure) == "cancelled":
            status = "cancelled"
        counts[status if status in {"success", "existing", "duplicate", "cancelled"} else "failed"] += 1
    usable = counts["success"] + counts["existing"] + counts["duplicate"]
    if overall == "cancelled" or (counts["cancelled"] and not usable and not counts["failed"]):
        status = "cancelled"
    elif overall in ("failed", "partial"):
        status = overall
    elif not usable:
        status = "failed"
    elif counts["failed"] or counts["cancelled"]:
        status = "partial"
    else:
        status = "success"
    return BasemapSummary(status, counts)


class QueueLogHandler(logging.Handler):
    """把 TiffGetter 的 logging 记录转发到界面事件队列。"""

    def __init__(self, events: queue.Queue[tuple[str, Any]]) -> None:
        super().__init__()
        self.events = events

    def emit(self, record: logging.LogRecord) -> None:
        """把一条日志记录格式化后放入事件队列。"""
        self.events.put(("log", f"[底图] {self.format(record)}"))


def open_directory(path: Path) -> Path:
    """在系统文件管理器中打开目标目录（若传入文件路径则打开其父目录）。"""
    target = path if path.is_dir() else path.parent
    if not target.is_dir():
        raise FileNotFoundError(f"目录尚未创建：{target}")
    if sys.platform == "win32":
        os.startfile(str(target))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(target)])
    else:
        subprocess.Popen(["xdg-open", str(target)])
    return target


def snapshot_to_iso(day: date, hour: str, minute: str, second: str) -> str:
    """Return a validated UTC timestamp from structured date/time controls."""
    try:
        value = datetime(day.year, day.month, day.day, int(hour), int(minute), int(second), tzinfo=timezone.utc)
    except ValueError as error:
        raise ValueError("历史快照时间无效。") from error
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def snapshot_text_to_iso(date_text: str, time_text: str) -> str:
    """Convert the date-picker values into the UTC format accepted by Overpass."""
    try:
        selected_date = datetime.strptime(date_text.strip(), "%Y-%m-%d").date()
        hour, minute, second = time_text.strip().split(":")
    except ValueError as error:
        raise ValueError("请按 YYYY-MM-DD 和 HH:MM:SS 格式填写历史快照。") from error
    return snapshot_to_iso(selected_date, hour, minute, second)


def output_extension(output_format: str) -> str:
    """返回所选输出格式对应的文件扩展名。"""
    if output_format == "Shapefile (.shp)":
        return ".shp"
    if output_format == "GeoPackage (.gpkg)":
        return ".gpkg"
    return ".geojson"


def tile_size_to_meters(tile_size: str, latitude: float) -> tuple[float, float]:
    """Estimate a degree-square tile's north/south and east/west size in metres."""
    try:
        degrees = float(tile_size)
    except ValueError as error:
        raise ValueError("网格大小必须是数字。") from error
    if not math.isfinite(degrees) or degrees < 0:
        raise ValueError("网格大小不能小于 0。")
    latitude_radians = math.radians(latitude)
    metres_per_degree_latitude = 111132.92 - 559.82 * math.cos(2 * latitude_radians) + 1.175 * math.cos(4 * latitude_radians)
    metres_per_degree_longitude = 111412.84 * math.cos(latitude_radians) - 93.5 * math.cos(3 * latitude_radians)
    return degrees * metres_per_degree_latitude, degrees * metres_per_degree_longitude


def validate_download_inputs(
    source_mode: str,
    bbox: Sequence[str] | str,
    shp_path: str,
    output_path: str,
    tile_size: str,
    retries: str,
    save_raw: str = "",
    polygon_wkt: str = "",
) -> None:
    """Validate GUI values early so users do not wait for a failed subprocess."""
    if source_mode == "bbox":
        values = bbox.replace(",", " ").split() if isinstance(bbox, str) else [value.strip() for value in bbox]
        if len(values) != 4 or not all(values):
            raise ValueError("请完整填写南、西、北、东四个范围值。")
        try:
            south, west, north, east = (float(value) for value in values)
        except (TypeError, ValueError) as error:
            raise ValueError("范围坐标必须是有效数字。") from error
        if not (-90 <= south < north <= 90 and -180 <= west < east <= 180):
            raise ValueError("范围无效：需满足南 < 北、 西 < 东；纬度范围为 -90 到 90，经度范围为 -180 到 180。")
    elif source_mode == "polygon":
        if not polygon_wkt.strip():
            raise ValueError("请先在右侧地图绘制一个闭合的多边形研究区。")
        load_polygon_wkt(polygon_wkt)
    else:
        path = PROJECT_DIR / shp_path.strip()
        if not path.is_file():
            raise ValueError("请选择存在的研究区 SHP 文件。")
        if path.suffix.lower() != ".shp":
            raise ValueError("研究区文件必须是 .shp 格式。")

    if not output_path.strip():
        raise ValueError("请选择一个输出位置。")
    destination = PROJECT_DIR / output_path.strip()
    if source_mode == "shp":
        protect_study_area(path, destination, PROJECT_DIR / save_raw.strip() if save_raw.strip() else None)
    if destination.suffix.lower() not in {".geojson", ".json", ".shp", ".gpkg"} or destination.is_dir():
        raise ValueError("输出文件必须为 .geojson、.json、.shp 或 .gpkg 格式。")
    try:
        tile = float(tile_size.strip() or "0")
        retry_count = int(retries.strip() or "2")
    except ValueError as error:
        raise ValueError("网格大小必须是数字，重试次数必须是整数。") from error
    if not math.isfinite(tile):
        raise ValueError("网格大小必须是有限数字。")
    if tile < 0:
        raise ValueError("网格大小不能小于 0（0 表示不分块）。")
    if retry_count < 0:
        raise ValueError("重试次数不能小于 0。")


def downloader_command_prefix() -> list[str]:
    """返回启动下载程序的命令前缀：打包运行时使用同目录的 CLI 可执行文件。"""
    if getattr(sys, "frozen", False):
        executable = Path(sys.executable)
        cli_name = (
            "osm-buildings-cli.exe" if sys.platform == "win32" or executable.suffix.lower() == ".exe" else "osm-buildings-cli"
        )
        return [str(executable.with_name(cli_name))]
    return [sys.executable, str(DOWNLOADER)]


def build_command(
    source_mode: str,
    bbox: Sequence[str] | str,
    shp_path: str,
    output_path: str,
    snapshot_date: str,
    tile_size: str,
    retries: str,
    building_values: str = "",
    endpoints: str = "",
    polygon_wkt: str = "",
) -> list[str]:
    """Build a safe subprocess command from validated GUI field values."""
    command = downloader_command_prefix()
    if source_mode == "shp":
        if not shp_path.strip():
            raise ValueError("请选择研究区 SHP 文件。")
        command.extend(["--shp", shp_path.strip()])
    elif source_mode == "polygon":
        if not polygon_wkt.strip():
            raise ValueError("请先在地图上绘制多边形研究区。")
        command.extend(["--polygon", polygon_wkt.strip()])
    else:
        values = bbox.replace(",", " ").split() if isinstance(bbox, str) else [value.strip() for value in bbox]
        if len(values) != 4 or not all(values):
            raise ValueError("请完整填写南、西、北、东四个范围值。")
        command.extend(["--bbox", *values])
    if not output_path.strip():
        raise ValueError("请选择输出文件。")
    command.extend(["--output", output_path.strip()])
    if snapshot_date:
        command.extend(["--date", snapshot_date])
    command.extend(["--tile-size", tile_size.strip() or "0", "--retries", retries.strip() or "2"])
    if building_values.strip():
        command.extend(["--building-values", building_values.strip()])
    for endpoint in endpoints.split(","):
        value = endpoint.strip()
        if value:
            command.extend(["--endpoint", value])
    return command


class DownloaderApp(Layout, ctk.CTkFrame):
    install_hint = BASEMAP_INSTALL
    presets = PRESET_TABS
    formats = OUTPUT_FORMATS

    def __init__(self, master: ctk.CTk) -> None:
        super().__init__(master, fg_color=PAPER, corner_radius=0)
        self.master = master
        now = datetime.now(timezone.utc)
        self.source_mode = tk.StringVar(value="bbox")
        self.coordinates = {
            name: tk.StringVar(value=value)
            for name, value in (("南", "30.742"), ("西", "120.480"), ("北", "30.750"), ("东", "120.490"))
        }
        self.shp_path = tk.StringVar()
        self.output_path = tk.StringVar(value="data/buildings.geojson")
        self.output_format = tk.StringVar(value=OUTPUT_FORMATS[0])
        self._applying_preset = False
        self.snapshot_preset = tk.StringVar(value="最新数据")
        self.snapshot_date_text = tk.StringVar(value=now.strftime("%Y-%m-%d"))
        self.snapshot_time_text = tk.StringVar(value="00:00:00")
        self.calendar_month = date(now.year, now.month, 1)
        self.tile_size = tk.StringVar(value="0.05")
        self.retries = tk.StringVar(value="2")
        self.building_values = tk.StringVar()
        self.endpoints = tk.StringVar()
        self.basemap_source = tk.StringVar(value=BASEMAP_DEFAULT_SOURCE)
        self.basemap_zoom = tk.StringVar(value=BASEMAP_DEFAULT_ZOOM)
        self.basemap_date_start = tk.StringVar()
        self.basemap_date_end = tk.StringVar()
        self.basemap_output = tk.StringVar(value=BASEMAP_DEFAULT_OUTPUT)
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.running = False
        self.cancel_requested = False
        self.process: subprocess.Popen[str] | None = None
        self._basemap_cancel: Any = None
        self._last_basemap_dir: Path | None = None
        self.task_states: dict[str, Any] = {}
        self._pages: dict[str, ctk.CTkFrame] = {}
        self._active_page = "buildings"
        self._basemap_infos: dict[str, Any] = {}
        self._basemap_backend: BasemapBackend | None = None
        self._preview_job: str | None = None
        self.kind = "buildings"
        self.tracker = Progress()
        self.shape_id = self.shape_data = self.result_path = None
        self.shape_error = ""
        self._shape_gen = 0
        self.polygon_wkt = tk.StringVar()
        self.polygon_data: tuple[tuple[float, float, float, float], list[Any]] | None = None
        self._building_preview_gen = 0
        self._building_preview_active = 0
        self._building_preview_task_id: int | None = None
        self._building_preview_key: Any = None
        for name, value in dict(
            max_tiles="2000", jobs="1", timeout="120", deadline="0", shp_crs="", cache_dir="", refresh_cache="0", save_raw=""
        ).items():
            setattr(self, name, tk.StringVar(value=value))
        self._shp_binding = self.shp_path.get().strip()
        self.shp_path.trace_add("write", self._shp_changed)
        self._build()
        if hasattr(self, "estimate"):
            self.after(1500, self._watch_shape)
            for variable in (
                *self.coordinates.values(),
                self.shp_path,
                self.shp_crs,
                self.polygon_wkt,
                self.tile_size,
                self.max_tiles,
                self.building_values,
                self.endpoints,
                self.cache_dir,
                self.refresh_cache,
                self.basemap_date_start,
                self.basemap_date_end,
                self.snapshot_date_text,
                self.snapshot_time_text,
                self.snapshot_preset,
            ):
                variable.trace_add("write", self._schedule_preview)
        else:
            self.shp_path.trace_add("write", self._schedule_preview)
        self.snapshot_date_text.trace_add("write", self._snapshot_edited)
        self.snapshot_time_text.trace_add("write", self._snapshot_edited)
        self._update_source_state()
        self._update_snapshot_state()
        self._update_basemap_summary()
        self.after(100, self._handle_events)

    def _ui_font(self, size: int, weight: str = "normal") -> ctk.CTkFont:
        """返回放大后的中文界面字体。"""
        return ctk.CTkFont(family=UI_FAMILY, size=_scaled(size), weight=weight)

    def _mono_font(self, size: int, weight: str = "normal") -> ctk.CTkFont:
        """返回放大后用于坐标与日志的等宽字体。"""
        return ctk.CTkFont(family=MONO_FAMILY, size=_scaled(size), weight=weight)

    def _style_entry(self, entry: Any, enabled: bool) -> None:
        """统一更新输入框的可编辑状态与视觉区分样式。"""
        entry.configure(
            state="normal" if enabled else "disabled",
            fg_color=PAPER_LIGHT if enabled else PAPER_DISABLED,
            text_color=INK if enabled else MUTED,
            border_color=RULE_STRONG if enabled else RULE,
        )

    def _center_dialog(self, dialog: ctk.CTkToplevel, width: int, height: int) -> None:
        """把子弹窗居中显示在主窗口之上，避免落在屏幕角落。"""
        try:
            self.master.update_idletasks()
            parent_x = int(self.master.winfo_rootx())
            parent_y = int(self.master.winfo_rooty())
            parent_w = int(self.master.winfo_width())
            parent_h = int(self.master.winfo_height())
            screen_w = int(self.master.winfo_screenwidth())
            screen_h = int(self.master.winfo_screenheight())
            left = max(16, min(screen_w - width - 16, parent_x + (parent_w - width) // 2))
            top = max(24, min(screen_h - height - 48, parent_y + (parent_h - height) // 2))
            dialog.geometry(f"{width}x{height}+{left}+{top}")
        except (TypeError, ValueError, tk.TclError):
            dialog.geometry(f"{width}x{height}")

    def _build_basemap_page(self) -> None:
        """构建底图页：左侧下载参数，右侧覆盖信息。"""
        self._basemap_error: str | None = None
        try:
            self._basemap_backend = load_tiffgetter()
            self._basemap_infos = {info.name: info for info in self._basemap_backend.sources}
            if self.basemap_source.get() not in self._basemap_infos:
                self.basemap_source.set(next(iter(self._basemap_infos)))
        except Exception as error:
            self._basemap_backend = None
            self._basemap_infos = {}
            self._basemap_error = f"{BASEMAP_INSTALL}\n{error}"

        page = self._pages["basemap"]
        self._build_basemap_form(page)
        self._build_basemap_info(page)

    def _choose_basemap_output(self) -> None:
        if self.running:
            return
        """选择底图输出目录。"""
        initial = PROJECT_DIR if PROJECT_DIR.is_dir() else Path.home()
        selected = filedialog.askdirectory(title="选择底图输出目录", initialdir=str(initial))
        if selected:
            self.basemap_output.set(selected)

    def _basemap_bbox(self) -> tuple[float, float, float, float] | None:
        """返回底图使用的研究区范围；SHP/多边形模式读取几何外包边界。"""
        mode = self.source_mode.get()
        if mode == "bbox":
            return self._current_bbox()
        if mode == "polygon":
            if self.polygon_data is not None:
                return self.polygon_data[0]
            text = self.polygon_wkt.get().strip()
            if not text:
                return None
            try:
                west, south, east, north = load_polygon_wkt(text).bounds
                return south, west, north, east
            except ValueError:
                return None
        path_text = self.shp_path.get().strip()

        if hasattr(self, "estimate"):
            if not self.shp_path.get().strip():
                return None
            try:
                return self.shape_data[0] if self.shape_data and self.shape_id == self._area_key() else None
            except (ValueError, OSError):
                return None
        if not path_text:
            return None
        path = PROJECT_DIR / path_text
        import download_buildings

        try:
            if path.suffix.lower() != ".shp" or not path.is_file():
                return None
            geometry = download_buildings.load_study_area(path, self.shp_crs.get().strip() or None)
        except (OSError, ValueError, RuntimeError, download_buildings.shapefile.ShapefileException):
            return None
        west, south, east, north = geometry.bounds
        return south, west, north, east

    def _update_basemap_summary(self, *_args: object) -> None:
        """更新底图页的中心点、覆盖半径与数据源能力。"""
        if not hasattr(self, "basemap_center_label"):
            return
        bbox = self._basemap_bbox()
        if bbox is None:
            self.basemap_center_label.configure(text="等待有效范围")
            self.basemap_radius_label.configure(text="—", text_color=INK)
        else:
            center_lat, center_lon, radius = bbox_center_and_radius(bbox)
            self.basemap_center_label.configure(text=f"{center_lat:.5f} , {center_lon:.5f}")
            if radius > 5000:
                self.basemap_radius_label.configure(text=f"约 {radius:,} 米（超出 5,000 米上限）", text_color=ERROR)
            else:
                self.basemap_radius_label.configure(text=f"约 {radius:,} 米", text_color=INK)
        info = self._basemap_infos.get(self.basemap_source.get())
        if info is None:
            return
        if hasattr(self, "basemap_date_start_entry"):
            self._style_entry(self.basemap_date_start_entry, bool(info.supports_history))
        if hasattr(self, "basemap_date_end_entry"):
            self._style_entry(self.basemap_date_end_entry, bool(info.supports_history))

        history = "支持历史版本" if info.supports_history else "仅当前影像"
        self.basemap_source_info.configure(
            text=f"{info.display_name} · {history} · zoom {info.min_zoom}–{info.max_zoom} · {info.attribution}"
        )
        note = info.usage_note
        if info.experimental and not note:
            note = "实验性数据源，接口可能随时失效。"
        self.basemap_source_note.configure(text=note)
        self.basemap_date_hint.configure(
            text="日期范围仅对支持历史版本的数据源生效；留空表示不限制日期。"
            if info.supports_history
            else "当前数据源不支持历史版本，日期输入会被忽略，仅下载当前影像。"
        )

    @property
    def _building_preview_busy(self) -> bool:
        return self._building_preview_active > 0

    def _start_basemap_download(self) -> None:
        """校验底图参数并在后台线程中调用 TiffGetter。"""
        if self.running:
            return
        if self._building_preview_active > 0:
            self._write_log("建筑预览查询尚未结束，请稍候完成后再下载底图。")
            messagebox.showinfo("请稍候", "建筑预览查询尚未结束，请稍候完成后再开始下载。", parent=self.master)
            return
        if self._basemap_error:
            self.basemap_status.configure(text=f"底图未配置：{BASEMAP_INSTALL}", text_color=ERROR)
            messagebox.showerror("底图未配置", self._basemap_error, parent=self.master)
            return
        bbox = self._basemap_bbox()
        if bbox is None:
            messagebox.showerror("无法下载底图", "请先填写有效范围或选择 SHP 研究区。", parent=self.master)
            return
        try:
            zoom = int(self.basemap_zoom.get().strip())
        except ValueError:
            messagebox.showerror("无法下载底图", "缩放级别必须是整数。", parent=self.master)
            return
        info = self._basemap_infos.get(self.basemap_source.get())
        minimum, maximum = (info.min_zoom, info.max_zoom) if info else (1, 20)
        if not minimum <= zoom <= maximum:
            messagebox.showerror("无法下载底图", f"缩放级别必须是 {minimum} 到 {maximum} 的整数。", parent=self.master)
            return
        try:
            date_range = self._dates()
        except ValueError as error:
            messagebox.showerror("无法下载底图", str(error), parent=self.master)
            return
        self.kind = "basemap"
        output_dir = PROJECT_DIR / (self.basemap_output.get().strip() or BASEMAP_DEFAULT_OUTPUT)
        center_lat, center_lon, radius = bbox_center_and_radius(bbox)
        if radius > 5000:
            messagebox.showerror(
                "无法下载底图",
                f"当前研究区覆盖半径约 {radius:,} 米，超过底图单次下载上限 5,000 米，请缩小研究区范围",
                parent=self.master,
            )
            return
        if radius < 50:
            messagebox.showerror("无法下载底图", "底图覆盖半径不能小于 50 米。", parent=self.master)
            return
        self._basemap_cancel = (
            self._basemap_backend.api.CancelToken()
            if (self._basemap_backend and self._basemap_backend.api is not None)
            else None
        )
        self.set_running(True)
        self.download_button.configure(state="disabled")
        self.basemap_button.configure(state="disabled")
        if hasattr(self, "basemap_cancel_button"):
            self.basemap_cancel_button.configure(state="normal" if self._basemap_cancel is not None else "disabled")
        self.basemap_status.configure(text="底图下载中…", text_color=OCHRE)
        self.basemap_progress.configure(mode="indeterminate")
        self.basemap_progress.start()
        self._write_log(
            f"开始下载底图：{self.basemap_source.get()} · zoom {zoom} · 中心 ({center_lat:.5f}, {center_lon:.5f}) · 半径 {radius} 米"
        )
        try:
            threading.Thread(
                target=self._run_basemap,
                args=(self.basemap_source.get(), center_lat, center_lon, radius, zoom, date_range, output_dir),
                daemon=True,
            ).start()
        except Exception as error:
            self.events.put(("log", f"[底图] 无法启动：{error}"))
            self.events.put(("basemap_finished", (BasemapSummary("failed", Counter()), None)))

    def _cancel_basemap_download(self) -> None:
        """通过 CancelToken 取消正在执行的现代底图下载任务。"""
        if not self.running or self._basemap_cancel is None:
            return
        cancel_fn = getattr(self._basemap_cancel, "cancel", None)
        if callable(cancel_fn):
            cancel_fn()
        if hasattr(self, "basemap_cancel_button"):
            self.basemap_cancel_button.configure(state="disabled")
        self.basemap_status.configure(text="正在取消底图下载…", text_color=MUTED)
        self._write_log("[底图] 正在请求取消下载…")

    def _basemap_event(self, event: Any) -> None:
        """后台回调只写队列，由主线程更新界面。"""
        item = event.item
        if event.type == "log":
            message = f"{item.get('level', '')} {item.get('message', '')}".strip()
        elif event.type == "date_result":
            message = f"{item.get('date', '')} {item.get('status', '')} {item.get('detail') or ''}".strip()
        else:
            message = f"{event.type} {item}"
        self.events.put(("log", f"[底图] {message}"))

    def _fetch_legacy(self, fetcher_class: Any, source: str, **kwargs: Any) -> list[dict[str, Any]]:
        handler = QueueLogHandler(self.events)
        handler.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
        root = logging.getLogger()
        previous_level = root.level
        root.addHandler(handler)
        try:
            root.setLevel(logging.INFO)
            return fetcher_class(source=source).fetch_all(**kwargs, emit_events=False)
        finally:
            root.removeHandler(handler)
            root.setLevel(previous_level)
            handler.close()

    def _run_basemap(
        self,
        source: str,
        center_lat: float,
        center_lon: float,
        radius: int,
        zoom: int,
        date_range: tuple[str, str] | None,
        output_dir: Path,
    ) -> None:
        """按返回条目统计一次，事件仅用于实时日志。"""
        summary = BasemapSummary("failed", Counter())
        run_dir = None
        try:
            run_dir = basemap_run_directory(output_dir, source, center_lat, center_lon, radius, zoom)
            backend = self._basemap_backend or load_tiffgetter()
            api = backend.api
            if api is None:
                result = self._fetch_legacy(
                    backend.legacy_fetcher,
                    source,
                    lat=center_lat,
                    lon=center_lon,
                    zoom=zoom,
                    output_dir=str(run_dir),
                    buffer_size=radius,
                    date_range=date_range,
                )
            else:
                start, end = date_range or (None, None)
                request = api.FetchRequest(
                    source=source,
                    points=[api.Point(id="aoi", name="AOI", lat=center_lat, lon=center_lon)],
                    options=api.FetchOptions(zoom=zoom, buffer_radius_m=radius, date_start=start, date_end=end),
                    output=api.OutputOptions(root=str(run_dir)),
                )
                cancel_token = self._basemap_cancel if self._basemap_cancel is not None else api.CancelToken()
                result = backend.client.fetch(request, on_event=self._basemap_event, cancel=cancel_token)
                self.events.put(("log", f"[底图] {result.status} · 退出码 {result.exit_code}"))
            summary = basemap_summary(result)
        except Exception as error:
            self.events.put(("log", f"[底图] 下载失败：{error}"))
        finally:
            self.events.put(("basemap_finished", (summary, run_dir)))

    def launch(self):
        if self._active_page == "buildings":
            self._start_download()
        else:
            self._start_basemap_download()

    def cancel(self):
        if self.kind == "basemap":
            self._cancel_basemap_download()
        else:
            self._cancel_download()

    def open_result(self):
        if self.result_path:
            try:
                open_directory(self.result_path)
            except OSError as e:
                self._write_log(str(e))
        elif self._active_page == "basemap":
            self._open_basemap_directory()
        else:
            self._open_output_directory()

    def _shp_changed(self, *_):
        path = self.shp_path.get().strip()
        if path == self._shp_binding or self.running:
            return
        self._shp_binding = path
        self._shape_gen += 1
        self.shape_id = self.shape_data = None
        self.shape_error = ""
        self.shp_crs.set("")
        if self.source_mode.get() == "shp" and hasattr(self, "estimate"):
            self.preview_canvas.area(None)
            self.estimate.configure(text="正在更新研究区…", text_color=MUTED)
            self._update_basemap_summary()

    def _area_key(self):
        path = PROJECT_DIR / self.shp_path.get().strip()
        if path.suffix.lower() != ".shp":
            raise ValueError("研究区文件必须是 .shp 格式。")
        return shape_key(path, self.shp_crs.get().strip())

    def _load_shape(self, key, gen=None):
        try:
            if not key[1] and key[2][3] is None and key[0].is_file():
                raise ValueError("缺少 .prj 文件，请在 --shp-crs 指定原始坐标系，例如 EPSG:4326。")
            result = preview(key)
        except Exception as exc:
            result = str(exc).strip() or type(exc).__name__
        self.events.put(("shape", (self._shape_gen if gen is None else gen, key, result)))

    def _watch_shape(self):
        if not self.running and self.source_mode.get() == "shp" and self.shp_path.get().strip().lower().endswith(".shp"):
            try:
                if self._area_key() != self.shape_id:
                    self._schedule_preview()
            except (ValueError, OSError):
                self._schedule_preview()
        self.after(1500, self._watch_shape)

    def _plan(self, command=False):
        values = [var.get() for var in self.coordinates.values()]
        mode = self.source_mode.get()
        if mode == "shp":
            bounds = self._basemap_bbox()
            if not bounds:
                raise ValueError(
                    self.shape_error if not self.shape_data and self.shape_error else "请等待有效的 SHP 研究区。"
                )
        elif mode == "polygon":
            bounds = self._basemap_bbox()
            if not bounds:
                raise ValueError("请在右侧地图点击绘制一个闭合的多边形研究区。")
        else:
            bounds = parse_box(values)
        try:
            plan = Plan(PROJECT_DIR, bounds, float(self.tile_size.get().strip() or 0), int(self.max_tiles.get()))
        except ValueError:
            raise ValueError("请输入有效的网格大小与分块上限。") from None
        plan.check()
        if not command:
            return plan
        args = (mode, values, self.shp_path.get(), self.output_path.get())
        validate_download_inputs(
            *args, self.tile_size.get(), self.retries.get(), self.save_raw.get(), self.polygon_wkt.get()
        )
        argv = build_command(
            *args,
            self._snapshot_value(),
            self.tile_size.get(),
            self.retries.get(),
            self.building_values.get(),
            self.endpoints.get(),
            self.polygon_wkt.get(),
        )
        for name, minimum, maximum in [("jobs", 1, 8), ("timeout", 1, None), ("deadline", 0, None), ("max_tiles", 1, None)]:
            v = getattr(self, name).get().strip()
            if not v.isdecimal() or int(v) < minimum or (maximum and int(v) > maximum):
                raise ValueError(f"{name} 需要 1–8 的整数" if maximum else f"{name} 须为不小于 {minimum} 的整数")
            argv.extend(["--" + name.replace("_", "-"), v])
        for name in ("cache_dir", "save_raw", "shp_crs"):
            v = getattr(self, name).get().strip()
            if v and (name != "shp_crs" or mode == "shp"):
                argv.extend(["--" + name.replace("_", "-"), v])
        if self.cache_dir.get().strip() and self.refresh_cache.get() == "1":
            argv.append("--refresh-cache")
        return replace(plan, argv=tuple(argv), destination=plan.cwd / args[3].strip())

    def copy_cli(self):
        try:
            cmd = self._plan(True).shell()
        except (OSError, ValueError) as e:
            self._write_log(str(e))
            return
        self.master.clipboard_clear()
        self.master.clipboard_append(cmd)
        self._write_log("已复制建筑 CLI 命令" + ("（PowerShell）" if os.name == "nt" else ""))

    def _preview_signature(self):
        mode = self.source_mode.get()
        shp_identity: Any = self.shp_path.get().strip()
        if mode == "shp" and shp_identity:
            try:
                shp_identity = self._area_key()
            except (ValueError, OSError):
                pass
        return (
            mode,
            self._basemap_bbox(),
            shp_identity,
            self.shp_crs.get().strip(),
            self.polygon_wkt.get().strip(),
            self.snapshot_preset.get(),
            self.snapshot_date_text.get().strip(),
            self.snapshot_time_text.get().strip(),
            tuple(v.strip() for v in self.building_values.get().split(",") if v.strip()),
            tuple(v.strip() for v in self.endpoints.get().split(",") if v.strip()),
            self.tile_size.get().strip(),
            self.max_tiles.get().strip(),
            self.cache_dir.get().strip(),
            self.refresh_cache.get().strip(),
        )

    def _clear_building_preview_silent(self):
        self._building_preview_gen += 1
        self._building_preview_key = None
        if hasattr(self, "preview_canvas") and hasattr(self.preview_canvas, "set_buildings"):
            self.preview_canvas.set_buildings((), "")
        if hasattr(self, "preview_buildings_btn") and not self.running:
            if self._building_preview_active > 0:
                self.preview_buildings_btn.configure(state="disabled", text="查询中…")
            else:
                self.preview_buildings_btn.configure(state="normal", text="预览建筑")
        if hasattr(self, "clear_buildings_btn"):
            self.clear_buildings_btn.configure(state="disabled")

    def clear_building_preview(self):
        self._clear_building_preview_silent()
        self._write_log("已清除底图建筑轮廓预览。")

    def preview_buildings(self):
        """按需向 Overpass 拉取当前研究区的建筑矢量并叠加在底图上预览。"""
        if self.running or self._building_preview_active > 0:
            return
        try:
            plan = self._plan()
            tiles_count = math.prod(plan.grid)
            if tiles_count > 4:
                raise ValueError(f"当前研究区预计 {tiles_count} 块，建筑预览上限为 4 块，请缩小范围后再预览（正式下载不受限）。")
            south, west, north, east = plan.bounds
            if (north - south) > 0.12 + 1e-12 or (east - west) > 0.12 + 1e-12:
                raise ValueError("当前研究区跨度超过 0.12°，超出建筑预览安全范围，请缩小范围后再预览（正式下载不受限）。")
            snapshot_date = self._snapshot_value() or None
            mode = self.source_mode.get()
            clip_args = (
                ("shp", PROJECT_DIR / self.shp_path.get().strip(), self.shp_crs.get().strip() or None)
                if mode == "shp"
                else ("polygon", self.polygon_wkt.get().strip(), None)
                if mode == "polygon"
                else ("bbox", None, None)
            )
            endpoints = tuple(v.strip() for v in self.endpoints.get().split(",") if v.strip())
            building_values = {v.strip() for v in self.building_values.get().split(",") if v.strip()} or None
            cache_text = self.cache_dir.get().strip()
            cache_dir = PROJECT_DIR / cache_text if cache_text else None
            refresh_cache = bool(cache_dir) and self.refresh_cache.get() == "1"
        except (ValueError, OSError) as exc:
            self._write_log(f"无法预览建筑：{exc}")
            if hasattr(self, "estimate"):
                self.estimate.configure(text=str(exc), text_color=ERROR)
            return
        self._building_preview_gen += 1
        gen = self._building_preview_gen
        sig = self._preview_signature()
        self._building_preview_active += 1
        self._building_preview_task_id = gen
        self._building_preview_key = sig
        if hasattr(self, "preview_buildings_btn"):
            self.preview_buildings_btn.configure(state="disabled", text="查询中…")
        if hasattr(self, "preview_canvas") and hasattr(self.preview_canvas, "set_buildings"):
            self.preview_canvas.set_buildings((), "正在查询 OSM 建筑轮廓…")
        self._write_log("正在查询当前研究区 OSM 建筑轮廓用于地图预览…")
        try:
            threading.Thread(
                target=self._run_building_preview,
                args=(
                    gen,
                    sig,
                    list(plan.bounds),
                    plan.tile_size,
                    plan.limit,
                    snapshot_date,
                    clip_args,
                    endpoints,
                    building_values,
                    cache_dir,
                    refresh_cache,
                ),
                daemon=True,
            ).start()
        except Exception as exc:
            msg = str(exc).strip() or type(exc).__name__
            self.events.put(("building_preview", (gen, sig, False, (), 0, 0, msg)))

    def _run_building_preview(
        self, gen, sig, bbox, tile_size, max_tiles, snapshot_date, clip_args, endpoints, building_values, cache_dir, refresh_cache
    ):
        import download_buildings as db

        ok, rings, total, shown, err = False, (), 0, 0, ""
        try:
            kind, arg1, arg2 = clip_args
            if kind == "shp":
                clip_geometry = db.load_study_area(arg1, arg2)
            elif kind == "polygon":
                clip_geometry = db.load_polygon_wkt(arg1)
            else:
                clip_geometry = None
            geojson, _tiles, _raw = db.fetch_and_convert(
                bbox=bbox,
                snapshot_date=snapshot_date,
                clip_geometry=clip_geometry,
                endpoints=endpoints or db.DEFAULT_ENDPOINTS,
                timeout=30,
                retries=1,
                deadline=time.monotonic() + 45,
                tile_size=tile_size,
                max_tiles=max_tiles,
                jobs=min(2, max(1, math.prod(db.tile_grid(bbox, tile_size)))),
                cache_dir=cache_dir,
                refresh_cache=refresh_cache,
                building_values=building_values,
                show_progress=False,
            )
            rings, total, shown = extract_building_rings(geojson)
            ok = True
        except Exception as exc:
            err = str(exc).strip() or type(exc).__name__
        finally:
            self.events.put(("building_preview", (gen, sig, ok, rings, total, shown, err)))

    def _refresh_preview(self):
        if self._preview_job is not None:
            self.after_cancel(self._preview_job)
        self._preview_job = None
        if self.running:
            return
        if not hasattr(self, "estimate"):
            _draw_aoi_preview(self.preview_canvas, self._basemap_bbox())
            return
        if self._building_preview_key is not None and self._preview_signature() != self._building_preview_key:
            self._clear_building_preview_silent()
        try:
            mode = self.source_mode.get()
            if mode == "shp":
                if not self.shp_path.get().strip():
                    raise ValueError("请选择 SHP 文件。")
                key = self._area_key()
                if key != self.shape_id:
                    self._shape_gen += 1
                    gen = self._shape_gen
                    self.shape_id = key
                    self.shape_data = None
                    self.shape_error = "正在读取 SHP…"
                    threading.Thread(target=self._load_shape, args=(key, gen), daemon=True).start()
                if not self.shape_data:
                    raise ValueError(self.shape_error)
                bounds, rings = self.shape_data
            elif mode == "polygon":
                if not self.polygon_data:
                    raise ValueError("请在右侧地图左键逐点绘制多边形，双击或点起点闭合。")
                bounds, rings = self.polygon_data
            else:
                bounds, rings = parse_box([v.get() for v in self.coordinates.values()]), []
        except (ValueError, OSError) as exc:
            self._update_basemap_summary()
            self.preview_canvas.area(None)
            self.estimate.configure(text=str(exc), text_color=ERROR)
            return
        self.preview_canvas.area(bounds, rings)
        self._update_basemap_summary()
        try:
            if self._active_page == "buildings":
                plan = self._plan()
                rows, cols = plan.grid
                text = f"预计 {rows * cols:,} 块    /    上限 {plan.limit:,}      ·      {rows} 行 × {cols} 列      ·      网格 {plan.tile_size:g}°"
                self._snapshot_value()
            else:
                lat, lon, r = bbox_center_and_radius(bounds)
                dy = r / 111320
                dx = dy / max(math.cos(math.radians(lat)), 1e-6)
                text = f"请求中心 {lat:.6f}, {lon:.6f}    ·    半径 {r:,} 米\n外框约  南{lat - dy:.5f}  西{lon - dx:.5f}  北{lat + dy:.5f}  东{lon + dx:.5f}"
                if r > 5000:
                    raise ValueError(text + "\n超过 5,000 米，请缩小研究区后下载影像。")
                try:
                    self._dates()
                except ValueError as e:
                    raise ValueError(text + "\n" + str(e)) from None
            self.estimate.configure(text=text, text_color=INK)
        except ValueError as exc:
            self.estimate.configure(text=str(exc), text_color=ERROR)

    def _dates(self):
        info = self._basemap_infos.get(self.basemap_source.get())
        if info and not info.supports_history:
            return None
        start, end = self.basemap_date_start.get().strip(), self.basemap_date_end.get().strip()
        if not start and not end:
            return None
        if not start or not end:
            raise ValueError("日期范围需要同时填写开始与结束日期。")
        try:
            a, b = [datetime.strptime(v, "%Y-%m-%d").date() for v in (start, end)]
        except ValueError:
            raise ValueError("日期格式应为 YYYY-MM-DD。") from None
        if a > b:
            raise ValueError("开始日期不能晚于结束日期。")
        return a.isoformat(), b.isoformat()

    def _select_source(self, value: str) -> None:
        if self.running:
            return
        """切换研究区输入模式，并同步底图覆盖信息。"""
        if value != "shp":
            self._shape_gen += 1
            self.shape_id = self.shape_data = None
            self.shape_error = ""
        if value != "polygon" and hasattr(self, "preview_canvas"):
            if hasattr(self.preview_canvas, "cancel_draft"):
                self.preview_canvas.cancel_draft()
            if hasattr(self, "map_tools") and hasattr(self.preview_canvas, "mode"):
                if self.preview_canvas.mode.get() == "多边形":
                    self.map_tools.set("浏览")
                    self.preview_canvas.set_mode("浏览")
        self.source_mode.set(value)

        self._update_source_state()
        if value == "polygon" and not self.polygon_data and hasattr(self, "map_tools"):
            self.start_polygon_draw()
        self._schedule_preview()
        self._update_basemap_summary()

    def _select_format(self, value: str) -> None:
        if self.running:
            return
        self.output_format.set(value)
        self._change_output_format(value)

    def _set_tab_active(self, group, key):
        if group == "preset" and hasattr(self, "preset_menu"):
            self.preset_menu.set(key)

    def _select_preset(self, value: str) -> None:
        if self.running:
            return
        self.snapshot_preset.set(value)
        self._set_tab_active("preset", value)

        self._apply_preset(value)

    def _current_bbox(self) -> tuple[float, float, float, float] | None:
        """把四个坐标输入解析为合法的 WGS84 范围，否则返回 None。"""
        try:
            return parse_box([var.get() for var in self.coordinates.values()])
        except ValueError:
            return None

    def _schedule_preview(self, *_args: object) -> None:
        """防抖地安排研究区预览重绘。"""
        if self._preview_job is not None:
            self.after_cancel(self._preview_job)
        self._preview_job = self.after(120, self._refresh_preview)

    def _update_source_state(self) -> None:
        mode = self.source_mode.get()
        is_bbox = mode == "bbox"
        is_shp = mode == "shp"
        for entry in self.coordinate_entries:
            self._style_entry(entry, is_bbox)
        self._style_entry(self.shp_entry, is_shp)
        self.shp_button.configure(state="normal" if is_shp else "disabled")
        if hasattr(self, "box_frame"):
            self.source_selector.set({"bbox": "经纬度", "polygon": "多边形", "shp": "SHP"}.get(mode, "经纬度"))
            for frame in (self.box_frame, self.polygon_frame, self.shape_frame):
                frame.pack_forget()
            {"bbox": self.box_frame, "polygon": self.polygon_frame, "shp": self.shape_frame}.get(mode, self.box_frame).pack(
                fill="x"
            )

    def _apply_preset(self, preset: str) -> None:
        offsets = {"1 天前": 1, "7 天前": 7, "30 天前": 30, "90 天前": 90, "1 年前": 365}
        if preset in offsets:
            target = datetime.now(timezone.utc).date() - timedelta(days=offsets[preset])
            self._applying_preset = True
            try:
                self.snapshot_date_text.set(target.strftime("%Y-%m-%d"))
                self.snapshot_time_text.set("00:00:00")
            finally:
                self._applying_preset = False
        self._update_snapshot_state()

    def _open_date_picker(self) -> None:
        try:
            selected = datetime.strptime(self.snapshot_date_text.get().strip(), "%Y-%m-%d").date()
        except ValueError:
            selected = datetime.now(timezone.utc).date()
        self.calendar_month = date(selected.year, selected.month, 1)
        dialog = ctk.CTkToplevel(self.master)
        dialog.title("选择日期")
        self._center_dialog(dialog, 400, 410)
        dialog.resizable(False, False)
        dialog.configure(fg_color=PAPER)
        dialog.transient(self.master)
        dialog.grab_set()
        self._render_calendar(dialog)

    def _render_calendar(self, dialog: ctk.CTkToplevel) -> None:
        for child in dialog.winfo_children():
            child.destroy()
        header = ctk.CTkFrame(dialog, fg_color="transparent")
        header.pack(fill="x", padx=16, pady=(16, 10))
        ctk.CTkButton(
            header,
            text="«",
            width=42,
            height=34,
            fg_color=PAPER_LIGHT,
            border_width=1,
            border_color=RULE_STRONG,
            text_color=INK,
            hover_color=HOVER_SOFT,
            corner_radius=4,
            command=lambda: self._move_calendar_year(dialog, -1),
        ).pack(side="left")
        ctk.CTkButton(
            header,
            text="‹",
            width=42,
            height=34,
            fg_color=PAPER_LIGHT,
            border_width=1,
            border_color=RULE_STRONG,
            text_color=INK,
            hover_color=HOVER_SOFT,
            corner_radius=4,
            command=lambda: self._move_calendar_month(dialog, -1),
        ).pack(side="left", padx=(4, 0))
        ctk.CTkLabel(
            header, text=self.calendar_month.strftime("%Y 年 %m 月"), text_color=INK, font=self._ui_font(13, "bold")
        ).pack(side="left", expand=True)
        ctk.CTkButton(
            header,
            text="›",
            width=42,
            height=34,
            fg_color=PAPER_LIGHT,
            border_width=1,
            border_color=RULE_STRONG,
            text_color=INK,
            hover_color=HOVER_SOFT,
            corner_radius=4,
            command=lambda: self._move_calendar_month(dialog, 1),
        ).pack(side="right")
        ctk.CTkButton(
            header,
            text="»",
            width=42,
            height=34,
            fg_color=PAPER_LIGHT,
            border_width=1,
            border_color=RULE_STRONG,
            text_color=INK,
            hover_color=HOVER_SOFT,
            corner_radius=4,
            command=lambda: self._move_calendar_year(dialog, 1),
        ).pack(side="right", padx=(0, 4))
        calendar = ctk.CTkFrame(dialog, fg_color="transparent")
        calendar.pack(fill="both", expand=True, padx=16, pady=(0, 16))
        for column, weekday in enumerate(("一", "二", "三", "四", "五", "六", "日")):
            calendar.columnconfigure(column, weight=1)
            ctk.CTkLabel(calendar, text=weekday, text_color=MUTED, font=self._mono_font(8)).grid(
                row=0, column=column, pady=(0, 4)
            )
        first_weekday, days = monthrange(self.calendar_month.year, self.calendar_month.month)
        for day_number in range(1, days + 1):
            row, column = divmod(first_weekday + day_number - 1, 7)
            selected = (
                self.snapshot_date_text.get().strip()
                == f"{self.calendar_month.year:04d}-{self.calendar_month.month:02d}-{day_number:02d}"
            )
            ctk.CTkButton(
                calendar,
                text=str(day_number),
                width=42,
                height=32,
                corner_radius=4,
                fg_color=OCHRE if selected else PAPER_LIGHT,
                border_width=0 if selected else 1,
                border_color=RULE_STRONG,
                text_color=PAPER_LIGHT if selected else INK,
                hover_color=OCHRE_DARK if selected else HOVER_SOFT,
                font=self._mono_font(9),
                command=lambda value=day_number: self._select_calendar_date(dialog, value),
            ).grid(row=row + 1, column=column, padx=2, pady=2)

    def _move_calendar_month(self, dialog: ctk.CTkToplevel, offset: int) -> None:
        year, month = self.calendar_month.year, self.calendar_month.month + offset
        if month == 0:
            year, month = year - 1, 12
        elif month == 13:
            year, month = year + 1, 1
        self.calendar_month = date(year, month, 1)
        self._render_calendar(dialog)

    def _move_calendar_year(self, dialog: ctk.CTkToplevel, offset: int) -> None:
        self.calendar_month = date(self.calendar_month.year + offset, self.calendar_month.month, 1)
        self._render_calendar(dialog)

    def _select_calendar_date(self, dialog: ctk.CTkToplevel, day_number: int) -> None:
        self.snapshot_date_text.set(f"{self.calendar_month.year:04d}-{self.calendar_month.month:02d}-{day_number:02d}")
        dialog.destroy()

    def _update_snapshot_state(self) -> None:
        enabled = self.snapshot_preset.get() != "最新数据"
        state = "normal" if enabled else "disabled"
        self._style_entry(self.snapshot_date_entry, enabled)
        self._style_entry(self.snapshot_time_entry, enabled)
        if hasattr(self, "time_row"):
            if enabled:
                self.time_row.pack(fill="x", before=self.snapshot_status.master, padx=12, pady=3)
            else:
                self.time_row.pack_forget()
        else:
            self.calendar_button.configure(state=state)
        self._update_snapshot_status()

    def _snapshot_edited(self, *_args: object) -> None:
        if self.running or self._applying_preset:
            return
        if self.snapshot_preset.get() not in ("最新数据", "自定义日期时间"):
            self._select_preset("自定义日期时间")
        else:
            self._update_snapshot_status()

    def _update_snapshot_status(self) -> None:
        if self.snapshot_preset.get() == "最新数据":
            self.snapshot_status.configure(text="UTC · 最新数据")
        else:
            self.snapshot_status.configure(text=f"UTC · {self.snapshot_date_text.get()} {self.snapshot_time_text.get()}")

    def _snapshot_value(self) -> str:
        if self.snapshot_preset.get() == "最新数据":
            return ""
        return snapshot_text_to_iso(self.snapshot_date_text.get(), self.snapshot_time_text.get())

    def _change_output_format(self, output_format: str) -> None:
        path = Path(self.output_path.get() or "buildings.geojson")
        if not path.name:
            path = path / "buildings"
        self.output_path.set(str(path.with_suffix(output_extension(output_format))))

    def _choose_shp(self) -> None:
        if self.running:
            return
        path = filedialog.askopenfilename(title="选择研究区 SHP 文件", filetypes=[("Shapefile", "*.shp")])
        if path:
            self.shp_path.set(path)
            if self.output_path.get().endswith(("buildings.geojson", "buildings.shp", "buildings.gpkg")):
                self.output_path.set(
                    str(Path(path).with_name(f"{Path(path).stem}_buildings{output_extension(self.output_format.get())}"))
                )

    def _choose_output(self) -> None:
        if self.running:
            return
        extension = output_extension(self.output_format.get())
        selected = filedialog.asksaveasfilename(
            title="保存建筑数据",
            defaultextension=extension,
            filetypes=[("GeoJSON", "*.geojson *.json"), ("Shapefile", "*.shp"), ("GeoPackage", "*.gpkg")],
        )
        if selected:
            selected_path = Path(selected)
            self.output_path.set(str(selected_path.with_suffix(extension)))

    def _open_output_directory(self) -> None:
        """在文件管理器中打开建筑输出文件所在目录。"""
        target = PROJECT_DIR / (self.output_path.get().strip() or "data/buildings.geojson")
        try:
            open_directory(target)
        except OSError as error:
            messagebox.showinfo("提示", str(error), parent=self.master)

    def _open_basemap_directory(self) -> None:
        """在文件管理器中打开底图输出目录（优先定位至最近一次下载的子目录）。"""
        preferred = (
            self._last_basemap_dir if (self._last_basemap_dir is not None and self._last_basemap_dir.is_dir()) else None
        )
        target = preferred or (PROJECT_DIR / (self.basemap_output.get().strip() or BASEMAP_DEFAULT_OUTPUT))
        try:
            open_directory(target)
        except OSError as error:
            messagebox.showinfo("提示", str(error), parent=self.master)

    def _write_log(self, text: str) -> None:
        self.log.configure(state="normal")
        if hasattr(self, "latest"):
            line = text.splitlines()[0] if text else ""
            self.latest.configure(text=line if len(line) <= 60 else line[:32] + "…" + line[-26:])
        self.log.insert("end", text.rstrip() + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def _clear_log(self) -> None:
        """清空运行日志并给出简短提示。"""
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        if hasattr(self, "latest"):
            self.latest.configure(text="日志已清空")
        self.log.configure(state="disabled")
        if hasattr(self, "log_feedback_label"):
            self.log_feedback_label.configure(text="已清空")
            self.after(2000, lambda: self.log_feedback_label.configure(text=""))

    def _copy_log(self) -> None:
        """把当前日志复制到系统剪贴板。"""
        content = self.log.get("1.0", "end").strip()
        if not content:
            return
        self.master.clipboard_clear()
        self.master.clipboard_append(content)
        if hasattr(self, "log_feedback_label"):
            self.log_feedback_label.configure(text="已复制")
            self.after(2000, lambda: self.log_feedback_label.configure(text=""))

    def _start_download(self) -> None:
        if self.running:
            return
        if self._building_preview_active > 0:
            self._write_log("建筑预览查询尚未结束，请稍候完成后再开始下载。")
            messagebox.showinfo("请稍候", "建筑预览查询尚未结束，请稍候完成后再开始下载。", parent=self.master)
            return
        try:
            plan = self._plan(True)
            command = [*plan.argv, "--progress-json"]
            self.tracker = Progress(structured=True)
            self.kind = "buildings"
            destination = plan.destination
            assert destination is not None
            plan.cwd.mkdir(parents=True, exist_ok=True)
            destination.parent.mkdir(parents=True, exist_ok=True)
        except (ValueError, OSError) as error:
            messagebox.showerror("无法开始下载", str(error), parent=self.master)
            return
        self.set_running(True)
        self.process = None
        self.execution_dir = plan.cwd
        self.cancel_requested = False
        self.download_button.configure(state="disabled")
        self.basemap_button.configure(state="disabled")
        self.cancel_button.configure(state="normal")
        self.status_label.configure(text="正在下载…", text_color=OCHRE)
        self.progress.configure(mode="indeterminate")
        self.progress.start()
        self._write_log("开始下载…下载期间可点击“取消下载”。")
        try:
            threading.Thread(target=self._run_download, args=(command, destination), daemon=True).start()
        except Exception as error:
            self.events.put(("log", f"下载程序无法启动：{error}"))
            self.events.put(("finished", (1, destination)))

    def _cancel_download(self) -> None:
        if not self.running:
            return
        self.cancel_requested = True
        self.cancel_button.configure(state="disabled")
        self.status_label.configure(text="正在取消…")
        self._write_log("正在请求取消下载…")
        self._terminate_download()

    def _terminate_download(self) -> None:
        if not self.running or not self.cancel_requested:
            return
        process = self.process
        if process is None:
            # Popen is still starting. Keep all cancellation state on the GUI thread.
            self.after(100, self._terminate_download)
            return
        if process.poll() is not None:
            self.cancel_requested = False
            return
        try:
            process.terminate()
        except OSError as error:
            self.cancel_requested = False
            self._write_log(f"无法终止下载进程：{error}")
            if process.poll() is None:
                self.cancel_button.configure(state="normal")
                self.status_label.configure(text="正在下载…", text_color=OCHRE)

    def _run_download(self, command: Sequence[str], destination: Path) -> None:
        """后台运行下载子进程，逐行把输出放入事件队列并报告结束码。"""
        returncode = 1
        try:
            env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
            process = subprocess.Popen(
                command,
                cwd=getattr(self, "execution_dir", PROJECT_DIR),
                env=env,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                bufsize=1,
            )
            self.process = process
            with process:
                try:
                    received_output = False
                    assert process.stdout is not None
                    for line in process.stdout:
                        text = line.rstrip()
                        if text:
                            received_output = True
                        self.events.put(("log", text))
                    if not received_output:
                        self.events.put(("log", "下载程序未输出日志。"))
                    returncode = process.wait()
                except Exception:
                    process.kill()
                    raise
        except Exception as error:
            returncode = 1
            self.events.put(("log", f"下载程序运行失败：{error}"))
        finally:
            self.events.put(("finished", (returncode, destination)))

    def _handle_events(self) -> None:
        try:
            while True:
                event, payload = self.events.get_nowait()
                if event == "building_preview":
                    if len(payload) == 7:
                        gen, sig, ok, rings, total, shown, err = payload
                    else:
                        gen, rings, total, shown, err = payload
                        sig, ok = self._preview_signature(), not bool(err)
                    matched_task = self._building_preview_task_id is None or gen == self._building_preview_task_id
                    if matched_task:
                        self._building_preview_task_id = None
                        self._building_preview_active = max(0, self._building_preview_active - 1)
                    if hasattr(self, "preview_buildings_btn") and not self.running and self._building_preview_active == 0:
                        self.preview_buildings_btn.configure(state="normal", text="预览建筑")
                    if not matched_task or self.running or gen != self._building_preview_gen or sig != self._preview_signature():
                        continue
                    if not ok:
                        if hasattr(self, "preview_canvas") and hasattr(self.preview_canvas, "set_buildings"):
                            self.preview_canvas.set_buildings((), "")
                        if hasattr(self, "clear_buildings_btn"):
                            self.clear_buildings_btn.configure(state="disabled")
                        self._write_log(f"建筑预览失败：{err or '未知错误'}")
                    else:
                        if total == 0:
                            note = "建筑预览：当前研究区暂无 OSM 建筑轮廓"
                        elif shown < total:
                            note = f"建筑预览：显示前 {shown:,} / 共 {total:,} 栋建筑"
                        else:
                            note = f"建筑预览：共 {total:,} 栋建筑"
                        if hasattr(self, "preview_canvas") and hasattr(self.preview_canvas, "set_buildings"):
                            self.preview_canvas.set_buildings(rings, note)
                        if hasattr(self, "clear_buildings_btn"):
                            self.clear_buildings_btn.configure(state="normal")
                        self._write_log(note)
                elif event == "shape":
                    if len(payload) == 3:
                        gen, key, result = payload
                    else:
                        gen, (key, result) = self._shape_gen, payload
                    if (
                        not self.running
                        and gen == self._shape_gen
                        and key == self.shape_id
                        and self.source_mode.get() == "shp"
                        and key[1] == self.shp_crs.get().strip()
                    ):
                        if isinstance(result, str):
                            self.shape_error = result
                        else:
                            self.shape_data = result
                            self._write_log(f"已读取 SHP · {key[0].name} · 查询范围 {result[0]}")
                        self._refresh_preview()
                elif event == "log" and self.running and self.kind == "buildings" and self.tracker.accept(payload):
                    count, total = len(self.tracker.done), self.tracker.total
                    if total and not self.cancel_requested:
                        self.progress.stop()
                        self.progress.configure(mode="determinate")
                        self.progress.set(count / total)
                        self.status_label.configure(text=f"下载分块 {count}/{total}" if count < total else "转换与写出…")
                elif event == "log":
                    if (
                        self.kind == "buildings"
                        and self.tracker.written
                        and self.tracker.written.get("diagnostics")
                        and payload.startswith("丢弃/过滤统计：")
                    ):
                        continue
                    self._write_log(str(payload))
                elif event == "finished":
                    returncode, destination = payload
                    cancelled = self.cancel_requested and self.process is not None and returncode != 0
                    self.cancel_requested = False
                    self.set_running(False)
                    self.process = None
                    self.download_button.configure(state="normal")
                    self.basemap_button.configure(state="normal")
                    self.cancel_button.configure(state="disabled")
                    self.progress.stop()
                    self.progress.configure(mode="determinate")
                    self.progress.set(0)
                    if cancelled:
                        self.status_label.configure(text="已取消", text_color=MUTED)
                        self._write_log("下载已取消。")
                    elif returncode == 0 and self.tracker.structured and not self.tracker.written:
                        self._write_log(f"未收到文件写出确认 · {destination}")
                        self.status_label.configure(text="未确认写出", text_color=ERROR)
                        messagebox.showinfo(
                            "未确认写出", f"进程已退出，但未确认文件写出，请检查：\n{destination}", parent=self.master
                        )
                    elif returncode == 0 and (self.tracker.written is not None or not self.tracker.total):
                        self.result_path = destination
                        self.progress.set(1)
                        data = self.tracker.written
                        status = "下载完成"
                        if data:
                            count = data["features"]
                            status = "空结果 · 0 要素" if count == 0 else f"下载完成 · {count:,} 要素"
                            if data["diagnostics"]:
                                self._write_log(diagnostic_summary(data["diagnostics"]))
                        self._write_log(f"{status} · {destination}")
                        self.status_label.configure(text=status, text_color=MOSS)
                        messagebox.showinfo("下载完成", f"建筑数据已保存至：\n{destination}", parent=self.master)
                    else:
                        self._write_log(f"下载失败 · 退出码 {returncode} · 未确认输出 {destination}")
                        self.status_label.configure(text="下载失败", text_color=ERROR)
                        messagebox.showerror("下载失败", "请查看运行日志，并检查网络、范围和参数。", parent=self.master)
                elif event == "basemap_finished":
                    result, run_dir = payload
                    status = result.status
                    self.set_running(False)
                    self._basemap_cancel = None
                    if run_dir is not None:
                        self._last_basemap_dir = self.result_path = run_dir
                        self._write_log(str(run_dir))
                    self.download_button.configure(state="normal")
                    self.basemap_button.configure(state="normal")
                    if hasattr(self, "basemap_cancel_button"):
                        self.basemap_cancel_button.configure(state="disabled")
                    self.basemap_progress.stop()
                    self.basemap_progress.configure(mode="determinate")
                    self.basemap_progress.set(0)
                    summary = result.text
                    color = {"success": MOSS, "partial": OCHRE, "cancelled": MUTED}.get(status, ERROR)
                    self.basemap_status.configure(text=summary, text_color=color)
                    self._write_log(summary)
                    if status == "failed":
                        messagebox.showerror(
                            "底图下载失败", f"{summary}\n请查看运行日志，并检查数据源、层级与日期范围。", parent=self.master
                        )
                    else:
                        title = {"success": "完成", "partial": "部分完成", "cancelled": "已取消"}[status]
                        messagebox.showinfo(f"底图下载{title}", f"{summary}\n输出目录：\n{run_dir}", parent=self.master)
        except queue.Empty:
            pass
        self.after(100, self._handle_events)


def main() -> None:
    """创建主窗口并启动事件循环。"""
    ctk.set_appearance_mode(preferences())
    root = ctk.CTk(fg_color=PAPER)
    DownloaderApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
