import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import tiffgetter_adapter as adapter
from test_download_buildings import write_invalid_study_area

DIAGNOSTICS = {
    "invalid_geometry": 0,
    "incomplete_relation": 0,
    "non_polygon": 0,
    "duplicate_member_way": 0,
    "unsupported_element": 0,
    "filtered_elements": 0,
}


def sample_data() -> dict:
    """构造包含一个 Polygon 要素的模拟下载结果。"""
    return {
        "type": "FeatureCollection",
        "metadata": {
            "diagnostics": dict(DIAGNOSTICS),
            "query_bbox_wgs84_south_west_north_east": [30.0, 120.0, 30.2, 120.2],
        },
        "features": [
            {
                "type": "Feature",
                "properties": {"osm_id": 1},
                "geometry": {"type": "Polygon", "coordinates": [[[120.0, 30.0], [120.1, 30.0], [120.1, 30.1], [120.0, 30.1], [120.0, 30.0]]]},
            }
        ],
    }


def fake_fetch_and_convert(**kwargs):
    """模拟下载：调用一次进度回调并返回固定数据、分块与原始响应。"""
    on_progress = kwargs.get("on_progress")
    if on_progress is not None:
        on_progress("[tile 1/1] south=30.0 west=120.0 north=30.2 east=120.2")
    return sample_data(), [[30.0, 120.0, 30.2, 120.2]], [{"elements": []}]


def empty_data() -> dict:
    """构造不含任何要素的模拟下载结果。"""
    return {
        "type": "FeatureCollection",
        "metadata": {
            "diagnostics": dict(DIAGNOSTICS),
            "query_bbox_wgs84_south_west_north_east": [30.0, 120.0, 30.2, 120.2],
        },
        "features": [],
    }


def fake_fetch_and_convert_empty(**kwargs):
    """模拟下载：调用一次进度回调并返回空要素数据、分块与原始响应。"""
    on_progress = kwargs.get("on_progress")
    if on_progress is not None:
        on_progress("[tile 1/1] south=30.0 west=120.0 north=30.2 east=120.2")
    return empty_data(), [[30.0, 120.0, 30.2, 120.2]], [{"elements": []}]


def valid_request(root: str, request_id: str = "demo-1") -> dict:
    """构造一份合法请求，输出根目录由调用方指定。"""
    return {
        "schema_version": "1.0",
        "request_id": request_id,
        "aoi": {"mode": "bbox", "bbox": [30.0, 120.0, 30.2, 120.2]},
        "output": {"root": root, "formats": ["geojson"]},
    }


class TiffGetterAdapterTests(unittest.TestCase):
    def test_strict_integer_options(self):
        with self.assertRaises(ValueError):
            adapter.parse_request({**valid_request("out"), "options": None})
        for field in ("jobs", "max_tiles", "timeout", "deadline", "retries"):
            for value in (True, 1.0, "1", None):
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    adapter.parse_request({**valid_request("out"), "options": {field: value}})

    def test_finite_numbers_endpoints_and_boolean_options(self):
        for value in (False, "0", float("nan"), float("inf"), -float("inf"), 10**400):
            with self.subTest(value=value), self.assertRaises(ValueError):
                adapter.parse_request({**valid_request("out"), "options": {"tile_size": value}})
            with self.subTest(value=value), self.assertRaises(ValueError):
                adapter.parse_request({**valid_request("out"), "aoi": {"mode": "bbox", "bbox": [value, 0, 1, 1]}})
        for endpoints in (["a", ""], ["  "], [42], [None], "a"):
            with self.assertRaises(ValueError):
                adapter.parse_request({**valid_request("out"), "options": {"endpoints": endpoints}})
        for flag in (0, 1, "true", None):
            with self.assertRaises(ValueError):
                adapter.parse_request({**valid_request("out"), "options": {"refresh_cache": flag}})
        config = adapter.parse_request({**valid_request("out"), "options": {"refresh_cache": True, "tile_size": 0, "endpoints": [" https://a.example/api "]}})
        self.assertIs(config["refresh_cache"], True)
        self.assertEqual(config["endpoints"], ("https://a.example/api",))

    def test_invalid_endpoint_urls_rejected_before_running(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(adapter, "run_request") as run:
            root = Path(directory)
            request, result = root / "request.json", root / "result.json"
            payload = valid_request(str(root / "out"))
            for url in ("not-a-url", "ftp://host", "http:///api", "https://:80", "https://a:bad", "http://a:70000", "http://[bad", "http://bad host"):
                with self.subTest(url=url):
                    payload["options"] = {"endpoints": ["https://valid.example", url]}
                    request.write_text(json.dumps(payload), encoding="utf-8")
                    self.assertEqual(adapter.main(["--request", str(request), "--result", str(result)]), 2)
                    self.assertEqual(json.loads(result.read_text(encoding="utf-8"))["exit_code"], 2)
            run.assert_not_called()
            payload["options"] = {"endpoints": []}
            self.assertEqual(adapter.parse_request(payload)["endpoints"], adapter.downloader.DEFAULT_ENDPOINTS)
            payload["options"] = {"endpoints": ["http://[::1]:8080/api"]}
            self.assertEqual(adapter.parse_request(payload)["endpoints"], ("http://[::1]:8080/api",))

    def test_endpoint_controls_and_empty_labels_return_2_before_network(self):
        invalid = ["http://a..b/api", "http://./api", "http://../api", "https://.host/api", "https://a../api"]
        for code in (*range(32), 127):
            control = chr(code)
            invalid.extend([control + "http://a/api", "http://a/ap" + control + "i", "http://a/api" + control])
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(adapter.downloader, "fetch_and_convert") as fetch:
            root = Path(directory)
            request, result = root / "request.json", root / "result.json"
            payload = valid_request(str(root / "out"))
            for url in invalid:
                with self.subTest(url=url):
                    payload["options"] = {"endpoints": [url]}
                    request.write_text(json.dumps(payload), encoding="utf-8")
                    self.assertEqual(adapter.main(["--request", str(request), "--result", str(result)]), 2)
                    self.assertEqual(json.loads(result.read_text(encoding="utf-8"))["exit_code"], 2)
            fetch.assert_not_called()

    def test_c1_controls_rejected_before_stripping_and_network(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(adapter.downloader, "fetch_and_convert") as fetch:
            root = Path(directory)
            request, result = root / "request.json", root / "result.json"
            payload = valid_request(str(root / "out"))
            for code in range(0x80, 0xA0):
                url = "https://example.org/api" + chr(code)
                with self.subTest(code=code):
                    payload["options"] = {"endpoints": [url]}
                    request.write_text(json.dumps(payload), encoding="utf-8")
                    self.assertEqual(adapter.main(["--request", str(request), "--result", str(result)]), 2)
                    self.assertEqual(json.loads(result.read_text(encoding="utf-8"))["exit_code"], 2)
            fetch.assert_not_called()

    def test_valid_local_ip_and_rooted_endpoint_names(self):
        urls = ["http://localhost/api", "http://127.0.0.1:8080", "https://[::1]:443/api", "https://host.example./api"]
        config = adapter.parse_request({**valid_request("out"), "options": {"endpoints": urls}})
        self.assertEqual(config["endpoints"], tuple(urls))

    def test_invalid_shp_writes_failure_result(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(adapter, "run_request") as run:
            root = Path(directory)
            path, request, result = root / "bowtie.shp", root / "request.json", root / "result.json"
            write_invalid_study_area(path)
            payload = valid_request(str(root / "out"))
            payload["aoi"] = {"mode": "shp", "path": str(path)}
            request.write_text(json.dumps(payload), encoding="utf-8")
            self.assertEqual(adapter.main(["--request", str(request), "--result", str(result)]), 2)
            record = json.loads(result.read_text(encoding="utf-8"))
            self.assertEqual((record["status"], record["exit_code"]), ("failed", 2))
            self.assertIn(str(path), record["detail"])
            run.assert_not_called()

    def test_failure_contract_for_event_file_crs_and_tile_limit(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(adapter, "run_request") as run:
            root = Path(directory)
            request, result, events = root / "request.json", root / "result.json", root / "events"
            payload = valid_request(str(root / "out"))
            for extra, code in (({}, 4), ({"aoi": {"mode": "shp", "path": "test.shp"}}, 2), ({"options": {"max_tiles": 1}}, 2)):
                request.write_text(json.dumps({**payload, **extra}), encoding="utf-8")
                argv = ["--request", str(request), "--result", str(result), "--events", str(root if code == 4 else events)]
                with self.subTest(extra=extra), mock.patch.object(adapter.downloader, "load_study_area", side_effect=RuntimeError("bad CRS")):
                    self.assertEqual(adapter.main(argv), code)
                    record = json.loads(result.read_text(encoding="utf-8"))
                    self.assertEqual((record["status"], record["exit_code"]), ("failed", code))
                    self.assertTrue(record["detail"])
                    self.assertEqual(record["request_id"], payload["request_id"])
                    if code == 2:
                        self.assertEqual(json.loads(events.read_text(encoding="utf-8").splitlines()[-1])["item"]["exit_code"], 2)
            run.assert_not_called()

    def test_events_closed_if_failure_summary_cannot_be_written(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(adapter, "EventWriter") as writer:
            result = Path(directory) / "result.json"
            writer.return_value.emit.side_effect = OSError("full")
            self.assertEqual(adapter.main(["--request", str(result), "--result", str(result)]), 4)
            writer.return_value.close.assert_called_once()
            self.assertEqual(json.loads(result.read_text(encoding="utf-8"))["detail"], "full")

    def test_run_request_success_writes_assets_and_events(self):
        """成功请求应写出数据、元数据，并产生 log、progress 与 run_summary 事件。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary = Path(temporary_directory)
            config = adapter.parse_request(valid_request(str(temporary / "out")))
            events_path = temporary / "events.ndjson"
            events = adapter.EventWriter(events_path)
            with mock.patch.object(adapter.downloader, "fetch_and_convert", side_effect=fake_fetch_and_convert):
                result = adapter.run_request(config, events, "2026-01-01T00:00:00+00:00")
            events.close()
            self.assertEqual(result["exit_code"], 0)
            self.assertEqual(result["status"], "success")
            item = result["items"][0]
            self.assertTrue(Path(item["assets"]["geojson"]).exists())
            self.assertTrue(Path(item["assets"]["metadata"]).exists())
            self.assertEqual(item["feature_count"], 1)
            self.assertEqual(item["diagnostics"], DIAGNOSTICS)
            self.assertEqual(item["bounds"], {"min_lon": 120.0, "min_lat": 30.0, "max_lon": 120.2, "max_lat": 30.2})
            records = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()]
            self.assertTrue(all(record["sequence"] == index for index, record in enumerate(records, start=1)))
            event_types = [record["type"] for record in records]
            self.assertIn("log", event_types)
            self.assertIn("progress", event_types)
            self.assertIn("run_summary", event_types)

    def test_run_request_writes_all_formats_for_empty_features(self):
        """空要素请求应返回成功，并写出 geojson、shp、gpkg 与 metadata 四个文件。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary = Path(temporary_directory)
            payload = valid_request(str(temporary / "out"), "empty-1")
            payload["output"]["formats"] = ["geojson", "shp", "gpkg"]
            config = adapter.parse_request(payload)
            events = adapter.EventWriter(None)
            with mock.patch.object(adapter.downloader, "fetch_and_convert", side_effect=fake_fetch_and_convert_empty):
                result = adapter.run_request(config, events, "2026-01-01T00:00:00+00:00")
            events.close()
            self.assertEqual(result["exit_code"], 0)
            self.assertEqual(result["status"], "success")
            assets = result["items"][0]["assets"]
            for name in ("geojson", "shp", "gpkg", "metadata"):
                self.assertTrue(Path(assets[name]).exists(), name)
            self.assertEqual(result["items"][0]["feature_count"], 0)

    def test_parse_request_defaults_formats_to_geojson(self):
        """省略 output.formats 时应默认只输出 GeoJSON。"""
        payload = {"schema_version": "1.0", "request_id": "demo-1", "aoi": {"mode": "bbox", "bbox": [30.0, 120.0, 30.2, 120.2]}, "output": {"root": "data/output/buildings"}}
        config = adapter.parse_request(payload)
        self.assertEqual(config["formats"], ["geojson"])

    def test_main_writes_geojson_when_formats_omitted(self):
        """省略 output.formats 的命令行请求应返回 0 并写出 buildings.geojson。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary = Path(temporary_directory)
            payload = {"schema_version": "1.0", "request_id": "default-1", "aoi": {"mode": "bbox", "bbox": [30.0, 120.0, 30.2, 120.2]}, "output": {"root": str(temporary / "out")}}
            request_path = temporary / "request.json"
            request_path.write_text(json.dumps(payload), encoding="utf-8")
            result_path = temporary / "result.json"
            with mock.patch.object(adapter.downloader, "fetch_and_convert", side_effect=fake_fetch_and_convert):
                exit_code = adapter.main(["--request", str(request_path), "--result", str(result_path)])
            self.assertEqual(exit_code, 0)
            self.assertTrue((temporary / "out" / "buildings.geojson").exists())
            result = json.loads(result_path.read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "success")

    def test_main_reports_exit_code_2_when_aoi_missing(self):
        """缺少 aoi 的请求应返回退出码 2，并写出失败结果。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary = Path(temporary_directory)
            payload = {"schema_version": "1.0", "request_id": "bad-1", "output": {"root": str(temporary / "out"), "formats": ["geojson"]}}
            request_path = temporary / "request.json"
            request_path.write_text(json.dumps(payload), encoding="utf-8")
            result_path = temporary / "result.json"
            exit_code = adapter.main(["--request", str(request_path), "--result", str(result_path)])
            result = json.loads(result_path.read_text(encoding="utf-8"))
        self.assertEqual(exit_code, 2)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["exit_code"], 2)
        self.assertEqual(result["items"], [])
        self.assertIn("aoi", result["detail"])

    def test_main_reports_exit_code_4_when_output_root_is_a_file(self):
        """输出根目录指向已存在文件时应返回退出码 4，并写出失败结果。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary = Path(temporary_directory)
            blocker = temporary / "blocker"
            blocker.write_text("x", encoding="utf-8")
            request_path = temporary / "request.json"
            request_path.write_text(json.dumps(valid_request(str(blocker), "fail-1")), encoding="utf-8")
            result_path = temporary / "result.json"
            with mock.patch.object(adapter.downloader, "fetch_and_convert", side_effect=fake_fetch_and_convert):
                exit_code = adapter.main(["--request", str(request_path), "--result", str(result_path)])
            result = json.loads(result_path.read_text(encoding="utf-8"))
        self.assertEqual(exit_code, 4)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["exit_code"], 4)

    def test_main_success_via_cli_files(self):
        """命令行入口应写出可解析的结果文件并返回 0。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary = Path(temporary_directory)
            request_path = temporary / "request.json"
            request_path.write_text(json.dumps(valid_request(str(temporary / "out"), "cli-1")), encoding="utf-8")
            result_path = temporary / "result.json"
            with mock.patch.object(adapter.downloader, "fetch_and_convert", side_effect=fake_fetch_and_convert):
                exit_code = adapter.main(["--request", str(request_path), "--result", str(result_path)])
            self.assertEqual(exit_code, 0)
            self.assertTrue(result_path.exists())
            result = json.loads(result_path.read_text(encoding="utf-8"))
        self.assertEqual(result["request_id"], "cli-1")
        self.assertEqual(result["status"], "success")


if __name__ == "__main__":
    unittest.main()
