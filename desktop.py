"""Widget layout for the shared AOI workspace."""

from dataclasses import dataclass
from pathlib import Path
import tkinter as tk
from tkinter import messagebox
from typing import TYPE_CHECKING, Any
import customtkinter as c
from task_model import save_theme, parse_box
from map_view import DEFAULT_SOURCE, Image, Map, PREVIEW_SOURCES

PAPER = ("#edf1f6", "#11161e")
PAPER_LIGHT = ("#ffffff", "#1c2430")
PAPER_DISABLED = ("#edf1f6", "#252f3e")
INK = ("#182334", "#edf3ff")
MUTED = ("#55667c", "#a8bbd3")
RULE = ("#dce4ee", "#354151")
RULE_STRONG = ("#cbd6e3", "#46576e")
OCHRE = ("#2059cb", "#75acff")
ERROR = ("#be3348", "#ff8593")
BLUE = "#245fdb"
HOVER = "#174fbf"


@dataclass
class TaskFooter:
    status: str = "就绪"
    color: tuple = INK
    progress: float = 0
    summary: str = ""
    result: Path | None = None
    log: str = ""


class Layout:
    if TYPE_CHECKING:
        _active_page: str
        result_path: Path | None
        polygon_data: tuple[tuple[float, float, float, float], list[Any]] | None

        def __getattr__(self, name: str) -> Any: ...

    def row(self, parent, pad=4):
        bar = c.CTkFrame(parent, fg_color="transparent", height=1)
        bar.pack(fill="x", padx=12, pady=pad)
        return bar

    def label(self, bar, text="", bold=False, wrap=0):
        w = c.CTkLabel(
            bar,
            text=text,
            text_color=INK if bold else MUTED,
            font=self._ui_font(14 if bold else 13, "bold" if bold else "normal"),
            anchor="w",
            justify="left",
            wraplength=wrap,
            height=22,
        )
        w.pack(side="left", padx=3)
        return w

    def btn(self, bar, text, cmd, width=64, primary=False):
        w = c.CTkButton(
            bar,
            text=text,
            command=cmd,
            font=self._ui_font(13, "bold"),
            width=width,
            height=32,
            fg_color=BLUE if primary else PAPER_DISABLED,
            text_color="white" if primary else INK,
            hover_color=HOVER if primary else RULE,
        )
        w.pack(side="left", padx=3)
        return w

    def entry(self, bar, var, width=105, mono=False):
        w = c.CTkEntry(
            bar,
            textvariable=var,
            width=width,
            height=31,
            font=self._mono_font(13) if mono else self._ui_font(13),
            fg_color=PAPER_LIGHT,
            text_color=INK,
            border_width=1,
            border_color=RULE_STRONG,
        )
        w.pack(side="left", padx=3, expand=True, fill="x")
        return w

    def menu(self, bar, var, values, cmd, width=156):
        w = c.CTkOptionMenu(
            bar,
            values=values,
            variable=var,
            command=cmd,
            width=width,
            dynamic_resizing=False,
            font=self._ui_font(13),
            fg_color=PAPER_DISABLED,
            text_color=INK,
            button_color=RULE,
            button_hover_color=RULE_STRONG,
        )
        w.pack(side="left", padx=3)
        return w

    def segment(self, bar, values, cmd, current):
        w = c.CTkSegmentedButton(
            bar,
            values=values,
            command=cmd,
            font=self._ui_font(14, "bold"),
            height=34,
            selected_color=("#c8ddff", BLUE),
            selected_hover_color=("#b2cdff", HOVER),
            unselected_color=PAPER_DISABLED,
            unselected_hover_color=RULE,
            fg_color=PAPER_DISABLED,
            text_color=INK,
        )
        w.pack(side="left", fill="x", expand=True, padx=3)
        w.set(current)
        return w

    def path_field(self, parent, var, cmd, title="浏览"):
        container = c.CTkFrame(parent, fg_color="transparent")
        container.pack(fill="x")
        bar = self.row(container)
        w = self.entry(bar, var)
        button = self.btn(bar, title, cmd, 84 if title != "浏览" else 64)
        if var is self.shp_path:
            self.shp_button = button
        note = c.CTkLabel(
            container, textvariable=var, wraplength=315, justify="left", text_color=MUTED, font=self._ui_font(12)
        )

        def update(*_):
            if len(var.get().encode("utf-8")) > 24:
                note.pack(fill="x", padx=14)
            else:
                note.pack_forget()

        var.trace_add("write", update)
        update()
        return w

    def _build(self):
        self.master.title("OSM 建筑下载器")
        self.master.geometry("1280x720")
        self.master.minsize(940, 570)
        self.pack(fill="both", expand=True)
        self.columnconfigure(1, weight=1)
        self.rowconfigure(1, weight=1)
        head = c.CTkFrame(self, fg_color=PAPER_LIGHT, corner_radius=0)
        head.grid(row=0, column=0, columnspan=2, sticky="ew")
        bar = self.row(head, 10)
        c.CTkLabel(bar, text="OSM  建筑下载器", font=self._ui_font(20, "bold"), text_color=INK).pack(side="left", padx=6)
        self.label(bar, "   /   WGS84    EPSG:4326")
        self.theme = c.CTkButton(
            bar,
            width=94,
            font=self._ui_font(13),
            command=self.toggle_theme,
            fg_color=PAPER_DISABLED,
            text_color=INK,
            hover_color=RULE,
        )
        self.theme.pack(side="right", padx=4)
        self.theme_text()
        side = c.CTkScrollableFrame(self, width=350, fg_color=PAPER_LIGHT, corner_radius=12)
        side.grid(row=1, column=0, padx=12, pady=12, sticky="ns")
        self.sidebar = side
        pane = c.CTkFrame(self, fg_color=PAPER_LIGHT, corner_radius=12)
        pane.grid(row=1, column=1, padx=(0, 12), pady=12, sticky="nsew")
        self.footer()
        self.preview_canvas = Map(pane, self.set_box, self._write_log, self.set_polygon)
        m = self.preview_canvas
        bar = self.row(pane, 10)
        self.map_tools = self.segment(bar, ["浏览", "矩形", "多边形"], self.select_map_tool, "浏览")
        self.btn(bar, "−", lambda: m.zoom(-1), 30)
        self.btn(bar, "+", lambda: m.zoom(1), 30)
        self.btn(bar, "居中", m.fit, 48)
        c.CTkCheckBox(
            bar,
            text="在线底图",
            variable=m.online,
            command=m.draw,
            width=82,
            font=self._ui_font(13),
            checkbox_width=18,
            checkbox_height=18,
            fg_color=BLUE,
            state="normal" if Image else "disabled",
        ).pack(side="left", padx=(6, 4))
        label_to_key = {spec.label: key for key, spec in PREVIEW_SOURCES.items()}
        m.source_label = tk.StringVar(value=PREVIEW_SOURCES[DEFAULT_SOURCE].label)
        self.preview_source_menu = self.menu(
            bar,
            m.source_label,
            list(label_to_key),
            lambda label: m.set_source(label_to_key[label]),
            122,
        )
        self.preview_source_menu.configure(state="normal" if Image else "disabled")
        bottom_bar = self.row(pane, 8)
        self.estimate = self.label(bottom_bar, "", True, 360)
        self.clear_buildings_btn = self.btn(bottom_bar, "清除", self.clear_building_preview, 54)
        self.clear_buildings_btn.pack_configure(side="right")
        self.clear_buildings_btn.configure(state="disabled")
        self.preview_buildings_btn = self.btn(bottom_bar, "预览建筑", self.preview_buildings, 86)
        self.preview_buildings_btn.pack_configure(side="right")
        bottom_bar.pack_configure(side="bottom")
        m.pack(fill="both", expand=True, padx=12)
        bar = self.row(side, 9)
        self.label(bar, "研究区", True)
        self.source_selector = self.segment(
            bar,
            ["经纬度", "多边形", "SHP"],
            lambda v: self._select_source({"经纬度": "bbox", "多边形": "polygon", "SHP": "shp"}[v]),
            "经纬度",
        )
        self.range_frame = c.CTkFrame(side, fg_color="transparent")
        self.range_frame.pack(fill="x")
        self.box_frame = c.CTkFrame(self.range_frame, fg_color="transparent")
        self.polygon_frame = c.CTkFrame(self.range_frame, fg_color="transparent")
        self.shape_frame = c.CTkFrame(self.range_frame, fg_color="transparent")
        self.coordinate_entries = []
        for pair in ("南西", "北东"):
            bar = self.row(self.box_frame, 3)
            for name in pair:
                self.label(bar, name)
                self.coordinate_entries.append(self.entry(bar, self.coordinates[name], 116, True))
        bar = self.row(self.box_frame)
        self.btn(bar, "粘贴范围", self.paste, 82)
        self.label(bar, "WGS84  ·  南、西、北、东")
        bar = self.row(self.polygon_frame, 3)
        self.btn(bar, "开始绘制", self.start_polygon_draw, 88)
        self.btn(bar, "撤销一点", lambda: self.preview_canvas.undo_vertex(), 82)
        self.btn(bar, "清除", self.clear_polygon, 60)
        self.polygon_status = self.label(
            self.row(self.polygon_frame, 2),
            "在右侧地图左键逐点点击，双击或点起点闭合。",
            wrap=310,
        )
        self.label(self.row(self.polygon_frame, 1), "右键撤销/拖动平移 · Esc 取消绘制 · 下载按多边形裁剪。", wrap=310)
        self.shp_entry = self.path_field(self.shape_frame, self.shp_path, self._choose_shp, "导入 SHP")
        self.label(self.row(self.shape_frame), "实线为外环，短虚线为孔洞，灰虚线为查询外框。", wrap=310)
        bar = self.row(self.shape_frame)
        self.label(bar, "--shp-crs")
        self.entry(bar, self.shp_crs)
        self.task_selector = self.segment(self.row(side, 10), ["建筑轮廓", "影像底图"], self.switch, "建筑轮廓")
        for key in ("buildings", "basemap"):
            self._pages[key] = c.CTkFrame(side, fg_color="transparent")
        page = self._pages["buildings"]
        page.pack(fill="x")
        bar = self.row(page)
        self.label(bar, "快照  ·  UTC", True)
        self.preset_menu = self.menu(bar, self.snapshot_preset, [v for _, v in self.presets], self._select_preset, 186)
        self.time_row = self.row(page)
        self.snapshot_date_entry = self.entry(self.time_row, self.snapshot_date_text, 130, True)
        self.snapshot_time_entry = self.entry(self.time_row, self.snapshot_time_text, 108, True)
        self.snapshot_status = self.label(self.row(page, 1), "YYYY-MM-DD   HH:MM:SS")
        bar = self.row(page, 6)
        self.label(bar, "输出文件", True)
        self.menu(bar, self.output_format, list(self.formats), self._select_format, 200)
        self.output_entry = self.path_field(page, self.output_path, self._choose_output)
        bar = self.row(page, 9)
        self.fold = self.btn(bar, "＋ 高级选项", self.toggle_options, 112)
        self.btn(bar, "复制建筑 CLI 命令", self.copy_cli, 174)
        self.options = c.CTkFrame(page, fg_color="transparent")
        for key, title in [
            ("tile_size", "网格大小（度）"),
            ("max_tiles", "分块上限"),
            ("jobs", "并发数  1–8"),
            ("timeout", "请求超时（秒）"),
            ("deadline", "总时限（秒）"),
            ("retries", "重试次数"),
            ("building_values", "建筑类型（逗号分隔）"),
            ("endpoints", "端点（逗号分隔）"),
            ("save_raw", "原始 JSON 路径"),
            ("cache_dir", "缓存目录"),
        ]:
            bar = self.row(self.options, 3)
            self.label(bar, title).configure(width=145)
            self.entry(bar, getattr(self, key))
        self.refresh = c.CTkCheckBox(
            self.row(self.options),
            text="忽略已有缓存并刷新",
            variable=self.refresh_cache,
            onvalue="1",
            offvalue="0",
            font=self._ui_font(13),
        )
        self.refresh.pack(side="left")
        self.cache_dir.trace_add("write", self.cache_changed)
        self.cache_changed()
        self.btn(self.row(self.options, 10), "清除偏好设置", lambda: self.toggle_theme(True), 150)
        self._build_basemap_page()
        self._schedule_preview()

    def cache_changed(self, *_):
        if self.running:
            return
        enabled = bool(self.cache_dir.get().strip())
        if not enabled:
            self.refresh_cache.set("0")
        self.refresh.configure(state="normal" if enabled else "disabled")

    def toggle_options(self):
        if self.options.winfo_manager():
            self.options.pack_forget()
            self.fold.configure(text="＋ 高级选项")
        else:
            self.options.pack(fill="x")
            self.fold.configure(text="− 高级选项")

    def theme_text(self):
        self.theme.configure(text="深色模式" if c.get_appearance_mode() == "Light" else "浅色模式")

    def toggle_theme(self, reset=False):
        theme = "Light" if reset or c.get_appearance_mode() == "Dark" else "Dark"
        c.set_appearance_mode(theme)
        self.theme_text()
        self.preview_canvas.draw()
        try:
            save_theme(None if reset else theme)
        except OSError as exc:
            self._write_log(str(exc))

    def paste(self):
        if self.running:
            return
        try:
            self.set_box(parse_box(self.master.clipboard_get()))
        except (tk.TclError, ValueError) as exc:
            self._write_log(str(exc))

    def select_map_tool(self, tool):
        if self.running:
            return
        self.preview_canvas.set_mode(tool)
        if tool == "多边形":
            self.latest.configure(text="多边形模式：左键逐点点击，右键撤销或拖拽平移，双击/点起点闭合，Esc 取消。")
        elif tool == "矩形":
            self.latest.configure(text="矩形模式：左键直接拖拽框选，滚轮缩放。")
        else:
            self.latest.configure(text="左键直接平移地图 · Shift+左键或右键拖拽可随时框选矩形 · 滚轮缩放。")

    def start_polygon_draw(self):
        if self.running:
            return
        self.preview_canvas.cancel_draft()
        if hasattr(self, "map_tools"):
            self.map_tools.set("多边形")
        self.select_map_tool("多边形")

    def set_polygon(self, wkt, bounds, rings):
        if self.running:
            return
        self.polygon_wkt.set(wkt)
        self.polygon_data = (bounds, rings)
        self._select_source("polygon")
        if hasattr(self, "map_tools"):
            self.map_tools.set("浏览")
            self.preview_canvas.set_mode("浏览")
        count = max(0, len(rings[0][1]) - 1) if rings else 0
        if hasattr(self, "polygon_status"):
            s, w, n, e = bounds
            self.polygon_status.configure(text=f"已绘制 {count} 边形 · {s:.4f}–{n:.4f}°N, {w:.4f}–{e:.4f}°E")
        self._write_log(f"已绘制多边形研究区（{count} 个顶点）· 查询外框 {bounds}")
        self._clear_building_preview_silent()

    def clear_polygon(self):
        if self.running:
            return
        self.polygon_wkt.set("")
        self.polygon_data = None
        if hasattr(self, "preview_canvas"):
            self.preview_canvas.cancel_draft()
        if hasattr(self, "polygon_status"):
            self.polygon_status.configure(text="在右侧地图左键逐点点击，双击或点起点闭合。")
        self._clear_building_preview_silent()
        self._schedule_preview()
        self._update_basemap_summary()

    def set_box(self, values):
        if self.running:
            return
        if self.source_mode.get() in ("shp", "polygon"):
            kind = "SHP" if self.source_mode.get() == "shp" else "自定义多边形"
            if not messagebox.askyesno(
                "切换为矩形研究区？", f"框选后将改用矩形范围，不再用 {kind} 裁剪。是否切换？", parent=self.master
            ):
                return
            self._select_source("bbox")
        for var, value in zip(self.coordinates.values(), values):
            var.set(str(value))

    def switch(self, name):
        if self.running:
            self.task_selector.set("建筑轮廓" if self._active_page == "buildings" else "影像底图")
            return
        target = "buildings" if name == "建筑轮廓" else "basemap"
        if target == self._active_page:
            return
        self.task_states[self._active_page] = TaskFooter(
            self.status_label.cget("text"),
            self.status_label.cget("text_color"),
            self.progress.get(),
            self.latest.cget("text"),
            self.result_path,
            self.log.get("1.0", "end-1c"),
        )
        self.task_selector.set(name)
        self._pages[self._active_page].pack_forget()
        self._active_page = target
        self._pages[target].pack(fill="x")
        state = self.task_states.get(target, TaskFooter(summary="请选择影像来源和下载层级。"))
        unavailable = target == "basemap" and bool(self._basemap_error)
        if unavailable:
            state.status = "影像下载不可用"
            state.color = MUTED
            state.summary = "请安装或配置 TiffGetter 后重启应用。建筑轮廓下载仍可使用。"
            if not state.log:
                state.log = "影像底图 · TiffGetter 未配置，当前仅可预览范围。\n" + self.install_hint + "\n"
        self.download_button.configure(
            state="disabled" if unavailable else "normal",
            text="仅预览范围" if unavailable else "开始下载",
            fg_color=PAPER_DISABLED if unavailable else BLUE,
            text_color_disabled=MUTED if unavailable else "#c8ddff",
        )
        self.status_label.configure(text=state.status, text_color=state.color)
        self.progress.set(state.progress)
        self.latest.configure(text=state.summary)
        self.result_path = state.result
        self.log_feedback_label.configure(text="")
        self.log_title.configure(text=name + " · 日志与结果")
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.insert("end", state.log)
        self.log.see("end")
        self.log.configure(state="disabled")
        self._refresh_preview()

    def _parameter_controls(self, parent):
        for child in parent.winfo_children():
            if isinstance(child, (c.CTkOptionMenu, c.CTkEntry, c.CTkButton, c.CTkCheckBox, c.CTkSegmentedButton)):
                yield child
            elif isinstance(child, c.CTkFrame):
                yield from self._parameter_controls(child)

    def set_running(self, running):
        if running and hasattr(self, "sidebar"):
            self._refresh_preview()
        self.running = running
        if hasattr(self, "task_selector"):
            self.task_selector.configure(state="disabled" if running else "normal")
        if running:
            self._frozen = []
            # Prevent deferred widget callbacks from changing the running task's values.
            variables = [*self.coordinates.values(), *(v for v in vars(self).values() if isinstance(v, tk.Variable))]
            for var in variables:

                def restore(*_, v=var, value=var.get()):
                    if v.get() != value:
                        v.set(value)
                        # Tcl may already have painted a textvariable change. Resync after its trace unwinds.
                        if hasattr(self, "sidebar"):
                            self.after_idle(lambda: v.set(v.get()))

                token = var.trace_add("write", restore)
                self._frozen.append((var, token))
        else:
            for var, token in getattr(self, "_frozen", ()):
                var.trace_remove("write", token)
            self._frozen = []
        if not hasattr(self, "sidebar"):
            return
        if running:
            self._locked = []
            for control in self._parameter_controls(self.sidebar):
                state = "normal" if isinstance(control, c.CTkSegmentedButton) else control.cget("state")
                self._locked.append((control, state))
                control.configure(state="disabled")
            self._previous_tool = self.preview_canvas.mode.get()
            self.preview_canvas.cancel_draft()
            self.preview_canvas.mode.set("浏览")
            self.map_tools.set("浏览")
        else:
            for control, state in self._locked:
                control.configure(state=state)
            self.preview_canvas.mode.set(self._previous_tool)
            self.map_tools.set(self._previous_tool)
            self._schedule_preview()
        self.map_tools.configure(state="disabled" if running else "normal")
        if hasattr(self, "preview_buildings_btn"):
            if running or self._building_preview_active > 0:
                self.preview_buildings_btn.configure(state="disabled")
            else:
                self.preview_buildings_btn.configure(state="normal", text="预览建筑")
        self.preview_canvas.locked = running
        self.preview_canvas.delete("drag")
        self.download_button.configure(
            text=("底图下载中…" if self.kind == "basemap" else "下载中…") if running else "开始下载",
            fg_color=PAPER_DISABLED if running else BLUE,
            text_color_disabled=MUTED,
        )
        cancellable = running and (self.kind == "buildings" or self._basemap_cancel is not None)
        self.cancel_button.configure(
            fg_color=BLUE if cancellable else PAPER_DISABLED,
            hover_color=HOVER if cancellable else RULE,
            text_color="white" if cancellable else INK,
        )

    def footer(self):
        foot = c.CTkFrame(self, fg_color=PAPER_LIGHT, corner_radius=0)
        foot.grid(row=2, column=0, columnspan=2, sticky="ew")
        bar = self.row(foot, (10, 3))
        self.basemap_button = self.download_button = self.btn(bar, "开始下载", self.launch, 140, True)
        self.basemap_cancel_button = self.cancel_button = self.btn(bar, "取消下载", self.cancel, 102)
        self.cancel_button.configure(state="disabled")
        self.basemap_progress = self.progress = c.CTkProgressBar(bar, width=100, height=7, progress_color=BLUE)
        self.progress.pack(side="left", fill="x", expand=True, padx=14)
        self.progress.set(0)
        self.basemap_status = self.status_label = self.label(bar, "就绪", True, 246)
        self.btn(bar, "打开目录", self.open_result, 90)
        self.details_button = self.btn(bar, "展开日志", self.toggle_logs, 100)
        self.latest = self.label(
            self.row(foot, (2, 8)), "左键平移地图 · Shift+左键或右键拖拽框选矩形 · 点击「多边形」逐点绘制。"
        )
        self.drawer = c.CTkFrame(foot, fg_color="transparent")
        bar = self.row(self.drawer, 2)
        self.log_title = self.label(bar, "建筑轮廓 · 日志与结果", True)
        self.btn(bar, "复制", self._copy_log)
        self.btn(bar, "清空", self._clear_log)
        self.log_feedback_label = self.label(bar)
        self.log = c.CTkTextbox(
            self.drawer, height=104, font=self._mono_font(12), state="disabled", wrap="char", fg_color=PAPER_DISABLED
        )
        self.log.pack(fill="x", padx=14, pady=6)

    def toggle_logs(self):
        if self.drawer.winfo_manager():
            self.drawer.pack_forget()
            self.details_button.configure(text="展开日志")
        else:
            self.drawer.pack(fill="x")
            self.details_button.configure(text="收起日志")

    def _build_basemap_form(self, page):
        bar = self.row(page)
        self.menu(bar, self.basemap_source, list(self._basemap_infos) or ["wayback"], lambda _: self._schedule_preview(), 130)
        self.label(bar, "层级")
        self.entry(bar, self.basemap_zoom, 56)

        self.label(self.row(page), "开始日期  /  结束日期    YYYY-MM-DD", True)
        bar = self.row(page)
        self.basemap_date_start_entry = self.entry(bar, self.basemap_date_start, 120, True)
        self.basemap_date_end_entry = self.entry(bar, self.basemap_date_end, 120, True)
        self.basemap_date_hint = self.label(
            self.row(page), "未配置 TiffGetter · 仅预览范围" if self._basemap_error else "可留空", wrap=310
        )
        self.label(self.row(page), "影像输出目录", True)
        self.path_field(page, self.basemap_output, self._choose_basemap_output)
        self.basemap_source_info = self.label(self.row(page, 1), wrap=310)
        self.basemap_source_note = self.label(self.row(page, 1), wrap=310)

    def _build_basemap_info(self, page):
        bar = self.row(page)
        self.label(bar, "中心")
        self.basemap_center_label = self.label(bar)
        self.basemap_radius_label = self.label(self.row(page), wrap=310)
