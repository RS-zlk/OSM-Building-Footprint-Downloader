import logging
import os
import runpy
import sys
import tempfile
import unittest
from contextlib import ExitStack
from datetime import date
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest import mock

import gui
import download_buildings
from test_download_buildings import write_invalid_study_area
from gui import DOWNLOADER, build_command, downloader_command_prefix, output_extension, snapshot_text_to_iso, snapshot_to_iso, tile_size_to_meters, validate_download_inputs


SOURCES = """
from types import SimpleNamespace
def list_sources():
    return [SimpleNamespace(name='local', display_name='test', supports_history=True, min_zoom=1,
                            max_zoom=20, attribution='test', usage_note='', experimental=False)]
"""
FETCHER = """
class ImageFetcher:
    def __init__(self, source):
        raise RuntimeError("offline")
    def fetch_all(self, **kwargs): pass
"""
MODERN = SOURCES + """
class Client:
    list_sources = staticmethod(list_sources)
    def fetch(self, *args, **kwargs): pass
Point = FetchOptions = FetchRequest = OutputOptions = CancelToken = object
"""


class GuiInteractionTests(unittest.TestCase):
    def setUp(self):
        # Use real Tcl variables and traces without creating a display or windows.
        interpreter = gui.tk.Tcl()
        string_var = gui.tk.StringVar
        with mock.patch.object(gui.ctk.CTkFrame, "__init__", return_value=None), mock.patch.object(gui.DownloaderApp, "_build"), \
                mock.patch.object(gui.tk, "StringVar", side_effect=lambda **kw: string_var(master=interpreter, **kw)), \
                mock.patch.object(gui.DownloaderApp, "_update_source_state"), mock.patch.object(gui.DownloaderApp, "_update_snapshot_state"), \
                mock.patch.object(gui.DownloaderApp, "after"):
            self.app = gui.DownloaderApp(mock.Mock())
        for name in ("shp_entry", "shp_button", "preview_canvas", "snapshot_status", "snapshot_date_entry", "snapshot_time_entry", "calendar_button",
                     "download_button", "basemap_button", "cancel_button", "status_label", "progress", "basemap_status", "basemap_progress", "_write_log", "after", "after_cancel"):
            setattr(self.app, name, mock.Mock())
        self.app.coordinate_entries = []
        self.app._basemap_error = ""

    def test_shp_switch_browse_preview_and_gpkg_autoname(self):
        app = self.app
        app._select_source("bbox")
        app.shp_button.configure.assert_called_with(state="disabled")
        app._select_source("shp")
        app.shp_button.configure.assert_called_with(state="normal")
        app.after.assert_called_with(120, app._refresh_preview)
        app.after.reset_mock()
        app.output_path.set("data/buildings.gpkg")
        app.output_format.set(gui.OUTPUT_FORMATS[2])
        with mock.patch.object(gui.filedialog, "askopenfilename", return_value="area.shp"):
            app._choose_shp()
        app.after.assert_called_with(120, app._refresh_preview)
        self.assertEqual(app.output_path.get(), "area_buildings.gpkg")
        with mock.patch.object(app, "_basemap_bbox", return_value=(1, 2, 3, 4)), mock.patch.object(gui, "_draw_aoi_preview") as draw:
            app._refresh_preview()
        draw.assert_called_once_with(app.preview_canvas, (1, 2, 3, 4))

    def test_frozen_directory_and_relative_study_area(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            with mock.patch.object(sys, "frozen", True, create=True), mock.patch.object(sys, "executable", str(base / "gui.exe")):
                frozen = runpy.run_path(gui.__file__)
            self.assertEqual(frozen["PROJECT_DIR"], base)
            self.assertEqual(frozen["DOWNLOADER"], DOWNLOADER)
            (base / "study.shp").touch()
            self.app.source_mode.set("shp")
            self.app.shp_path.set("study.shp")
            with mock.patch.object(gui, "PROJECT_DIR", base), mock.patch.object(download_buildings, "load_study_area") as load:
                validate_download_inputs("shp", "", "study.shp", "out.json", "", "")
                load.return_value.bounds = (1, 2, 3, 4)
                self.assertEqual(self.app._basemap_bbox(), (2, 1, 4, 3))
                load.assert_called_once_with(base / "study.shp", None)

    def test_bad_shp_is_safe_for_preview(self):
        self.app.source_mode.set("shp")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bad.shp"
            path.mkdir()
            self.app.shp_path.set(str(path))
            with mock.patch.object(download_buildings, "load_study_area") as load:
                self.assertIsNone(self.app._basemap_bbox())
                self.app.shp_path.set(__file__)
                self.assertIsNone(self.app._basemap_bbox())
                load.assert_not_called()
            path.rmdir()
            path.write_bytes(b"bad")
            self.app.shp_path.set(str(path))
            self.assertIsNone(self.app._basemap_bbox())
            for error in (ValueError("missing .prj"), OSError(), RuntimeError("bad CRS")):
                with mock.patch.object(download_buildings, "load_study_area", side_effect=error):
                    self.assertIsNone(self.app._basemap_bbox())

    def test_self_intersecting_shp_preview_is_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bowtie.shp"
            write_invalid_study_area(path)
            self.app.source_mode.set("shp")
            self.app.shp_path.set(str(path))
            self.assertIsNone(self.app._basemap_bbox())
            with mock.patch.object(gui, "_draw_aoi_preview") as draw:
                self.app._refresh_preview()
                draw.assert_called_once_with(self.app.preview_canvas, None)

    def test_editing_relative_preset_switches_highlight_to_custom(self):
        app = self.app
        with mock.patch.object(app, "_set_tab_active") as highlight:
            for field in ("date", "time", "calendar"):
                with self.subTest(field=field):
                    app._select_preset("7 天前")
                    self.assertEqual(app.snapshot_preset.get(), "7 天前")
                    highlight.assert_called_with("preset", "7 天前")
                    if field == "date":
                        app.snapshot_date_text.set("2023-01-02")
                    elif field == "time":
                        app.snapshot_time_text.set("02:03:04")
                    else:
                        app.calendar_month = date(2023, 1, 1)
                        app._select_calendar_date(mock.Mock(), 2)
                    self.assertEqual(app.snapshot_preset.get(), "自定义日期时间")
                    highlight.assert_called_with("preset", "自定义日期时间")
                    expected = f"{app.snapshot_date_text.get()}T02:03:04Z" if field == "time" else "2023-01-02T00:00:00Z"
                    self.assertEqual(app._snapshot_value(), expected)

    def test_cancel_failure_uses_real_exit_status(self):
        app = self.app
        for poll, exit_code in ((None, 0), (0, 0), (1, 1)):
            with self.subTest(poll=poll), mock.patch.object(gui.messagebox, "showinfo") as info, mock.patch.object(gui.messagebox, "showerror") as error:
                app.running = True
                process = mock.Mock()
                app.process = process
                process.poll.side_effect = [None, poll]
                process.terminate.side_effect = PermissionError("denied")
                with mock.patch.object(app, "_write_log") as log:
                    app._cancel_download()
                    log.assert_called_with("无法终止下载进程：denied")
                self.assertFalse(app.cancel_requested)
                if poll is None:
                    app.cancel_button.configure.assert_called_with(state="normal")
                    app.status_label.configure.assert_called_with(text="正在下载…", text_color=gui.OCHRE)
                app.events.put(("finished", (exit_code, Path("out"))))
                app._handle_events()
                if exit_code == 0:
                    app.status_label.configure.assert_called_with(text="下载完成", text_color=gui.MOSS)
                    info.assert_called_once()
                else:
                    app.status_label.configure.assert_called_with(text="下载失败", text_color=gui.ERROR)
                    error.assert_called_once()

    def test_pending_cancel_can_be_retried_after_permission_error(self):
        app = self.app
        app.running = True
        app._cancel_download()
        app.after.assert_called_with(100, app._terminate_download)
        process = mock.Mock()
        app.process = process
        process.poll.return_value = None
        process.terminate.side_effect = [PermissionError("denied"), None]
        app._terminate_download()
        self.assertFalse(app.cancel_requested)
        app._cancel_download()
        self.assertEqual(process.terminate.call_count, 2)
        app.events.put(("finished", (-15, Path("out"))))
        app._handle_events()
        app.status_label.configure.assert_called_with(text="已取消", text_color=gui.MUTED)

    def test_custom_snapshot_traces_and_calendar(self):
        app = self.app
        self.assertIn(("自定义", "自定义日期时间"), gui.PRESET_TABS)
        app._select_preset("自定义日期时间")
        app.snapshot_date_text.set(" 2024-02-04 ")
        with mock.patch.object(gui.ctk, "CTkToplevel"), mock.patch.object(app, "_render_calendar"):
            app._open_date_picker()
        self.assertEqual(app.calendar_month, date(2024, 2, 1))
        app._select_calendar_date(mock.Mock(), 29)
        app.snapshot_status.configure.assert_called_with(text="UTC · 2024-02-29 00:00:00")
        app.snapshot_time_text.set("12:34:56")
        app.snapshot_status.configure.assert_called_with(text="UTC · 2024-02-29 12:34:56")

    def test_worker_decodes_real_subprocess_and_closes_pipe(self):
        app = self.app
        app._run_download([sys.executable, "-c", "import sys; sys.stdout.buffer.write('楼'.encode() + bytes([255]))"], Path("out"))
        self.assertEqual(app.events.get_nowait(), ("log", "楼�"))
        self.assertEqual(app.events.get_nowait(), ("finished", (0, Path("out"))))
        assert app.process is not None and app.process.stdout is not None
        self.assertTrue(app.process.stdout.closed)

    def test_worker_encoding_read_exception_and_cancel_race(self):
        app = self.app
        with mock.patch.object(gui.subprocess, "Popen") as launch:
            launch.return_value.stdout.__iter__.side_effect = RuntimeError("read")
            app._run_download(["cli"], Path("out"))
            kwargs = launch.call_args.kwargs
            self.assertEqual(kwargs["cwd"], gui.PROJECT_DIR)
            self.assertEqual((kwargs["encoding"], kwargs["errors"]), ("utf-8", "replace"))
            self.assertEqual(kwargs["env"]["PYTHONIOENCODING"], "utf-8")
            self.assertIn("read", app.events.get_nowait()[1])
            self.assertEqual(app.events.get_nowait(), ("finished", (1, Path("out"))))
            app.running = True
            launch.return_value.poll.side_effect = [None, 0]
            launch.return_value.terminate.side_effect = ProcessLookupError()
            app._cancel_download()
            launch.return_value.terminate.assert_called_once()
            self.assertFalse(app.cancel_requested)

    def build_basemap_page(self):
        self.app._pages["basemap"] = mock.Mock()
        with mock.patch.object(gui.ctk, "CTkFrame"), mock.patch.object(self.app, "_build_basemap_form"), \
                mock.patch.object(self.app, "_build_basemap_info"):
            self.app._build_basemap_page()

    def test_installed_basemap_request_events_and_counts(self):
        app = self.app
        source = SimpleNamespace(name="archive", display_name="Archive", supports_history=True, min_zoom=2, max_zoom=19,
                                 attribution="test", usage_note="", experimental=False)
        client = mock.Mock()
        client.list_sources.return_value = [source]
        api = SimpleNamespace(Client=mock.Mock(return_value=client), CancelToken=object, FetchRequest=SimpleNamespace,
                              Point=SimpleNamespace, FetchOptions=SimpleNamespace, OutputOptions=SimpleNamespace)
        def fetch(request, on_event, cancel):
            self.assertIsNotNone(cancel)
            on_event(SimpleNamespace(type="log", item={"level": "INFO", "message": "tile A"}))
            on_event(SimpleNamespace(type="date_result", item={"date": "2024-01-01", "status": "failed", "detail": "no tiles"}))
            for kind in ("progress", "coordinate_result", "run_summary"):
                on_event(SimpleNamespace(type=kind, item={"count": 4}))
            items = [SimpleNamespace(status=value) for value in ("success", "failed", "cancelled", "success")]
            return SimpleNamespace(status="partial", exit_code=3, items=items)
        client.fetch.side_effect = fetch
        previous = sys.path.copy()
        core_fetch = SimpleNamespace(ImageFetcher=mock.Mock(side_effect=AssertionError("unexpected instantiation")))
        with mock.patch.dict(sys.modules, {"tiffgetter": api, "core.fetch": core_fetch}), mock.patch.object(gui.logging, "getLogger", side_effect=AssertionError):
            self.build_basemap_page()
            self.assertIsNone(app._basemap_error)
            self.assertEqual(app._basemap_infos, {"archive": source})
            self.assertEqual(app.basemap_source.get(), "archive")
            app._run_basemap("archive", 31.1, 120.5, 800, 18, ("2024-01-01", "2024-01-02"), Path("out"))
            self.assertEqual(sys.path, previous)
        core_fetch.ImageFetcher.assert_not_called()
        client.list_sources.assert_called_once_with()
        request = client.fetch.call_args.args[0]
        self.assertEqual(request.source, "archive")
        self.assertEqual(request.points, [SimpleNamespace(id="aoi", name="AOI", lat=31.1, lon=120.5)])
        self.assertEqual(request.options, SimpleNamespace(zoom=18, buffer_radius_m=800, date_start="2024-01-01", date_end="2024-01-02"))
        self.assertEqual(Path(request.output.root), gui.basemap_run_directory(Path("out"), "archive", 31.1, 120.5, 800, 18))
        with mock.patch.object(gui.messagebox, "showinfo"):
            app._handle_events()
        assert isinstance(app._write_log, mock.Mock)
        logs = [call.args[0] for call in app._write_log.call_args_list]
        self.assertEqual(logs.count("[底图] INFO tile A"), 1)
        self.assertIn("[底图] 2024-01-01 failed no tiles", logs)
        for kind in ("progress", "coordinate_result", "run_summary", "退出码 3"):
            self.assertTrue(any(kind in log for log in logs))
        self.assertEqual(app.basemap_status.configure.call_args.kwargs["text"], "底图部分完成 · 新增成功 2 · 已有 0 · 去重跳过 0 · 失败 1 · 取消 1")

    def test_client_failure_cancellation_and_exception_restore_buttons(self):
        app = self.app
        client = mock.Mock()
        api = SimpleNamespace(Point=SimpleNamespace, FetchOptions=SimpleNamespace, FetchRequest=SimpleNamespace,
                              OutputOptions=SimpleNamespace, CancelToken=object)
        app._basemap_backend = gui.BasemapBackend([], api=api, client=client)
        for status, label in (("success", "成功 1"), ("failed", "失败 1"), ("cancelled", "取消 1"), ("exception", "底图失败")):
            with self.subTest(status=status), mock.patch.object(gui.messagebox, "showerror") as error, mock.patch.object(gui.messagebox, "showinfo"):
                app.running = True
                client.fetch.side_effect = RuntimeError("offline") if status == "exception" else None
                client.fetch.return_value = SimpleNamespace(status=status, exit_code=0 if status == "success" else 4, items=[SimpleNamespace(status=status)])
                app._run_basemap("osm", 1, 2, 50, 3, None, Path("out"))
                self.assertIsNone(client.fetch.call_args.args[0].options.date_start)
                app._handle_events()
                self.assertEqual(error.called, status in {"failed", "exception"})
                self.assertFalse(app.running)
                app.download_button.configure.assert_called_with(state="normal")
                app.basemap_button.configure.assert_called_with(state="normal")
                app.basemap_progress.set.assert_called_with(0)
                self.assertIn(label, app.basemap_status.configure.call_args.kwargs["text"])

    def test_basemap_thread_start_failure_restores_buttons(self):
        app = self.app
        with mock.patch.object(gui.threading, "Thread") as thread, mock.patch.object(gui.messagebox, "showerror") as show:
            thread.return_value.start.side_effect = RuntimeError("no threads")
            app._start_basemap_download()
            self.assertTrue(app.running)
            app._handle_events()
            self.assertFalse(app.running)
            show.assert_called_once()
            app.download_button.configure.assert_called_with(state="normal")
            app.basemap_button.configure.assert_called_with(state="normal")

    def test_directory_isolation_both_backends(self):
        app = self.app
        requests = [
            ("a/b", 30.0, 120.0, 500, 17), ("a:b", 30.0, 120.0, 500, 17),
            ("A/B", 30.0, 120.0, 500, 17), ("a/b", 30.000000000000004, 120.0, 500, 17),
            ("a/b", 30.0, 120.00000000000001, 500, 17), ("a/b", 30.0, 120.0, 501, 17),
            ("a/b", 30.0, 120.0, 500, 18), ("CON.<>|*?\\", 30.0, 120.0, 500, 17),
        ]
        api = SimpleNamespace(Point=SimpleNamespace, FetchOptions=SimpleNamespace, FetchRequest=SimpleNamespace,
                              OutputOptions=SimpleNamespace, CancelToken=object)
        for modern in (True, False):
            with self.subTest(modern=modern), tempfile.TemporaryDirectory() as td:
                base = Path(td)
                client = mock.Mock()
                fetcher = mock.Mock()
                client.fetch.return_value = SimpleNamespace(status="success", exit_code=0, items=[SimpleNamespace(status="existing")])
                fetcher.return_value.fetch_all.return_value = [{"status": "existing"}, {"status": "duplicate"}]
                app._basemap_backend = gui.BasemapBackend([], api=api if modern else None, client=client, legacy_fetcher=fetcher)
                for params in requests + requests[:1]:
                    app._run_basemap(*params, None, base)
                    if modern:
                        directory = Path(client.fetch.call_args.args[0].output.root)
                        self.assertEqual(app.events.get_nowait()[0], "log")
                    else:
                        directory = Path(fetcher.return_value.fetch_all.call_args.kwargs["output_dir"])
                    event, (summary, actual) = app.events.get_nowait()
                    self.assertEqual((event, summary.status, actual), ("basemap_finished", "success", directory))
                    self.assertEqual(summary.counts["existing"], 1)
                    self.assertEqual(directory, gui.basemap_run_directory(base, *params))
                    self.assertEqual(directory.parent, base)
                    self.assertRegex(directory.name, r"^[a-zA-Z0-9_.+-]+$")
                    # Simulate upstream lookup by date on a case-insensitive filesystem.
                    png = base / directory.name.lower() / "2024-01-01.png"
                    if png.exists():
                        self.assertEqual(png.read_text(encoding="utf-8"), repr(params))
                    else:
                        png.parent.mkdir()
                        png.write_text(repr(params), encoding="utf-8")
                self.assertEqual(len(list(base.iterdir())), len(requests))

    def test_mixed_result_and_precancelled_summary(self):
        items = [{"status": value} for value in ("existing", "duplicate", "success", "cancelled", "failed")]
        items.append({"status": "failed", "failure_kind": "cancelled"})
        modern = SimpleNamespace(status="partial", items=[SimpleNamespace(**item) for item in items])
        for result in (items, modern):
            summary = gui.basemap_summary(result)
            self.assertEqual(summary.status, "partial")
            self.assertEqual(summary.counts, {"success": 1, "failed": 1, "cancelled": 2, "duplicate": 1, "existing": 1})
        self.assertEqual(gui.basemap_summary(items[:2]).status, "success")
        self.assertEqual(gui.basemap_summary(items[-1:]).status, "cancelled")
        self.assertEqual(gui.basemap_summary(SimpleNamespace(status="failed", items=[])).status, "failed")
        summary = gui.basemap_summary(SimpleNamespace(status="cancelled", items=[]))
        self.app.events.put(("basemap_finished", (summary, Path("out"))))
        with mock.patch.object(gui.messagebox, "showinfo") as show:
            self.app._handle_events()
        text = self.app.basemap_status.configure.call_args.kwargs["text"]
        self.assertIn("已取消", text)
        self.assertNotIn("取消 0", text)
        self.assertIn(text, show.call_args.args[1])

    def test_radius_bounds_and_normalized_dates(self):
        app = self.app
        app.basemap_date_start.set("2024-1-1")
        app.basemap_date_end.set("2024-2-9")
        for radius in (49, 50, 5000, 5001):
            with self.subTest(radius=radius), mock.patch.object(gui, "bbox_center_and_radius", return_value=(1, 2, radius)), \
                    mock.patch.object(gui.threading, "Thread") as thread, mock.patch.object(gui.messagebox, "showerror") as error:
                app.running = False
                app._start_basemap_download()
                if radius in (50, 5000):
                    thread.return_value.start.assert_called_once()
                    args = thread.call_args.kwargs["args"]
                    self.assertEqual((args[3], args[5]), (radius, ("2024-01-01", "2024-02-09")))
                else:
                    thread.assert_not_called()
                    self.assertFalse(app.running)
                    error.assert_called_once()
                    if radius > 5000:
                        self.assertIn("当前研究区覆盖半径约 5,001 米，超过底图单次下载上限 5,000 米，请缩小研究区范围", error.call_args.args[1])

    def test_both_thread_start_errors_restore_ui(self):
        app = self.app
        for start, progress in ((app._start_download, app.progress), (app._start_basemap_download, app.basemap_progress)):
            with tempfile.TemporaryDirectory() as td, mock.patch.object(gui, "PROJECT_DIR", Path(td)), \
                    mock.patch.object(gui.threading, "Thread") as thread, mock.patch.object(gui.messagebox, "showerror") as show, \
                    mock.patch.object(app, "_write_log") as log:
                thread.return_value.start.side_effect = OSError("no resources")
                start()
                app._handle_events()
                self.assertFalse(app.running)
                self.assertTrue(any("no resources" in call.args[0] for call in log.call_args_list))
                show.assert_called_once()
                app.download_button.configure.assert_called_with(state="normal")
                app.basemap_button.configure.assert_called_with(state="normal")
                app.cancel_button.configure.assert_called_with(state="disabled")
                progress.stop.assert_called_once()
                progress.configure.assert_called_with(mode="determinate")
                progress.set.assert_called_with(0)

    def test_completed_paths_use_original_arguments(self):
        app = self.app
        with tempfile.TemporaryDirectory() as td, mock.patch.object(gui, "PROJECT_DIR", Path(td)), \
                mock.patch.object(gui.threading, "Thread") as thread, mock.patch.object(gui.messagebox, "showinfo") as show:
            app.output_path.set("dest/a.geojson")
            app._start_download()
            app.output_path.set("changed.geojson")
            with mock.patch.object(gui.subprocess, "Popen") as process:
                process.return_value.wait.return_value = 0
                app._run_download(*thread.call_args.kwargs["args"])
            app._handle_events()
            self.assertIn(str(Path(td) / "dest/a.geojson"), show.call_args.args[1])
            fetcher = mock.Mock()
            fetcher.return_value.fetch_all.return_value = [{"status": "existing"}]
            app._basemap_backend = gui.BasemapBackend([], legacy_fetcher=fetcher)
            app.basemap_output.set("maps")
            app._start_basemap_download()
            app.basemap_output.set("changed")
            app._run_basemap(*thread.call_args.kwargs["args"])
            app._handle_events()
            output = fetcher.return_value.fetch_all.call_args.kwargs["output_dir"]
            self.assertEqual(Path(output).parent, Path(td) / "maps")
            self.assertIn(output, show.call_args.args[1])
            self.assertIn(app.basemap_status.configure.call_args.kwargs["text"], show.call_args.args[1])
            self.assertNotIn("changed", show.call_args.args[1])

    def isolated_home(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve()
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(gui, "TIFFGETTER_HOME", home))
        stack.enter_context(mock.patch.object(sys, "path", []))
        stack.enter_context(mock.patch.object(sys, "frozen", False, create=True))
        stack.enter_context(mock.patch.dict(sys.modules))
        for name in list(sys.modules):
            if name.partition(".")[0] in {"tiffgetter", "providers", "satellite_processor", "utils", "core", "config", "rasterio", "coordinate_loader"}:
                sys.modules.pop(name)
        return home

    def write_modern(self, root: Path, client: str = MODERN):
        package = root / "tiffgetter"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("from .client import *", encoding="utf-8")
        (package / "client.py").write_text(client, encoding="utf-8")
        (root / "core").mkdir()
        (root / "core" / "__init__.py").touch()
        (root / "core" / "fetch.py").write_text(FETCHER, encoding="utf-8")

    def write_legacy(self, home: Path):
        (home / "satellite_processor.py").write_text(FETCHER, encoding="utf-8")
        (home / "providers").mkdir()
        (home / "providers" / "__init__.py").touch()
        (home / "providers" / "registry.py").write_text(SOURCES.replace("local", "legacy"), encoding="utf-8")

    def test_cached_empty_namesake_does_not_hide_local(self):
        home = self.isolated_home()
        self.write_modern(home / "python")
        self.write_legacy(home)
        sys.modules["tiffgetter"] = ModuleType("tiffgetter")
        sys.modules["tiffgetter.client"] = ModuleType("tiffgetter.client")
        self.assertEqual(gui.load_tiffgetter().sources[0].name, "local")
        self.assertEqual(sys.path, [str(home / "python")])

    def test_incomplete_source_is_safe_during_page_initialization(self):
        home = self.isolated_home()
        self.write_modern(home / "python", MODERN.replace("experimental=False", "other=False"))
        self.build_basemap_page()
        self.assertIn("experimental", str(self.app._basemap_error))
        self.assertEqual(self.app._basemap_infos, {})
        self.app.basemap_center_label = mock.Mock()
        self.app.basemap_radius_label = mock.Mock()
        self.app._update_basemap_summary()
        self.assertEqual(sys.path, [])
        self.assertNotIn("tiffgetter", sys.modules)
        self.assertNotIn("tiffgetter.client", sys.modules)

    def test_broken_local_and_incomplete_legacy_restore_import_state(self):
        home = self.isolated_home()
        self.write_modern(home / "python", "import side_effect\n" + MODERN.replace("CancelToken", "Missing"))
        (home / "python" / "side_effect.py").write_text("import sys\nsys.modules['unrelated_probe'] = object()", encoding="utf-8")
        (home / "satellite_processor.py").write_text(FETCHER, encoding="utf-8")
        saved = {key: ModuleType(key) for key in ("tiffgetter", "tiffgetter.client", "providers", "providers.registry")}
        sys.modules.update(saved)
        with self.assertRaisesRegex(ImportError, "CancelToken"):
            gui.load_tiffgetter()
        self.assertEqual(sys.path, [])
        self.assertNotIn("side_effect", sys.modules)
        self.assertNotIn("satellite_processor", sys.modules)
        self.assertIn("unrelated_probe", sys.modules)
        for key, module in saved.items():
            self.assertIs(sys.modules[key], module)

    def test_broken_local_falls_back_to_valid_legacy(self):
        home = self.isolated_home()
        self.write_modern(home / "python", "import providers.registry\nraise RuntimeError('broken')")
        self.write_legacy(home / "python")
        self.write_legacy(home)
        backend = gui.load_tiffgetter()
        self.assertIsNone(backend.api)
        self.assertEqual(backend.sources[0].name, "legacy")
        self.assertEqual(sys.path, [str(home)])
        self.assertNotIn("tiffgetter.client", sys.modules)
        self.assertEqual(Path(sys.modules["providers.registry"].__file__ or "").parent, home / "providers")

    def test_invalid_legacy_registry_leaves_no_modules(self):
        home = self.isolated_home()
        self.write_legacy(home)
        (home / "providers" / "registry.py").write_text("def list_sources(): return []", encoding="utf-8")
        with self.assertRaisesRegex(ImportError, "数据源为空"):
            gui.load_tiffgetter()
        self.assertEqual(sys.path, [])
        for name in ("providers.registry", "providers", "satellite_processor"):
            self.assertNotIn(name, sys.modules)

    def write_missing_fetch_case(self, home: Path):
        local = home / "python"
        self.write_modern(local, MODERN.replace(SOURCES, "from providers.registry import list_sources\n"))
        (local / "providers").mkdir()
        (local / "providers" / "__init__.py").touch()
        (local / "providers" / "registry.py").write_text(SOURCES, encoding="utf-8")
        (local / "core" / "fetch.py").unlink()
        self.write_legacy(home)

    def assert_legacy_only(self, home: Path):
        self.assertEqual(sys.path, [str(home)])
        self.assertEqual(Path(sys.modules["providers.registry"].__file__ or "").parent, home / "providers")
        self.assertIn("satellite_processor", sys.modules)
        for name in ("tiffgetter", "tiffgetter.client", "core", "core.fetch"):
            self.assertNotIn(name, sys.modules)

    def test_gui_missing_core_fetch_falls_back_to_legacy(self):
        home = self.isolated_home()
        self.write_missing_fetch_case(home)
        self.build_basemap_page()
        self.assertIsNone(self.app._basemap_error)
        self.assertEqual(list(self.app._basemap_infos), ["legacy"])
        self.assert_legacy_only(home)

    def test_spec_missing_core_fetch_falls_back_to_legacy(self):
        home = self.isolated_home()
        self.write_missing_fetch_case(home)
        for stage in ("import", "collection"):
            with self.subTest(stage=stage), mock.patch.dict(sys.modules), mock.patch.object(sys, "path", []):
                if stage == "collection":
                    (home / "python" / "core" / "fetch.py").write_text(FETCHER, encoding="utf-8")
                    with mock.patch.dict(sys.modules), mock.patch.object(sys, "path", []):
                        self.assertIsNotNone(gui.load_tiffgetter().api)
                args = self.run_gui_spec(home, omit_fetch=stage == "collection")
                self.assertEqual(args["pathex"][1:], [str(home)])
                self.assertEqual(set(args["hiddenimports"]), {"satellite_processor", "providers", "providers.registry"})
                self.assert_legacy_only(home)

    def run_gui_spec(self, home: Path, fail_collect=False, omit_fetch=False):
        def collect(name, **kwargs):
            if name == "tiffgetter" and fail_collect:
                raise RuntimeError("broken package")
            if name == "core":
                return ["core"] if omit_fetch else ["core", "core.fetch"]
            return [name, name + (".registry" if name == "providers" else ".client")]

        spec = Path(__file__).resolve().parent / "packaging" / "osm_buildings_gui.spec"
        analysis = mock.Mock()
        hooks = ModuleType("PyInstaller.utils.hooks")
        vars(hooks).update(collect_submodules=collect, collect_data_files=lambda name: [name])
        with mock.patch.dict(os.environ, TIFFGETTER_HOME=str(home)), mock.patch("builtins.print"):
            sys.modules["PyInstaller.utils.hooks"] = hooks
            exec(compile(spec.read_text(encoding="utf-8"), str(spec), "exec"),
                 dict(SPECPATH=str(spec.parent), Analysis=analysis, PYZ=mock.Mock(), EXE=mock.Mock(), COLLECT=mock.Mock(), BUNDLE=mock.Mock()))
        return analysis.call_args.kwargs

    def test_spec_installed_priority_and_rasterio(self):
        home = self.isolated_home()
        site = home / "site"
        self.write_modern(site, MODERN.replace("local", "installed"))
        self.write_modern(home / "python")
        self.write_legacy(home)
        for pkg in ("providers", "utils", "rasterio"):
            (site / pkg).mkdir()
            (site / pkg / "__init__.py").touch()
        for module in ("config", "coordinate_loader"):
            (site / f"{module}.py").touch()
        sys.path.append(str(site))
        self.assertEqual(gui.load_tiffgetter().sources[0].name, "installed")
        args = self.run_gui_spec(home)
        self.assertEqual(args["pathex"][1:], [])
        self.assertEqual(sys.path, [str(site)])
        self.assertTrue({"providers.registry", "core", "core.fetch", "utils", "rasterio", "config", "coordinate_loader", "tiffgetter.client"} <= set(args["hiddenimports"]))
        self.assertIn("rasterio", args["datas"])

    def test_spec_rejects_empty_installed_then_uses_local(self):
        home = self.isolated_home()
        site = home / "site"
        (site / "tiffgetter").mkdir(parents=True)
        (site / "tiffgetter" / "__init__.py").touch()
        sys.path.append(str(site))
        self.write_modern(home / "python")
        self.write_legacy(home)
        args = self.run_gui_spec(home)
        self.assertEqual(sys.path, [str(home / "python"), str(site)])
        self.assertEqual(args["pathex"][1:], [str(home / "python")])
        self.assertIn("tiffgetter.client", args["hiddenimports"])
        self.assertNotIn("satellite_processor", args["hiddenimports"])

    def test_spec_rejects_missing_client_and_incomplete_legacy(self):
        home = self.isolated_home()
        self.assertEqual(self.run_gui_spec(home)["hiddenimports"], [])
        self.write_modern(home / "python")
        package = home / "python" / "tiffgetter"
        (package / "client.py").unlink()
        (package / "__init__.py").write_text(MODERN, encoding="utf-8")
        (home / "satellite_processor.py").touch()
        args = self.run_gui_spec(home)
        self.assertEqual(args["hiddenimports"], [])
        self.assertEqual(args["pathex"][1:], [])
        self.assertEqual(sys.path, [])
        self.assertNotIn("tiffgetter", sys.modules)

    def test_spec_rolls_back_client_import_and_collection_errors(self):
        home = self.isolated_home()
        self.write_modern(home / "python", "raise RuntimeError('broken')")
        self.write_legacy(home)
        for fail_collect in (False, True):
            if fail_collect:
                (home / "python" / "tiffgetter" / "client.py").write_text(MODERN, encoding="utf-8")
            args = self.run_gui_spec(home, fail_collect)
            self.assertEqual(sys.path, [str(home)])
            self.assertEqual(args["pathex"][1:], [str(home)])
            self.assertEqual(set(args["hiddenimports"]), {"satellite_processor", "providers", "providers.registry"})
            self.assertNotIn("tiffgetter", sys.modules)
            self.assertNotIn("tiffgetter.client", sys.modules)

    def test_local_python_package_precedes_legacy(self):
        home = self.isolated_home()
        self.write_modern(home / "python")
        self.write_legacy(home)
        self.assertEqual(gui.load_tiffgetter().sources[0].name, "local")
        self.assertEqual(sys.path, [str(home / "python")])

    def test_legacy_fallback_cleanup_on_exception(self):
        home = self.isolated_home()
        self.write_legacy(home)
        self.app._basemap_backend = gui.load_tiffgetter()
        self.assertEqual(self.app._basemap_backend.sources[0].name, "legacy")
        root = logging.getLogger()
        previous = (root.level, root.handlers.copy())
        self.app._run_basemap("osm", 0, 0, 10, 2, None, Path("out"))
        self.assertIn("offline", self.app.events.get_nowait()[1])
        event, (summary, _) = self.app.events.get_nowait()
        self.assertEqual((event, summary.status, summary.counts), ("basemap_finished", "failed", {}))
        self.assertEqual((root.level, root.handlers), previous)

    def test_missing_basemap_has_install_instructions(self):
        self.isolated_home()
        self.build_basemap_page()
        with mock.patch.object(gui.messagebox, "showerror") as show:
            self.app._start_basemap_download()
        for message in (self.app._basemap_error, self.app.basemap_status.configure.call_args.kwargs["text"], show.call_args.args[1]):
            assert message is not None
            self.assertIn('pip install -e ".[gui,gpkg,basemap]"', message)
            self.assertIn("README", message)
        self.assertFalse(self.app.running)
        self.assertEqual(sys.path, [])

    def test_basemap_logs_once_and_restores_logger(self):
        root = logging.getLogger()
        previous = (root.level, list(root.handlers))
        fetcher = mock.Mock()
        def fetch(**kwargs):
            logging.getLogger("core").info("tile A")
            return []
        fetcher.return_value.fetch_all.side_effect = fetch
        with mock.patch.object(gui, "load_tiffgetter", return_value=gui.BasemapBackend([], legacy_fetcher=fetcher)):
            self.app._run_basemap("osm", 0, 0, 10, 2, None, Path("out"))
        self.assertIn("tile A", self.app.events.get_nowait()[1])
        self.assertEqual(self.app.events.get_nowait()[0], "basemap_finished")
        self.assertEqual((root.level, root.handlers), previous)

    def test_basemap_date_order_and_relative_output(self):
        app = self.app
        app.basemap_date_start.set("2024-01-02")
        app.basemap_date_end.set("2024-01-01")
        with mock.patch.object(gui.messagebox, "showerror") as show, mock.patch.object(gui.threading, "Thread") as thread:
            app._start_basemap_download()
            show.assert_called_once()
            thread.assert_not_called()
            app.basemap_date_end.set("2024-01-02")
            app._start_basemap_download()
            self.assertEqual(thread.call_args.kwargs["args"][-1], gui.PROJECT_DIR / "data/basemap")

    def test_validation_and_empty_option_defaults(self):
        with tempfile.TemporaryDirectory(suffix=".shp") as directory:
            for output, tile in ((directory, "0"), ("bad.txt", "0"), ("out.json", "inf"), ("out.json", "nan")):
                with self.assertRaises(ValueError):
                    validate_download_inputs("bbox", "0 0 1 1", "", output, tile, "2")
        validate_download_inputs("bbox", "0 0 1 1", "", "out.json", " ", "")
        cmd = build_command("bbox", "0 0 1 1", "", "out.json", "", " ", "")
        self.assertEqual(cmd[-4:], ["--tile-size", "0", "--retries", "2"])

    def test_filename_fallback_mkdir_error_and_restart_color(self):
        app = self.app
        for text in (".", "/"):
            app.output_path.set(text)
            app._change_output_format(gui.OUTPUT_FORMATS[2])
            self.assertEqual(Path(app.output_path.get()).name, "buildings.gpkg")
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(gui, "PROJECT_DIR", Path(directory)), mock.patch.object(gui.threading, "Thread"):
            app.output_path.set("sub/out.geojson")
            with mock.patch.object(Path, "mkdir", side_effect=OSError("read-only")), mock.patch.object(gui.messagebox, "showerror") as show:
                app._start_download()
                show.assert_called_once()
                self.assertFalse(app.running)
            app._start_download()
            self.assertTrue((Path(directory) / "sub").is_dir())
            app.status_label.configure.assert_called_with(text="正在下载…", text_color=gui.OCHRE)

    def test_basemap_radius_warning_and_non_history_date_disable(self):
        app = self.app
        app.basemap_center_label = mock.Mock()
        app.basemap_radius_label = mock.Mock()
        app.basemap_source_info = mock.Mock()
        app.basemap_source_note = mock.Mock()
        app.basemap_date_hint = mock.Mock()
        app.basemap_date_start_entry = mock.Mock()
        app.basemap_date_end_entry = mock.Mock()
        app._basemap_infos = {
            "osm": SimpleNamespace(name="osm", display_name="OSM", supports_history=False, min_zoom=1, max_zoom=19, attribution="OSM", usage_note="", experimental=False),
            "wayback": SimpleNamespace(name="wayback", display_name="Wayback", supports_history=True, min_zoom=1, max_zoom=19, attribution="Esri", usage_note="", experimental=False),
        }
        app.basemap_source.set("osm")
        app.coordinates["北"].set("31.0")
        app._update_basemap_summary()
        self.assertEqual(app.basemap_radius_label.configure.call_args.kwargs["text_color"], gui.ERROR)
        self.assertIn("超出 5,000 米上限", app.basemap_radius_label.configure.call_args.kwargs["text"])
        self.assertEqual(app.basemap_date_start_entry.configure.call_args.kwargs["state"], "disabled")
        self.assertEqual(app.basemap_date_start_entry.configure.call_args.kwargs["fg_color"], gui.PAPER_DISABLED)
        app.basemap_source.set("wayback")
        app.coordinates["北"].set("30.750")
        app._update_basemap_summary()
        self.assertEqual(app.basemap_radius_label.configure.call_args.kwargs["text_color"], gui.INK)
        self.assertEqual(app.basemap_date_start_entry.configure.call_args.kwargs["state"], "normal")
        self.assertEqual(app.basemap_date_start_entry.configure.call_args.kwargs["fg_color"], gui.PAPER_LIGHT)

    def test_basemap_active_cancel_calls_token_and_restores_button(self):
        app = self.app
        app.basemap_cancel_button = mock.Mock()
        token = mock.Mock()
        api = SimpleNamespace(CancelToken=mock.Mock(return_value=token))
        app._basemap_backend = gui.BasemapBackend([], api=api, client=mock.Mock())
        with mock.patch.object(gui.threading, "Thread"):
            app._start_basemap_download()
        app.basemap_cancel_button.configure.assert_called_with(state="normal")
        app._cancel_basemap_download()
        token.cancel.assert_called_once_with()
        app.basemap_cancel_button.configure.assert_called_with(state="disabled")
        app.events.put(("basemap_finished", (gui.BasemapSummary("cancelled", gui.Counter()), Path("out/run"))))
        with mock.patch.object(gui.messagebox, "showinfo"):
            app._handle_events()
        self.assertIsNone(app._basemap_cancel)
        self.assertEqual(app._last_basemap_dir, Path("out/run"))
        app.basemap_cancel_button.configure.assert_called_with(state="disabled")

    def test_open_directory_and_readonly_log_controls(self):
        app = self.app
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            with mock.patch.object(gui.sys, "platform", "darwin"), mock.patch.object(gui.subprocess, "Popen") as popen:
                self.assertEqual(gui.open_directory(target / "a.geojson"), target)
                popen.assert_called_once_with(["open", str(target)])
            with mock.patch.object(gui.sys, "platform", "linux"), mock.patch.object(gui.subprocess, "Popen") as popen:
                self.assertEqual(gui.open_directory(target), target)
                popen.assert_called_once_with(["xdg-open", str(target)])
            with self.assertRaises(FileNotFoundError):
                gui.open_directory(target / "missing" / "out.geojson")
            app._last_basemap_dir = target
            with mock.patch.object(gui, "open_directory") as opener:
                app._open_basemap_directory()
                opener.assert_called_once_with(target)

        app.log = mock.Mock()
        app.log.get.return_value = "line 1\n"
        app.log_feedback_label = mock.Mock()
        gui.DownloaderApp._write_log(app, "hello")
        self.assertEqual(app.log.configure.call_args_list, [mock.call(state="normal"), mock.call(state="disabled")])
        app.log.insert.assert_called_once_with("end", "hello\n")
        gui.DownloaderApp._copy_log(app)
        app.master.clipboard_clear.assert_called_once_with()
        app.master.clipboard_append.assert_called_once_with("line 1")
        gui.DownloaderApp._clear_log(app)
        app.log.delete.assert_called_once_with("1.0", "end")

    def test_draw_aoi_preview_renders_span_and_bounds(self):
        canvas = mock.Mock()
        canvas.winfo_width.return_value = 600
        canvas.winfo_height.return_value = 64
        gui._draw_aoi_preview(canvas, (30.742, 120.480, 30.750, 120.490))
        texts = [call.kwargs["text"] for call in canvas.create_text.call_args_list]
        self.assertTrue(any("m" in text or "km" in text for text in texts))
        self.assertTrue(any("°N" in text and "°E" in text for text in texts))


class GuiCommandTests(unittest.TestCase):
    def test_bbox_command(self):
        command = build_command("bbox", ["30.0", "120.0", "31.0", "121.0"], "", "out.geojson", "2024-01-01T00:00:00Z", "0.05", "2")
        self.assertEqual(command[:2], [sys.executable, str(DOWNLOADER)])
        self.assertIn("--bbox", command)
        self.assertIn("--date", command)

    def test_shp_requires_path(self):
        with self.assertRaisesRegex(ValueError, "SHP"):
            build_command("shp", "", "", "out.geojson", "", "", "")

    def test_structured_snapshot_is_utc(self):
        self.assertEqual(snapshot_to_iso(date(2024, 2, 29), "12", "34", "56"), "2024-02-29T12:34:56Z")

    def test_date_picker_values_are_converted_to_utc(self):
        self.assertEqual(snapshot_text_to_iso("2024-02-29", "12:34:56"), "2024-02-29T12:34:56Z")
        with self.assertRaisesRegex(ValueError, "YYYY-MM-DD"):
            snapshot_text_to_iso("2024/02/29", "12:34:56")

    def test_output_format_selects_expected_extension(self):
        self.assertEqual(output_extension("GeoJSON (.geojson)"), ".geojson")
        self.assertEqual(output_extension("Shapefile (.shp)"), ".shp")
        self.assertEqual(output_extension("GeoPackage (.gpkg)"), ".gpkg")

    def test_building_values_are_passed_to_command(self):
        command = build_command("bbox", ["30.0", "120.0", "31.0", "121.0"], "", "out.geojson", "", "0.05", "2", building_values="yes,house")
        self.assertIn("--building-values", command)
        self.assertEqual(command[command.index("--building-values") + 1], "yes,house")

    def test_endpoints_are_passed_to_command_in_order(self):
        """逗号分隔的端点应按顺序展开为多组 --endpoint 参数。"""
        command = build_command("bbox", ["30.0", "120.0", "31.0", "121.0"], "", "out.geojson", "", "0.05", "2", endpoints="https://a/api/interpreter, https://b/api/interpreter")
        positions = [index for index, value in enumerate(command) if value == "--endpoint"]
        self.assertEqual(len(positions), 2)
        self.assertEqual(command[positions[0] + 1], "https://a/api/interpreter")
        self.assertEqual(command[positions[1] + 1], "https://b/api/interpreter")
        self.assertLess(positions[0], positions[1])

    def test_empty_endpoints_are_omitted_from_command(self):
        """端点留空时不应生成任何 --endpoint 参数。"""
        command = build_command("bbox", ["30.0", "120.0", "31.0", "121.0"], "", "out.geojson", "", "0.05", "2", endpoints="")
        self.assertNotIn("--endpoint", command)

    def test_tile_size_is_converted_to_metres_at_selected_latitude(self):
        north_south, east_west = tile_size_to_meters("0.05", 30.75)
        self.assertAlmostEqual(north_south, 5543, delta=20)
        self.assertAlmostEqual(east_west, 4786, delta=20)

    def test_invalid_bbox_is_rejected_before_starting_download(self):
        with self.assertRaisesRegex(ValueError, "南 < 北"):
            validate_download_inputs("bbox", ["31", "120", "30", "121"], "", "out.geojson", "0.05", "2")

    def test_missing_output_directory_is_accepted(self):
        validate_download_inputs("bbox", ["30", "120", "31", "121"], "", "missing_dir/out.geojson", "0.05", "2")
        with self.assertRaises(ValueError):
            validate_download_inputs("bbox", ["30", "120", "31", "121"], "", "", "0.05", "2")

    def test_invalid_advanced_options_are_rejected_before_starting_download(self):
        with self.assertRaisesRegex(ValueError, "不能小于 0"):
            validate_download_inputs("bbox", ["30", "120", "31", "121"], "", "out.geojson", "-0.05", "2")
        with self.assertRaisesRegex(ValueError, "不能小于 0"):
            validate_download_inputs("bbox", ["30", "120", "31", "121"], "", "out.geojson", "0.05", "-1")

    def test_command_prefix_uses_script_in_development_mode(self):
        """未打包时命令前缀应使用当前解释器与 download_buildings.py 脚本。"""
        self.assertEqual(downloader_command_prefix(), [sys.executable, str(DOWNLOADER)])

    def test_command_prefix_uses_bundled_cli_when_frozen(self):
        """打包运行时命令前缀应指向与 GUI 同目录的 CLI 可执行文件（Windows 带 .exe，macOS/Linux 无后缀）。"""
        win_exe = Path("C:/app/osm-buildings-gui.exe")
        with mock.patch.object(gui.sys, "frozen", True, create=True), mock.patch.object(gui.sys, "platform", "win32"), mock.patch.object(gui.sys, "executable", str(win_exe)):
            self.assertEqual(downloader_command_prefix(), [str(win_exe.with_name("osm-buildings-cli.exe"))])
        mac_exe = Path("/Applications/OSM Building Downloader.app/Contents/MacOS/osm-buildings-gui")
        with mock.patch.object(gui.sys, "frozen", True, create=True), mock.patch.object(gui.sys, "platform", "darwin"), mock.patch.object(gui.sys, "executable", str(mac_exe)):
            self.assertEqual(downloader_command_prefix(), [str(mac_exe.with_name("osm-buildings-cli"))])

    def test_macos_app_bundle_uses_writable_documents_project_dir(self):
        """macOS .app 打包运行时默认基准目录应落在用户 Documents 目录而非只读的 Contents/MacOS。"""
        with tempfile.TemporaryDirectory() as directory:
            fake_home = Path(directory).resolve()
            mac_exe = fake_home / "OSM Building Downloader.app" / "Contents" / "MacOS" / "osm-buildings-gui"
            with mock.patch.object(sys, "frozen", True, create=True), mock.patch.object(sys, "executable", str(mac_exe)), mock.patch.object(Path, "home", return_value=fake_home):
                frozen = runpy.run_path(gui.__file__)
            self.assertEqual(frozen["PROJECT_DIR"], fake_home / "Documents" / "OSM-Building-Downloader")


if __name__ == "__main__":
    unittest.main()
