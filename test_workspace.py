"""Offline tests of the UI/CLI boundary, including real cached subprocess runs."""

import json
import math
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import shapefile
import download_buildings as db
import gui
import map_view as mv
import task_model as tm
import test_gui


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.patch = patch.object(gui, "PROJECT_DIR", self.root)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        fixture = test_gui.GuiInteractionTests()
        fixture.setUp()
        self.a = fixture.app

    def test_grid_ulp_zero_and_large(self):
        for bounds, size in [([30, 120, 30.1, 120.15], 0.05), ([0, 0, 1, 1], 0), ([0, 0, 1.00000001, 1], 0.1)]:
            self.assertEqual(math.prod(db.tile_grid(bounds, size)), len(db.split_bbox(bounds, size, 2000)))
        self.assertEqual(db.tile_grid([-90, -180, 90, 180], 1e-7), (1800000000, 3600000000))
        self.a.tile_size.set("0.000001")
        with self.assertRaisesRegex(ValueError, "调大网格"):
            self.a._plan(True)

    def test_canvas_inverse_and_reversed_drag(self):
        for width in (600, 750, 1000):
            v = mv.View(width, 401, (30, 120, 31, 121))
            p, q = v.point(121, 31), v.point(120, 30)
            for got, want in zip(v.selection(p, q), (30, 120, 31, 121)):
                self.assertAlmostEqual(got, want)
            self.assertEqual(v.selection(q, p), v.selection(p, q))
            for _, (x, y) in v.tiles():
                self.assertTrue(-256 < x < v.w and -256 < y < v.h)
        for lat in (-90, -85, 0, 86, 90):
            self.assertAlmostEqual(mv.latitude(mv.merc(lat)), lat)

    def test_paste_and_explicit_confirmation(self):
        for bad in ("1,2,3", "nan 2 3 4", "0 170 1 -170", "0 180 90 190", "0,,1,2,3"):
            with self.assertRaises(ValueError):
                tm.parse_box(bad)
        a = self.a
        a.source_mode.set("shp")
        with patch.object(gui.messagebox, "askyesno", side_effect=[False, True]):
            a.set_box((1, 2, 3, 4))
            self.assertEqual(a.source_mode.get(), "shp")
            a.set_box(tm.parse_box("1，2，3，4"))
            self.assertEqual(a.source_mode.get(), "bbox")
            self.assertEqual(a._current_bbox(), (1, 2, 3, 4))

    def test_shape_cache_crs_cli_and_hole(self):
        path = self.root / "研究 区.shp"
        with shapefile.Writer(str(path)) as f:
            f.field("id", "C")
            f.poly(
                [
                    [(0, 0), (0, 3), (3, 3), (3, 0), (0, 0)],
                    [(1, 1), (2, 1), (2, 2), (1, 2), (1, 1)],
                    [(4, 0), (4, 1), (5, 1), (5, 0), (4, 0)],
                ]
            )
            f.record("a")
        with self.assertRaisesRegex(ValueError, "--shp-crs"):
            mv.preview(mv.shape_key(path, ""))
        key = mv.shape_key(path, "EPSG:4326")
        bounds, rings = mv.preview(key)
        self.assertEqual(bounds, (0, 0, 3, 5))
        self.assertEqual(sorted(h for h, _ in rings), [False, False, True])
        self.assertIs(mv.preview(key), mv.preview(key))
        path.with_suffix(".cpg").write_text("utf8")
        self.assertNotEqual(key, mv.shape_key(path, "EPSG:4326"))
        self.assertNotEqual(bounds, mv.preview(mv.shape_key(path, "EPSG:3857"))[0])
        a = self.a
        a.shp_path.set(str(path))
        a.source_mode.set("shp")
        a.shp_crs.set("EPSG:4326")
        a.estimate = Mock()
        a.shape_id = a._area_key()
        a.shape_data = mv.preview(a.shape_id)
        a.tile_size.set("0")
        a.cache_dir.set("cache")
        a.endpoints.set("http://127.0.0.1:1")
        a.retries.set("0")
        element = {
            "type": "way",
            "id": 1,
            "tags": {"building": "yes"},
            "geometry": [{"lon": x, "lat": y} for x, y in [(1.1, 1.1), (1.1, 1.4), (1.4, 1.4), (1.4, 1.1), (1.1, 1.1)]],
        }
        db.write_cached_response(self.root / "cache", db.cache_key(list(bounds), None), {"elements": [element]})
        for mode, expected in [("shp", 0), ("bbox", 1)]:
            a.source_mode.set(mode)
            for var, val in zip(a.coordinates.values(), bounds):
                var.set(str(val))
            a.output_path.set(f"中文 路径/{mode}.geojson")
            plan = a._plan(True)
            self.assertEqual(plan.bounds, bounds)
            self.assertEqual(shlex.split(plan.shell(False).split(" && ")[1]), list(plan.argv))
            self.assertFalse((self.root / a.output_path.get()).exists())
            utf8_env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
            res = subprocess.run(
                [*plan.argv, "--progress-json"],
                cwd=plan.cwd,
                env=utf8_env,
                text=True,
                encoding="utf-8",
                capture_output=True,
                timeout=20,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            state = tm.Progress()
            for line in res.stdout.splitlines():
                state.accept(line)
            self.assertEqual(state.done, {1})
            self.assertEqual(state.written["features"], expected)
            self.assertEqual(
                len(json.loads((self.root / a.output_path.get()).read_text(encoding="utf-8"))["features"]), expected
            )
            plain = subprocess.check_output(plan.argv, cwd=plan.cwd, env=utf8_env, text=True, encoding="utf-8", timeout=20)
            self.assertNotIn("@osm", plain)

    def test_no_preview_side_effects_and_escaping(self):
        a = self.a
        a.cache_dir.set("cache dir")
        a.refresh_cache.set("1")
        a.save_raw.set("测试 路径/raw.json")
        a.endpoints.set("https://example.org/a, https://example.org/b")
        a.output_path.set("new dir/张's.geojson")
        plan = a._plan(True)
        self.assertIn("--refresh-cache", plan.argv)
        self.assertEqual(plan.argv.count("--endpoint"), 2)
        self.assertIn("张''s", plan.shell(True))
        self.assertEqual(list(self.root.iterdir()), [])
        a.jobs.set("9")
        with self.assertRaises(ValueError):
            a._plan(True)

    def test_stale_shape_and_tile(self):
        a = self.a
        a.shape_id = "new"
        a.events.put(("shape", ("old", "bad")))
        a._handle_events()
        self.assertFalse(a.shape_error)
        layer = mv.Layer()
        layer.results.put((-1, "old", object()))
        self.assertFalse(layer.drain())
        self.assertFalse(layer.cache)

    def test_offline_and_missing_pillow(self):
        canvas = Mock()
        canvas.view = mv.View(700, 450, (1, 2, 3, 4))
        canvas.online.get.return_value = True
        canvas.bounds = None
        canvas.bbox.return_value = (0, 0, 10, 10)
        with patch.object(mv, "Image", None):
            mv.Map.draw(canvas)
            canvas.layer.request.assert_called_with({})
            self.assertIn("Pillow", canvas.create_text.call_args.kwargs["text"])
        layer = mv.Layer()
        with (
            patch.object(mv, "fetch_tile", side_effect=OSError("offline")),
            patch.object(mv.time, "sleep"),
            patch.object(layer.pending, "get", side_effect=[(0, ["x"]), StopIteration]),
        ):
            with self.assertRaises(StopIteration):
                layer.run()
        self.assertTrue(layer.drain())
        self.assertTrue(layer.offline)

    def test_parallel_cache_retry_and_failed_write(self):
        tiles = [[0, 0, 1, 1], [0, 1, 1, 2]]
        db.write_cached_response(self.root, db.cache_key(tiles[1], None), {"elements": []})
        seen = []
        hit = threading.Event()

        def done(i, n):
            self.assertIsNotNone(db.read_cached_response(self.root, db.cache_key(tiles[i - 1], None)))
            seen.append((i, n))
            hit.set()

        calls = []

        def network(*args):
            calls.append(args)
            if len(calls) == 1:
                raise OSError("retry")
            self.assertTrue(hit.wait(3))
            return {"elements": []}

        with patch.object(db, "fetch_json", side_effect=network), patch.object(db.time, "sleep"):
            db.collect_tile_responses(["test"], tiles, 1, 1, None, None, 2, self.root, False, False, on_done=done)
        self.assertEqual(seen, [(2, 2), (1, 2)])
        self.assertEqual(len(calls), 2)
        with (
            patch.object(db, "query_tile", return_value={"elements": []}),
            patch.object(db, "write_cached_response", side_effect=OSError),
        ):
            with self.assertRaises(OSError):
                db.collect_tile_responses(["test"], tiles, 1, 1, None, None, 1, self.root, True, False, on_done=done)
        self.assertEqual(len(seen), 2)

    def test_progress_and_cancel_retry(self):
        a = self.a
        with (
            patch.object(gui.threading, "Thread"),
            patch.object(gui.messagebox, "showerror"),
            patch.object(gui.messagebox, "showinfo"),
        ):
            for code, cancel, status in [(1, False, "下载失败"), (-15, True, "已取消"), (0, True, "空结果 · 0 要素")]:
                a._start_download()
                self.assertFalse(a.tracker.done)
                a.process = Mock()
                for i in [2, 2, 1]:
                    a.events.put(("log", "@osm " + json.dumps(dict(event="tile_done", tile=i, total=2))))
                a._handle_events()
                self.assertEqual(a.tracker.done, {1, 2})
                self.assertTrue(a.running)
                a.cancel_requested = cancel
                a.events.put(("log", '@osm {"event":"written","features":0,"diagnostics":{}}'))
                a.events.put(("finished", (code, self.root / "中文 路径.geojson")))
                a._handle_events()
                self.assertEqual(a.status_label.configure.call_args.kwargs["text"], status)

    def test_dates_radius_and_source_isolation(self):
        a = self.a
        a.basemap_date_start.set("2024-02-29")
        for end in ("2024-02-28", "2024-02-30", ""):
            a.basemap_date_end.set(end)
            with self.assertRaises(ValueError):
                a._dates()
        a.basemap_date_end.set("2024-02-29")
        a.coordinates["北"].set("31")
        self.assertGreater(gui.bbox_center_and_radius(a._plan().bounds)[2], 5000)
        with patch.object(gui.messagebox, "showerror") as err:
            a._start_basemap_download()
            self.assertIn("5,000", err.call_args.args[1])
        self.assertTrue(a._plan(True).argv)
        dirs = {
            gui.basemap_run_directory(self.root, name, *gui.bbox_center_and_radius((lat, 120, lat + 0.001, 120.001)), 18)
            for lat in (30, 31)
            for name in ("osm", "esri")
        }
        self.assertEqual(len(dirs), 4)

    def test_raw_output_is_not_success(self):
        a = self.a
        a.running = True
        a.events.put(("log", '@osm {"event":"tile_done","tile":1,"total":1}'))
        a.events.put(("log", "Saved raw.json"))
        a.events.put(("finished", (0, self.root / "absent.geojson")))
        with patch.object(gui.messagebox, "showerror") as failed:
            a._handle_events()
            failed.assert_called_once()
        self.assertIsNone(a.result_path)

    def test_rate_limit_and_high_latitude(self):
        layer = mv.Layer()
        err = mv.HTTPError("https://example.invalid", 429, "busy", {"Retry-After": "120"}, None)
        with (
            patch.object(mv, "fetch_tile", side_effect=err),
            patch.object(mv.time, "sleep"),
            patch.object(mv.time, "time", return_value=50),
            patch.object(layer.pending, "get", side_effect=[(0, ["x"]), StopIteration]),
        ):
            with self.assertRaises(StopIteration):
                layer.run()
        self.assertEqual(layer.resume, 170)
        canvas = Mock()
        canvas.view = mv.View(700, 450, (86, 2, 87, 4))
        canvas.bounds = None
        canvas.bbox.return_value = (0, 0, 10, 10)
        canvas.online.get.return_value = True
        with patch.object(mv, "Image", object()):
            mv.Map.draw(canvas)
        canvas.layer.request.assert_called_with({})
        self.assertIn("高纬", canvas.create_text.call_args.kwargs["text"])

    def test_preferences(self):
        path = self.root / "settings.json"
        tm.save_theme("Dark", path)
        self.assertEqual(tm.preferences(path), "Dark")
        self.assertEqual(set(json.loads(path.read_text())), {"theme", "version"})
        tm.save_theme(None, path)
        self.assertFalse(path.exists())

    def test_idle_switch_isolates_logs_paths_and_progress(self):
        a = self.a
        a._pages = {"buildings": Mock(), "basemap": Mock()}
        for attr in ("task_selector", "latest", "log_title", "log", "log_feedback_label", "_refresh_preview"):
            setattr(a, attr, Mock())
        a.status_label.cget.side_effect = lambda key: {"text": "空结果 · 0 要素", "text_color": gui.MOSS}[key]
        a.latest.cget.return_value = "建筑摘要"
        a.progress.get.return_value = 1
        a.log.get.return_value = "建筑历史"
        a.result_path = self.root / "建筑.geojson"
        a._basemap_error = "missing"
        a.switch("影像底图")
        self.assertEqual(a.download_button.configure.call_args.kwargs["state"], "disabled")
        a.progress.set.assert_called_with(0)
        self.assertIsNone(a.result_path)
        self.assertIn("TiffGetter", a.log.insert.call_args.args[1])
        self.assertNotIn("建筑历史", a.log.insert.call_args.args[1])
        with patch.object(a, "_open_basemap_directory") as op:
            a.open_result()
            op.assert_called_once()
        a.switch("建筑轮廓")
        self.assertEqual(a.download_button.configure.call_args.kwargs["state"], "normal")
        a.progress.set.assert_called_with(1)
        a.log.insert.assert_called_with("end", "建筑历史")
        a.latest.configure.assert_called_with(text="建筑摘要")
        with patch.object(gui, "open_directory") as op:
            a.open_result()
            op.assert_called_once_with(self.root / "建筑.geojson")

    def test_running_switch_cannot_retarget_cancel(self):
        a = self.a
        a.task_selector = Mock()
        for kind, name in [("buildings", "影像底图"), ("basemap", "建筑轮廓")]:
            a.kind = a._active_page = kind
            a.set_running(True)
            a.task_selector.configure.assert_called_with(state="disabled")
            a.switch(name)
            self.assertEqual(a._active_page, kind)
            with patch.object(a, "_cancel_download") as building, patch.object(a, "_cancel_basemap_download") as imagery:
                a.cancel()
                self.assertEqual((building.called, imagery.called), (kind == "buildings", kind == "basemap"))
            a.set_running(False)
            a.task_selector.configure.assert_called_with(state="normal")

    def test_preview_matches_modern_and_legacy_request(self):
        from types import SimpleNamespace as NS

        a = self.a
        a.estimate = Mock()
        a._active_page = "basemap"
        a._refresh_preview()
        text = a.estimate.configure.call_args.kwargs["text"]
        self.assertIn("外框约", text)
        self.assertIn("南30.74013", text)
        self.assertIn("东120.49184", text)
        for modern in (False, True):
            api = NS(FetchRequest=NS, FetchOptions=NS, Point=NS, OutputOptions=NS, CancelToken=object)
            client = Mock()
            client.fetch.return_value = NS(items=[], status="failed", exit_code=1)
            a._basemap_backend = gui.BasemapBackend([], api if modern else None, client, Mock())
            with patch.object(gui.threading, "Thread") as thread, patch.object(a, "_fetch_legacy", return_value=[]) as legacy:
                a._start_basemap_download()
                a._run_basemap(*thread.call_args.kwargs["args"])
                if modern:
                    req = client.fetch.call_args.args[0]
                    lat, lon, r = req.points[0].lat, req.points[0].lon, req.options.buffer_radius_m
                else:
                    values = legacy.call_args.kwargs
                    lat, lon, r = values["lat"], values["lon"], values["buffer_size"]
                self.assertIn(f"{lat:.6f}, {lon:.6f}", text)
                self.assertEqual(r, 654)
                self.assertIn(f"半径 {r} 米", text)
            a.running = False

    def test_chinese_diagnostics_preserve_only_present_counts(self):
        self.assertEqual(
            gui.diagnostic_summary({"invalid_geometry": 0, "filtered_elements": 5, "future": 2}),
            "丢弃与过滤统计  无效几何 0 · 按类型过滤 5 · future 2",
        )
        self.assertEqual(gui.diagnostic_summary(dict.fromkeys(db.DIAGNOSTIC_KEYS, 0)).count(" 0"), len(db.DIAGNOSTIC_KEYS))

    def _study(self, name="site", projected=False):
        from pyproj import CRS, Transformer
        from contextlib import ExitStack

        path = self.root / (name + ".shp")
        ring = [(120, 30), (120, 30.02), (120.02, 30.02), (120.02, 30), (120, 30)]
        if projected:
            tr = Transformer.from_crs(4326, 3857, always_xy=True)
            ring = [tr.transform(*point) for point in ring]
        else:
            path.with_suffix(".prj").write_text(CRS.from_epsg(4326).to_wkt())
        with ExitStack() as stack:
            files = {ext: stack.enter_context(path.with_suffix("." + ext).open("w+b")) for ext in ("shp", "shx", "dbf")}
            with shapefile.Writer(**files) as writer:
                writer.field("id", "C")
                writer.poly([ring])
                writer.record("a")
        for ext in (".cpg", ".fields.json", ".metadata.json", ".shp.xml"):
            path.with_suffix(ext).write_text("UTF-8" if ext == ".cpg" else "{}")
        return path

    def test_crs_reset_browse_manual_and_late_preview(self):
        old = self._study("mercator", True)
        new = self._study()
        a = self.a
        a.source_mode.set("shp")
        a.estimate = Mock()
        a.tile_size.set("0")
        a.output_path.set("clipped.geojson")
        a.cache_dir.set("cache")
        a.retries.set("0")
        a.endpoints.set("http://127.0.0.1:1")
        bounds = (30.0, 120.0, 30.02, 120.02)

        def element(i, x):
            return {
                "type": "way",
                "id": i,
                "tags": {"building": "yes"},
                "geometry": [
                    {"lon": x + dx, "lat": 30.005 + dy} for dx, dy in [(0, 0), (0, 0.003), (0.004, 0.003), (0.004, 0), (0, 0)]
                ],
            }

        db.write_cached_response(
            self.root / "cache", db.cache_key(list(bounds), None), {"elements": [element(1, 120.018), element(2, 120.04)]}
        )
        for browse in (True, False):
            with self.subTest(browse=browse):
                with patch.object(gui.threading, "Thread"):
                    a.shp_path.set(str(old))
                    a.shp_crs.set("EPSG:3857")
                    a._refresh_preview()
                    previous = a.shape_id
                    a._load_shape(previous)
                    a._handle_events()
                    self.assertAlmostEqual(a._basemap_bbox()[1], 120)
                    if browse:
                        with patch.object(gui.filedialog, "askopenfilename", return_value=str(new)):
                            a._choose_shp()
                    else:
                        a.shp_path.set(str(new))
                    self.assertEqual(a.shp_crs.get(), "")
                    a.events.put(("shape", (previous, "obsolete")))
                    a._handle_events()
                    self.assertIsNone(a._basemap_bbox())
                    a._refresh_preview()
                    a._load_shape(a.shape_id)
                    a._handle_events()
                    self.assertEqual(a.preview_canvas.area.call_args.args[0], bounds)
                    self.assertEqual(a._plan().grid, (1, 1))
                    a.copy_cli()
                    cmd = a.master.clipboard_append.call_args.args[0]
                    self.assertNotIn("--shp-crs", cmd)
                    self.assertNotIn("3857", cmd)
                    plan = a._plan(True)
                    self.assertEqual(cmd, plan.shell())
                    argv = list(plan.argv)
                    self.assertEqual(argv[argv.index("--shp") + 1], str(new))
                    self.assertAlmostEqual(gui.bbox_center_and_radius(a._basemap_bbox())[0], 30.01)
                    self.assertAlmostEqual(gui.bbox_center_and_radius(a._basemap_bbox())[1], 120.01)
                utf8_env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
                result = subprocess.run(
                    argv, cwd=self.root, env=utf8_env, capture_output=True, text=True, encoding="utf-8", timeout=20
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                features = json.loads((self.root / "clipped.geojson").read_text(encoding="utf-8"))["features"]
                self.assertEqual(len(features), 1)
                self.assertAlmostEqual(db.shape(features[0]["geometry"]).bounds[2], 120.02)

    def _hashes(self, source):
        import hashlib

        return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in source.parent.glob(source.stem + ".*")}

    def test_conflicts_cli_gui_keep_all_source_hashes(self):
        import sys

        source = self._study()
        hashes = self._hashes(source)
        self.assertEqual(len(hashes), 8)
        (self.root / "sub").mkdir()
        (self.root / "hard.json").hardlink_to(source.with_suffix(".dbf"))
        (self.root / "other.shx").hardlink_to(source.with_suffix(".prj"))
        cases = [
            ("site.shp", ""),
            ("sub/../site.shp", ""),
            ("SITE.SHP", ""),
            ("site.metadata.json", ""),
            ("site.gpkg", ""),
            ("hard.json", ""),
            ("other.shp", ""),
            ("ok.json", "hard.json"),
        ]
        for ext in db.SHP_OUTPUT_EXTENSIONS + (".shp.xml",):
            cases.append(("ok.geojson", "site" + ext))
        try:
            (self.root / "link.json").symlink_to(source)
            (self.root / "out.prj").symlink_to(source.with_suffix(".cpg"))
            (self.root / "alias").symlink_to(self.root, target_is_directory=True)
            cases.extend([("link.json", ""), ("out.shp", ""), ("ok.json", "link.json"), ("alias/site.shp", "")])
        except OSError:
            if sys.platform != "win32":
                raise
        a = self.a
        a.source_mode.set("shp")
        a.shp_path.set(str(source))
        for target, raw in cases:
            with self.subTest(target=target, raw=raw):
                a.output_path.set(target)
                a.save_raw.set(raw)
                with patch.object(gui.threading, "Thread") as thread, patch.object(gui.messagebox, "showerror") as err:
                    a._start_download()
                    thread.assert_not_called()
                    self.assertIn("冲突", err.call_args.args[1])
                self.assertEqual(self._hashes(source), hashes)
                argv = ["cli", "--shp", str(source), "--output", str(self.root / target)]
                if raw:
                    argv.extend(["--save-raw", str(self.root / raw)])
                with (
                    patch.object(sys, "argv", argv),
                    patch.object(db, "fetch_and_convert") as fetch,
                    patch("builtins.print") as log,
                ):
                    self.assertEqual(db.main(), 1)
                    fetch.assert_not_called()
                    self.assertIn("冲突", log.call_args.args[0])
                self.assertEqual(self._hashes(source), hashes)

    def test_new_hardlink_during_download_is_rechecked_before_raw_and_output(self):
        import sys

        source = self._study()
        hashes = self._hashes(source)
        for raw in (True, False):
            output = self.root / "out.shp"
            link = self.root / ("raw.json" if raw else "out.dbf")

            def fetch(**kwargs):
                link.hardlink_to(source.with_suffix(".prj"))
                return {"features": [], "metadata": {"diagnostics": {}}}, [], []

            argv = ["cli", "--shp", str(source), "--output", str(output)]
            if raw:
                argv.extend(["--save-raw", str(link)])
            with (
                patch.object(sys, "argv", argv),
                patch.object(db, "fetch_and_convert", side_effect=fetch),
                patch.object(db, "write_output") as write,
                patch("builtins.print") as log,
            ):
                self.assertEqual(db.main(), 1)
                self.assertIn("冲突", log.call_args.args[0])
                write.assert_not_called()
            self.assertEqual(self._hashes(source), hashes)
            link.unlink()

    def test_lock_parameter_changes_until_all_terminal_states(self):
        a = self.a
        before = a._current_bbox()
        with patch.object(gui.messagebox, "showinfo"), patch.object(gui.messagebox, "showerror"):
            for code, cancel in [(0, False), (1, False), (-15, True)]:
                a.set_running(True)
                a.process = Mock()
                a.cancel_requested = cancel
                a.set_box((1, 2, 3, 4))
                a._select_source("shp")
                a._select_preset("7 天前")
                a.coordinates["南"].set("0")
                a.jobs.set("8")
                a.shp_path.set("wrong.shp")
                a.shp_crs.set("EPSG:3857")
                self.assertEqual(a._current_bbox(), before)
                self.assertEqual(
                    (a.source_mode.get(), a.jobs.get(), a.shp_path.get(), a.shp_crs.get()), ("bbox", "1", "", "")
                )
                self.assertEqual(a.snapshot_preset.get(), "最新数据")
                a.events.put(("finished", (code, self.root / "out.json")))
                a._handle_events()
                a.jobs.set("2")
                self.assertEqual(a.jobs.get(), "2")
                a.jobs.set("1")

    def test_preview_sources_url_blocked_detection_and_source_switch_recovery(self):
        self.assertEqual(
            mv.tile_url("esri", 15, 27350, 13440),
            "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/15/13440/27350",
        )
        self.assertEqual(mv.tile_url("osm_de", 15, 27350, 13440), "https://tile.openstreetmap.de/15/27350/13440.png")
        self.assertEqual(mv.tile_url("opentopomap", 15, 27350, 13440), "https://a.tile.opentopomap.org/15/27350/13440.png")
        self.assertEqual(mv.tile_url("osm", 15, 27350, 13440), "https://tile.openstreetmap.org/15/27350/13440.png")

        # Fake-200 OSM blocked PNG must raise TileBlockedError instead of rendering as a map tile.
        blocked_bytes = b"simulated-osm-blocked-tile"
        blocked_hash = mv.hashlib.sha256(blocked_bytes).hexdigest()
        fake_response = Mock()
        fake_response.__enter__ = Mock(return_value=fake_response)
        fake_response.__exit__ = Mock(return_value=False)
        fake_response.read.return_value = blocked_bytes
        mv.fetch_tile.cache_clear()
        with (
            patch.object(mv, "OSM_BLOCKED_HASHES", frozenset({blocked_hash})),
            patch.object(mv, "urlopen", return_value=fake_response),
        ):
            with self.assertRaises(mv.TileBlockedError):
                mv.fetch_tile(("osm", 12, 3418, 1680))
        mv.fetch_tile.cache_clear()

        # Blocking OSM must set blocked flag without stalling a switch to Esri.
        layer = mv.Layer()
        layer.set_source("osm")
        with (
            patch.object(mv, "fetch_tile", side_effect=mv.TileBlockedError("403")),
            patch.object(mv.time, "sleep"),
            patch.object(mv.time, "time", return_value=100),
            patch.object(layer.pending, "get", side_effect=[(0, [("osm", 12, 3418, 1680)]), StopIteration]),
        ):
            with self.assertRaises(StopIteration):
                layer.run()
        self.assertTrue(layer.drain())
        self.assertTrue(layer.offline)
        self.assertTrue(layer.blocked)
        self.assertEqual(layer.resume, 160)

        canvas = Mock()
        canvas.view = mv.View(700, 450, (30.742, 120.48, 30.75, 120.49))
        canvas.online.get.return_value = True
        canvas.source.get.return_value = "osm"
        canvas.layer = layer
        canvas.bounds = None
        canvas.bbox.return_value = (0, 0, 10, 10)
        with patch.object(mv, "Image", object()):
            mv.Map.draw(canvas, request=False)
        self.assertIn("403", canvas.create_text.call_args.kwargs["text"])

        layer.set_source("esri")
        self.assertEqual(layer.resume, 0)
        self.assertFalse(layer.offline)
        self.assertFalse(layer.blocked)

    def test_irregular_polygon_wkt_cli_clip_and_switch_confirmation(self):
        # Triangle polygon: (120.0, 30.0) -> (120.04, 30.0) -> (120.0, 30.04)
        wkt, bounds, rings = tm.polygon_wkt([(120.0, 30.0), (120.04, 30.0), (120.0, 30.04)])
        self.assertEqual(bounds, (30.0, 120.0, 30.04, 120.04))
        self.assertEqual(len(rings), 1)
        # Self-intersecting bowtie polygon must be rejected.
        with self.assertRaisesRegex(ValueError, "invalid|self-intersecting"):
            tm.polygon_wkt([(120.0, 30.0), (120.04, 30.04), (120.04, 30.0), (120.0, 30.04)])

        a = self.a
        a.set_polygon(wkt, bounds, rings)
        self.assertEqual(a.source_mode.get(), "polygon")
        self.assertEqual(a._basemap_bbox(), bounds)
        # Re-boxing in polygon mode must ask confirmation before dropping clip boundary.
        with patch.object(gui.messagebox, "askyesno", return_value=False):
            a.set_box((30.0, 120.0, 30.01, 120.01))
            self.assertEqual(a.source_mode.get(), "polygon")

        # Real cached CLI run with --polygon must clip out a building outside the triangle but inside its bbox.
        a.tile_size.set("0")
        a.cache_dir.set("poly_cache")
        a.endpoints.set("http://127.0.0.1:1")
        a.retries.set("0")
        a.output_path.set("poly_out/buildings.geojson")
        inside_bldg = {
            "type": "way",
            "id": 101,
            "tags": {"building": "yes"},
            "geometry": [
                {"lon": x, "lat": y}
                for x, y in [(120.005, 30.005), (120.005, 30.01), (120.01, 30.01), (120.01, 30.005), (120.005, 30.005)]
            ],
        }
        outside_in_bbox_bldg = {
            "type": "way",
            "id": 102,
            "tags": {"building": "yes"},
            "geometry": [
                {"lon": x, "lat": y}
                for x, y in [(120.03, 30.03), (120.03, 30.035), (120.035, 30.035), (120.035, 30.03), (120.03, 30.03)]
            ],
        }
        db.write_cached_response(
            self.root / "poly_cache",
            db.cache_key(list(bounds), None),
            {"elements": [inside_bldg, outside_in_bbox_bldg]},
        )
        plan = a._plan(True)
        self.assertIn("--polygon", plan.argv)
        utf8_env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
        res = subprocess.run(
            [*plan.argv, "--progress-json"],
            cwd=plan.cwd,
            env=utf8_env,
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=20,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads((self.root / "poly_out/buildings.geojson").read_text(encoding="utf-8"))
        self.assertEqual(len(data["features"]), 1)
        self.assertEqual(data["features"][0]["properties"]["osm_id"], 101)

    def test_building_vector_preview_extraction_cap_and_stale_discard(self):
        geojson = {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "properties": {"osm_id": 1},
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [
                            [[120.48, 30.74], [120.481, 30.74], [120.481, 30.741], [120.48, 30.741], [120.48, 30.74]],
                            [[120.4802, 30.7402], [120.4804, 30.7402], [120.4804, 30.7404], [120.4802, 30.7404], [120.4802, 30.7402]],
                        ],
                    },
                }
            ],
        }
        rings, total, shown = mv.extract_building_rings(geojson)
        self.assertEqual((total, shown), (1, 1))
        self.assertEqual([h for h, _ in rings], [False, True])

        a = self.a
        a.estimate = Mock()
        a.preview_canvas = Mock()
        a.tile_size.set("0.001")  # Exceeds 4-tile preview cap
        a.preview_buildings()
        self.assertIn("预览上限为 4 块", a.estimate.configure.call_args.kwargs["text"])

        # Stale preview result must be ignored; matching generation updates canvas.
        a.tile_size.set("0.05")
        a._building_preview_gen = 5
        a.events.put(("building_preview", (4, rings, 1, 1, "")))
        a._handle_events()
        a.preview_canvas.set_buildings.assert_not_called()
        a.events.put(("building_preview", (5, rings, 1, 1, "")))
        a._handle_events()
        a.preview_canvas.set_buildings.assert_called_once()
        self.assertIn("1 栋建筑", a.preview_canvas.set_buildings.call_args.args[1])

    def test_preview_and_download_mutual_exclusion_and_error_recovery(self):
        a = self.a
        a.estimate = Mock()
        a.preview_canvas = Mock()
        a.preview_buildings_btn = Mock()
        a.clear_buildings_btn = Mock()

        # Preview active must block both building & basemap downloads, even after clearing display.
        started = threading.Event()
        release = threading.Event()

        def slow_fetch(**kwargs):
            started.set()
            release.wait(3)
            raise MemoryError()  # Empty str(exc) must report failure, never "empty result"

        with (
            patch.object(db, "fetch_and_convert", side_effect=slow_fetch),
            patch.object(gui.messagebox, "showinfo") as info,
            patch.object(gui.threading, "Thread", wraps=threading.Thread),
        ):
            a.preview_buildings()
            self.assertTrue(started.wait(3))
            self.assertTrue(a._building_preview_busy)
            # Clearing display must NOT release the in-flight worker lock.
            a.clear_building_preview()
            self.assertTrue(a._building_preview_busy)
            with patch.object(a, "_run_download") as run_dl:
                a._start_download()
                run_dl.assert_not_called()
            with patch.object(a, "_run_basemap") as run_bm:
                a._start_basemap_download()
                run_bm.assert_not_called()
            self.assertGreaterEqual(info.call_count, 2)
            release.set()
            # Drain until worker finishes and releases lock.
            deadline = db.time.monotonic() + 3
            while a._building_preview_busy and db.time.monotonic() < deadline:
                a._handle_events()
                db.time.sleep(0.01)
            self.assertFalse(a._building_preview_busy)

        # MemoryError() with matching gen must log failure with class name, never "暂无".
        a._building_preview_gen = 9
        sig = a._preview_signature()
        a._building_preview_active = 1
        a.events.put(("building_preview", (9, sig, False, (), 0, 0, "MemoryError")))
        a._handle_events()
        self.assertEqual(a._building_preview_active, 0)
        self.assertIn("MemoryError", a._write_log.call_args.args[0])
        self.assertNotIn("暂无", a._write_log.call_args.args[0])

        # Thread.start failure must recover active count and button cleanly.
        with patch.object(gui.threading.Thread, "start", side_effect=RuntimeError("no threads")):
            a.preview_buildings()
            a._handle_events()
        self.assertEqual(a._building_preview_active, 0)
        self.assertEqual(a.preview_buildings_btn.configure.call_args.kwargs["state"], "normal")

        # Span cap must still block tile_size=0 over a huge area.
        a.tile_size.set("0")
        a.coordinates["北"].set("31.5")
        a.preview_buildings()
        self.assertIn("0.12°", a.estimate.configure.call_args.kwargs["text"])

    def test_shp_switch_away_to_polygon_and_back_reloads_and_signature_tracks_endpoints(self):
        path = self.root / "area.shp"
        with shapefile.Writer(str(path)) as f:
            f.field("id", "C")
            f.poly([[(120.0, 30.0), (120.01, 30.0), (120.01, 30.01), (120.0, 30.01), (120.0, 30.0)]])
            f.record("1")
        path.with_suffix(".prj").write_text(db.CRS.from_epsg(4326).to_wkt(), encoding="utf-8")

        a = self.a
        a.estimate = Mock()
        a.preview_canvas = Mock()
        a.shp_path.set(str(path))
        a._select_source("shp")
        launches = []
        with patch.object(gui.threading, "Thread", side_effect=lambda **kw: Mock(start=lambda: launches.append(kw))):
            a._refresh_preview()
            self.assertEqual(len(launches), 1)
            first_key, first_gen = launches[0]["args"]
            a._select_source("polygon")
            # Deliver original SHP result while on polygon -> must be discarded.
            a.events.put(("shape", (first_gen, first_key, ((30.0, 120.0, 30.01, 120.01), []))))
            a._handle_events()
            # Switching back to the same SHP must start a fresh load (count == 2).
            a._select_source("shp")
            a._refresh_preview()
            self.assertEqual(len(launches), 2)

        # Changing endpoints / cache_dir / refresh_cache must invalidate building preview signature.
        a._select_source("bbox")
        a._building_preview_key = a._preview_signature()
        a.endpoints.set("https://example.invalid/api")
        a._refresh_preview()
        self.assertIsNone(a._building_preview_key)
        # Stale callback with outdated signature must not paint.
        old_sig = a._preview_signature()
        a._building_preview_gen = 3
        a._building_preview_active = 1
        a.cache_dir.set("my_cache")
        a.preview_canvas.set_buildings.reset_mock()
        a.events.put(("building_preview", (3, old_sig, True, [(False, ((0, 0), (1, 0), (1, 1)))], 1, 1, "")))
        a._handle_events()
        a.preview_canvas.set_buildings.assert_not_called()

    def test_polygon_double_click_right_drag_and_empty_cli_polygon(self):
        # Double-click release must not append a stray point after polygon finishes; 1px right-drag must not undo.
        from types import SimpleNamespace as NS

        canvas = object.__new__(mv.Map)
        canvas.select = Mock()
        canvas.notice = Mock()
        finished = []
        canvas.select_polygon = lambda wkt, b, r: (finished.append(wkt), canvas.mode.set("浏览"))
        canvas.mode = Mock()
        mode_val = ["多边形"]
        canvas.mode.get = lambda: mode_val[0]
        canvas.mode.set = lambda v: mode_val.__setitem__(0, v)
        canvas.locked = False
        canvas.start = (0, 0)
        canvas._right_origin = (0, 0)
        canvas._pan_last = (0, 0)
        canvas._action = "none"
        canvas._right_dragged = False
        canvas.draft_points = []
        canvas._cursor_geo = None
        canvas.view = mv.View(600, 400, (30.0, 120.0, 30.1, 120.1))
        canvas.bounds = (30.0, 120.0, 30.1, 120.1)
        canvas.rings = []
        canvas.focus_set = Mock()
        canvas.delete = Mock()
        canvas.draw = Mock()
        canvas.create_rectangle = Mock()

        for x, y in [(100, 100), (220, 100), (220, 220)]:
            ev = NS(x=x, y=y, state=0)
            canvas.press(ev)
            canvas.release(ev)
        self.assertEqual(len(canvas.draft_points), 3)
        # Right-drag 20 steps of 1px each must pan, NOT undo a vertex.
        canvas.right_press(NS(x=300, y=200))
        for step in range(1, 21):
            canvas.right_drag(NS(x=300 + step, y=200))
        canvas.right_release(NS(x=320, y=200))
        self.assertEqual(len(canvas.draft_points), 3)
        # Simulated Aqua Tk double-click sequence: press -> double_click -> release.
        ev = NS(x=220, y=220, state=0)
        canvas.press(ev)
        canvas.double_click(ev)
        canvas.release(ev)
        self.assertEqual(len(finished), 1)
        self.assertEqual(canvas.draft_points, [])

        # Empty --polygon "" must exit cleanly with code 1, not TypeError.
        with patch.object(sys, "argv", ["cli", "--polygon", "", "--output", str(self.root / "z.geojson")]):
            with patch("builtins.print"):
                self.assertEqual(db.main(), 1)
        # Antimeridian polygon must be rejected.
        with self.assertRaisesRegex(ValueError, "日界线"):
            tm.polygon_wkt([(179.0, 10.0), (-179.0, 10.0), (-179.0, 12.0)])

    def test_concurrent_tile_backoff_never_shrinks_and_preserves_blocked_reason(self):
        layer = mv.Layer()
        layer.set_source("osm")
        with patch.object(mv.time, "time", return_value=100):
            layer._record_error("osm", 600, False)  # 429 Retry-After: 600 -> 700
            self.assertEqual(layer.resume, 700)
            layer._record_error("osm", 30, False)  # concurrent OSError -> must NOT shrink to 130
            self.assertEqual(layer.resume, 700)
            layer._record_error("osm", 60, True)  # 403 blocked -> keeps 700 AND sets blocked
            self.assertEqual(layer.resume, 700)
            layer.set_source("esri")
            self.assertEqual(layer.resume, 0)
            self.assertFalse(layer.blocked)
            layer.set_source("osm")
            self.assertEqual(layer.resume, 700)
            self.assertTrue(layer.blocked)
            with patch.object(mv.time, "sleep"):
                outcome = layer._fetch_one(layer.generation, ("osm", 12, 3418, 1680))
            self.assertEqual(outcome, (None, "blocked"))
        layer.close()

    def test_map_direct_polygon_completion_reloads_shp_and_scheduler_closes_cleanly(self):
        # Blocker 1 regression: SHP load in flight -> map finishes polygon via set_polygon() -> old SHP event -> back to SHP reloads!
        path = self.root / "direct.shp"
        with shapefile.Writer(str(path)) as f:
            f.field("id", "C")
            f.poly([[(120.0, 30.0), (120.01, 30.0), (120.01, 30.01), (120.0, 30.01), (120.0, 30.0)]])
            f.record("1")
        path.with_suffix(".prj").write_text(db.CRS.from_epsg(4326).to_wkt(), encoding="utf-8")

        a = self.a
        a.estimate = Mock()
        a.preview_canvas = Mock()
        a.shp_path.set(str(path))
        a._select_source("shp")
        launches = []
        with patch.object(gui.threading, "Thread", side_effect=lambda **kw: Mock(start=lambda: launches.append(kw))):
            a._refresh_preview()
            self.assertEqual(len(launches), 1)
            first_key, first_gen = launches[0]["args"]
            wkt, pbounds, prings = tm.polygon_wkt([(120.0, 30.0), (120.02, 30.0), (120.0, 30.02)])
            # Direct map callback (NOT sidebar switch!)
            a.set_polygon(wkt, pbounds, prings)
            # Deliver original SHP result while on polygon -> must be discarded.
            a.events.put(("shape", (first_gen, first_key, ((30.0, 120.0, 30.01, 120.01), []))))
            a._handle_events()
            # Return to the same SHP via sidebar -> MUST start a fresh 2nd load!
            a._select_source("shp")
            a._refresh_preview()
            self.assertEqual(len(launches), 2)

        # Blocker 2 regression: 4 barrier-synced OSM requests (1 fails, 3 block) -> switch to Esri -> close with queued futures -> worker exits!
        layer = mv.Layer()
        layer.set_source("osm")
        osm_barrier = threading.Barrier(4)
        release = threading.Event()
        esri_entered = threading.Event()

        def fake_fetch(key):
            if key[0] == "osm":
                osm_barrier.wait(3)
                if key[2] == 0:
                    raise OSError("boom")
                release.wait(3)
                return object()
            esri_entered.set()
            release.wait(3)
            return object()

        with patch.object(mv, "fetch_tile", side_effect=fake_fetch), patch.object(mv.time, "sleep"):
            layer.request([("osm", 12, i, 0) for i in range(4)])
            # Wait until OSM fails and queues offline result.
            deadline = db.time.monotonic() + 3
            while layer.results.empty() and db.time.monotonic() < deadline:
                db.time.sleep(0.01)
            layer.set_source("esri")
            layer.request([("esri", 12, i, 0) for i in range(4)])
            self.assertTrue(esri_entered.wait(3))
            layer.close()
            release.set()
            layer.worker.join(timeout=2.0)
            self.assertFalse(layer.worker.is_alive())

        # Polish checks: 30.0 -> 30.12 span tolerance, strict max_points_per_ring=200, forged event cannot unlock active task.
        import math as _math
        for npts in (201, 399, 400, 1000):
            angles = [2 * _math.pi * i / (npts - 1) for i in range(npts - 1)]
            ring = [[120.0 + 0.001 * _math.cos(t), 30.0 + 0.001 * _math.sin(t)] for t in angles]
            ring.append(ring[0])
            out_rings, total, shown = mv.extract_building_rings(
                {"features": [{"geometry": {"type": "Polygon", "coordinates": [ring]}}]}, max_points_per_ring=200
            )
            self.assertEqual((total, shown), (1, 1))
            self.assertLessEqual(len(out_rings[0][1]), 200)
            self.assertTrue(db.Polygon(out_rings[0][1]).is_valid)

        # Concave L-shape (401 pts with dense top edge) must stay topologically valid after simplification.
        dense_top = [[120.0 + 0.0002 * i / 390, 30.0004] for i in range(391)]
        l_ring = [
            [120.0, 30.0],
            [120.0006, 30.0],
            [120.0006, 30.0002],
            [120.0002, 30.0002],
            *reversed(dense_top),
            [120.0, 30.0],
        ]
        self.assertTrue(db.Polygon(l_ring).is_valid)
        l_rings, l_total, l_shown = mv.extract_building_rings(
            {"features": [{"geometry": {"type": "Polygon", "coordinates": [l_ring]}}]}, max_points_per_ring=200
        )
        self.assertEqual((l_total, l_shown), (1, 1))
        self.assertLessEqual(len(l_rings[0][1]), 200)
        self.assertTrue(db.Polygon(l_rings[0][1]).is_valid)

        # Atomic per-building point budget: never drop a hole on the last building, and shown == exact drawn count!
        holed_feat = {
            "geometry": {
                "type": "Polygon",
                "coordinates": [
                    [[120.0, 30.0], [120.004, 30.0], [120.004, 30.004], [120.0, 30.004], [120.0, 30.0]],
                    [[120.001, 30.001], [120.003, 30.001], [120.003, 30.003], [120.001, 30.003], [120.001, 30.001]],
                ],
            }
        }
        # Each holed feature uses 10 points (5 outer + 5 inner). Budget 25 allows exactly 2 full buildings (20 pts), NOT 2.5!
        b_rings, b_total, b_shown = mv.extract_building_rings({"features": [holed_feat] * 5}, max_total_points=25)
        self.assertEqual((b_total, b_shown), (5, 2))
        self.assertEqual(len(b_rings), 4)
        self.assertEqual(sum(1 for hole, _ in b_rings if hole), 2)

        # Cross-generation concurrency cap: 4->1 NEVER launches a 5th concurrent request; 1->4 NEVER stalls scheduler!
        cap_layer = mv.Layer()
        cap_layer.set_source("esri")
        active_now = 0
        peak_active = 0
        active_lock = threading.Lock()
        first_four = threading.Barrier(4)
        unblock_old = threading.Event()
        fifth_entered = threading.Event()

        def cap_fetch(key):
            nonlocal active_now, peak_active
            with active_lock:
                active_now += 1
                peak_active = max(peak_active, active_now)
            try:
                if key[2] < 4:
                    first_four.wait(3)
                    unblock_old.wait(3)
                else:
                    fifth_entered.set()
                return object()
            finally:
                with active_lock:
                    active_now -= 1

        with patch.object(mv, "fetch_tile", side_effect=cap_fetch), patch.object(mv.time, "sleep"):
            cap_layer.request([("esri", 15, i, 0) for i in range(4)])
            # Wait until all 4 slots are occupied.
            deadline = db.time.monotonic() + 3
            while peak_active < 4 and db.time.monotonic() < deadline:
                db.time.sleep(0.01)
            # Switch to 1 new tile while all 4 old slots are occupied -> must NOT exceed 4 concurrent!
            cap_layer.request([("esri", 15, 99, 0)])
            self.assertFalse(fifth_entered.wait(0.2))
            self.assertEqual(peak_active, 4)
            unblock_old.set()
            self.assertTrue(fifth_entered.wait(2.0))
            cap_layer.close()
            cap_layer.worker.join(timeout=2.0)
            self.assertFalse(cap_layer.worker.is_alive())

        # Reverse 1->4: blocking 1 tile must NOT prevent 3 more slots from starting immediately on switch!
        rev_layer = mv.Layer()
        rev_layer.set_source("esri")
        one_entered = threading.Event()
        unblock_one = threading.Event()
        new_entered = []
        new_event = threading.Event()

        def rev_fetch(key):
            if key[2] == 0:
                one_entered.set()
                unblock_one.wait(3)
                return object()
            new_entered.append(key[2])
            if len(new_entered) >= 3:
                new_event.set()
            return object()

        with patch.object(mv, "fetch_tile", side_effect=rev_fetch), patch.object(mv.time, "sleep"):
            rev_layer.request([("esri", 15, 0, 0)])
            self.assertTrue(one_entered.wait(2.0))
            rev_layer.request([("esri", 15, i, 0) for i in range(1, 5)])
            self.assertTrue(new_event.wait(2.0))
            rev_layer.close()
            unblock_one.set()
            rev_layer.worker.join(timeout=2.0)
            self.assertFalse(rev_layer.worker.is_alive())

        a._select_source("bbox")
        a.tile_size.set("0.06")
        for var, val in zip(a.coordinates.values(), ("30.0", "120.0", "30.12", "120.12")):
            var.set(val)
        with patch.object(gui.threading, "Thread", side_effect=lambda **kw: Mock(start=lambda: None)):
            a.preview_buildings()
        self.assertEqual(a._building_preview_active, 1)
        active_id = a._building_preview_task_id
        # Forged event with different gen must NOT decrement active count!
        a.events.put(("building_preview", (active_id - 1, a._preview_signature(), False, (), 0, 0, "forged")))
        a._handle_events()
        self.assertEqual(a._building_preview_active, 1)
        a.events.put(("building_preview", (active_id, a._preview_signature(), True, (), 0, 0, "")))
        a._handle_events()
        self.assertEqual(a._building_preview_active, 0)
