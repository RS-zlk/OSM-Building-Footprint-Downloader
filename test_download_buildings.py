import http.client
import io
import json
import os
import random
import sqlite3
import tempfile
import time
import unittest
from email.message import Message
from itertools import combinations, permutations, product
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError, URLError

import shapefile
from shapely.errors import GEOSException
from shapely.geometry import MultiPolygon, Polygon, box, mapping, shape

import download_buildings as app


def ring(low=0, high=4):
    return [{"lon": x, "lat": y} for x, y in box(low, low, high, high).exterior.coords]


def ring_splits(points):
    """Whole ring and all choices of two or more cut vertices, with alternating directions."""
    yield [points]
    cycle = points[:-1] * 2
    n = len(points) - 1
    for count in range(2, n + 1):
        for cuts in combinations(range(n), count):
            ends = (*cuts[1:], cuts[0] + n)
            yield [cycle[start:end + 1][::-1 if i % 2 else 1] for i, (start, end) in enumerate(zip(cuts, ends))]


def double_contact_cases(role, origin, scale):
    """Reference rings meet at A and B, with no common edge or interior."""
    x0, y0 = origin
    def xy(x, y):
        return x0 + x * scale, y0 + y * scale

    paths = [[xy(2, 5), xy(5, h), xy(8, 5)] for h in (1, 3, 7, 9)]
    closed = [paths[i] + paths[i + 1][-2::-1] for i in (0, 2)]
    pair = MultiPolygon([Polygon(points) for points in closed])
    shell = box(*xy(0, 0), *xy(10, 10))
    expected = pair if role == "outer" else shell.difference(pair)

    def member(kind, points, ref):
        return {"type": "way", "role": kind, "ref": ref, "geometry": [{"lon": x, "lat": y} for x, y in points]}

    base = [] if role == "outer" else [member("outer", shell.exterior.coords, 8)]
    for pieces in (closed, *permutations(paths)):
        members = base + [member(role, path, i) for i, path in enumerate(pieces, 11)]
        yield {"type": "relation", "id": 10, "members": members}, expected


def mixed_component_relation(origin, scale, split):
    # The courtyard separates two nested outer rings. The shared edge of
    # the separate rectangles has a midpoint on only one of its two copies.
    def arc(y):
        return [(2, 5), (5, y), (8, 5)]

    def close(a, b):
        return a + b[-2::-1]

    shared = [(12, 1), (12, 2), (12, 3)]
    straight = [(12, 1), (12, 3)]
    left = [(12, 3), (11, 3), (11, 1), (12, 1)]
    right = [(12, 3), (13, 3), (13, 1), (12, 1)]
    if split:
        outers = [arc(1), arc(9), arc(3), arc(7), shared, left, straight, right]
    else:
        outers = [close(arc(1), arc(9)), close(arc(3), arc(7)), shared + left[1:], straight + right[1:]]
    members = []
    for ref, points in enumerate([close(arc(2), arc(8)), *outers], 1):
        geometry = [{"lon": origin[0] + x * scale, "lat": origin[1] + y * scale} for x, y in points]
        members.append({"type": "way", "ref": ref, "role": "inner" if ref == 1 else "outer", "geometry": geometry})
    return {"type": "relation", "id": 10, "tags": {"building": "yes", "type": "multipolygon"}, "members": members}


def grid_relation(n):
    members = [{"type": "way", "ref": 8, "role": "outer", "geometry": ring(0, 10)}]
    for x, y in product(range(1, n + 1), repeat=2):
        corners = [{"lon": a, "lat": b} for a, b in box(x, y, x + 1, y + 1).exterior.coords]
        for i in range(4):
            members.append({"type": "way", "ref": len(members) + 8, "role": "inner", "geometry": corners[i:i+2]})
    return {"type": "relation", "id": 10, "members": members}


def dataset(*rows):
    return {"metadata": {}, "features": [{"properties": row, "geometry": mapping(box(0, 0, 1, 1))} for row in rows]}


def write_invalid_study_area(path: Path) -> None:
    """Write a bow-tie polygon alongside a valid polygon, both in WGS84."""
    with shapefile.Writer(str(path), shapeType=shapefile.POLYGON) as writer:
        writer.field("id", "N")
        writer.poly([[(0, 0), (2, 2), (0, 2), (2, 0), (0, 0)]])
        writer.record(1)
        writer.poly([[(0, 0), (0, 3), (3, 3), (3, 0), (0, 0)]])
        writer.record(2)
    path.with_suffix(".prj").write_text(app.CRS.from_epsg(4326).to_wkt(), encoding="utf-8")


class DownloadBuildingsTests(unittest.TestCase):
    @unittest.skipIf(app.fiona is None, "requires fiona")
    def test_gpkg_sqlite_numeric_mixtures_preserve_values_and_types(self):
        big = 2**53 + 1
        data = dataset({"a": 19, "b": 1.5, "large": big}, {"a": 0, "b": 0, "large": -big},
                       {"a": 1.5, "b": 19, "large": 1.5}, {"a": 2**53})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "numbers.gpkg"
            app.write_geopackage(path, data)
            db = sqlite3.connect(path)
            try:
                rows = db.execute("SELECT a, typeof(a), b, typeof(b), large, typeof(large) FROM buildings ORDER BY fid").fetchall()
            finally:
                db.close()
        self.assertEqual(rows, [
            (19.0, "real", 1.5, "real", str(big), "text"),
            (0.0, "real", 0.0, "real", str(-big), "text"),
            (1.5, "real", 19.0, "real", "1.5", "text"),
            (float(2**53), "real", None, "null", None, "null"),
        ])

    @unittest.skipIf(app.fiona is None, "requires fiona")
    def test_gpkg_integer_range_sqlite_roundtrip(self):
        limit = 2**63
        data = dataset({"ok": -limit, "high": limit, "low": 0}, {"ok": limit - 1, "high": 7, "low": -limit - 1}, {})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "integer.gpkg"
            app.write_geopackage(path, data)
            db = sqlite3.connect(path)
            try:
                rows = db.execute("SELECT ok, typeof(ok), high, typeof(high), low, typeof(low) FROM buildings ORDER BY fid").fetchall()
            finally:
                db.close()
        self.assertEqual(rows, [
            (-limit, "integer", str(limit), "text", "0", "text"),
            (limit - 1, "integer", "7", "text", str(-limit - 1), "text"),
            (None, "null", None, "null", None, "null"),
        ])

    def test_double_contact_all_orders_cli_geojson_roundtrip(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch("sys.stdout", new_callable=io.StringIO):
            path = Path(directory) / "buildings.geojson"
            for role, (origin, scale) in product(("outer", "inner"), [((0, 0), 1.0), ((120, 30), 0.0001)]):
                x, y = origin
                bbox = (y, x, y + 10 * scale, x + 10 * scale)
                argv = ["cli", "--bbox", *map(str, bbox), "--tile-size", "0", "--output", str(path)]
                for case, (relation, expected) in enumerate(double_contact_cases(role, origin, scale)):
                    with self.subTest(role=role, scale=scale, case=case), mock.patch("sys.argv", argv), \
                            mock.patch.object(app, "fetch_json", return_value={"elements": [relation]}):
                        self.assertEqual(app.main(), 0)
                        data = json.loads(path.read_text(encoding="utf-8"))
                        self.assertEqual(len(data["features"]), 1)
                        geometry = shape(data["features"][0]["geometry"])
                        self.assertTrue(geometry.is_valid)
                        self.assertTrue(geometry.equals(expected))
                        self.assertAlmostEqual(geometry.area / scale**2, 12 if role == "outer" else 88, places=6)
                        if role == "outer":
                            self.assertEqual(geometry.geom_type, "MultiPolygon")

    def test_mixed_component_cli_matches_whole_rings_after_shuffling(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch("sys.stdout", new_callable=io.StringIO):
            path = Path(directory) / "mixed.geojson"
            for origin, scale in (((0, 0), 1.0), ((120, 30), 0.0001)):
                x, y = origin
                bbox = (y, x, y + 10 * scale, x + 14 * scale)
                argv = ["cli", "--bbox", *map(str, bbox), "--tile-size", "0", "--output", str(path)]
                rng = random.Random(20261221)
                reference = None
                for case in range(51):
                    relation = mixed_component_relation(origin, scale, split=case > 0)
                    if case:
                        rng.shuffle(relation["members"])
                    with self.subTest(scale=scale, case=case), mock.patch("sys.argv", argv), \
                            mock.patch.object(app, "fetch_json", return_value={"elements": [relation]}):
                        path.unlink(missing_ok=True)
                        self.assertEqual(app.main(), 0)
                        data = json.loads(path.read_text(encoding="utf-8"))
                        self.assertFalse(any(data["metadata"]["diagnostics"].values()))
                        self.assertEqual(len(data["features"]), 1)
                        geometry = shape(data["features"][0]["geometry"])
                        self.assertEqual(geometry.geom_type, "MultiPolygon")
                        self.assertTrue(geometry.is_valid)
                        self.assertAlmostEqual(geometry.area / scale**2, 22, places=6)
                        if not case:
                            reference = geometry
                        else:
                            self.assertTrue(geometry.equals(reference))

    def test_mixed_components_share_one_search_budget(self):
        relation = mixed_component_relation((0, 0), 1.0, split=True)
        with mock.patch.object(app, "_step", wraps=app._step) as steps, mock.patch.object(app, "_pairings", wraps=app._pairings) as pairings:
            self.assertIsNotNone(app.relation_geometry(relation))
            self.assertEqual(pairings.call_count, 2)
            self.assertIs(pairings.call_args_list[0].args[1], pairings.call_args_list[1].args[1])
        # Even a legal candidate cannot be accepted before uniqueness is checked.
        with mock.patch.object(app, "MAX_RING_SEARCH_STEPS", steps.call_count - 1):
            self.assertIsNone(app.relation_geometry(relation))

    def test_topology_validation_spans_disconnected_components(self):
        for role in ("outer", "inner"):
            base = [] if role == "outer" else [{"role": "outer", "geometry": ring(0, 10)}]
            for other in (ring(2, 4), ring(3, 8), ring(1, 6)):
                # Distinct closed rings or two sets of independently stitched paths.
                for split in (False, True):
                    members = list(base)
                    for points in (ring(1, 6), other):
                        pieces = [points[:3], points[2:]] if split else [points]
                        members.extend({"role": role, "geometry": p} for p in pieces)
                    with self.subTest(role=role, split=split, other=other):
                        self.assertIsNone(app.relation_geometry({"members": members}))
        left, _ = list(double_contact_cases("outer", (0, 0), 1.0))[1]
        for shift, valid in ((1, False), (12, True)):
            right, _ = list(double_contact_cases("outer", (shift, 0), 1.0))[1]
            result = app.relation_geometry({"members": left["members"] + right["members"]})
            if valid:
                assert result is not None
                self.assertEqual(result.area, 24)
            else:
                self.assertIsNone(result)

    def test_shared_edge_grids_trace_faces_without_search(self):
        for n in (5, 6):
            relation = grid_relation(n)
            self.assertEqual(len(relation["members"]), 1 + n * n * 4)
            with mock.patch.object(app, "_pairings", side_effect=AssertionError("unexpected fallback")):
                start = time.perf_counter()
                geometry = app.relation_geometry(relation)
                elapsed = time.perf_counter() - start
            assert geometry is not None
            self.assertTrue(geometry.equals(box(0, 0, 10, 10).difference(box(1, 1, n + 1, n + 1))))
            self.assertEqual(geometry.area, 100 - n*n)
            self.assertLess(elapsed, 0.2)

    def test_ambiguous_branch_budget_preserves_independent_way(self):
        way = {"type": "way", "id": 8, "geometry": ring(0, 10)}
        members = [{"type": "way", "ref": 8, "role": "outer", "geometry": way["geometry"]}]
        for i in range(24):
            y = 1 + i / 3
            points = [(1, 5), (2, 5 if i < 2 else y), (5, y), (9, 5)]
            members.append({"role": "inner", "type": "way", "ref": 11 + i, "geometry": [{"lon": x, "lat": lat} for x, lat in points]})
        relation = {"type": "relation", "id": 10, "members": members}
        with mock.patch.object(app, "MAX_RING_SEARCH_STEPS", 100), mock.patch.object(app, "_step", wraps=app._step) as steps:
            data = app.convert_to_geojson([relation, way], [0, 0, 10, 10], None, None)
            self.assertEqual(steps.call_count, 101)
        self.assertEqual([f["properties"]["osm_id"] for f in data["features"]], [8])
        self.assertEqual(data["metadata"]["diagnostics"]["incomplete_relation"], 1)
        self.assertEqual(data["metadata"]["diagnostics"]["duplicate_member_way"], 0)

    def test_invalid_inner_rings_are_rejected_at_every_split(self):
        way = {"type": "way", "id": 8, "geometry": ring(0, 10)}
        outer = {"type": "way", "ref": 8, "role": "outer", "geometry": way["geometry"]}
        bowtie = [{"lon": x, "lat": y} for x, y in [(1, 1), (9, 9), (1, 9), (9, 1), (1, 1)]]
        bridge = [{"lon": 1, "lat": 5}, {"lon": 9, "lat": 5}]
        for boundary, extra in ((bowtie, []), (ring(1, 9), [bridge])):
            for pieces in ring_splits(boundary):
                for reverse in (False, True):
                    inners = [{"type": "way", "ref": i, "role": "inner", "geometry": part[::-1] if reverse else part}
                              for i, part in enumerate(pieces + extra, 11)]
                    relation = {"type": "relation", "id": 10, "members": [outer, *inners]}
                    with self.subTest(bridge=bool(extra), parts=pieces, reverse=reverse):
                        source = [way, relation] if reverse else [relation, way]
                        data = app.convert_to_geojson(source, [0, 0, 10, 10], None, None)
                        self.assertEqual([f["properties"]["osm_id"] for f in data["features"]], [8])
                        self.assertEqual(shape(data["features"][0]["geometry"]).area, 100)
                        self.assertEqual(data["metadata"]["diagnostics"]["incomplete_relation"], 1)
                        self.assertEqual(data["metadata"]["diagnostics"]["duplicate_member_way"], 0)

    def test_touching_holes_at_arbitrary_way_endpoints(self):
        outer = {"role": "outer", "geometry": ring(0, 10)}
        first = box(1, 1, 3, 3)
        for second in (box(3, 1, 5, 3), box(3, 3, 5, 5), box(3, 2, 5, 4)):
            expected = box(0, 0, 10, 10).difference(first.union(second))
            coords = [{"lon": x, "lat": y} for x, y in second.exterior.coords]
            for a, b in product(ring_splits(ring(1, 3)), ring_splits(coords)):
                members = [outer, *({"role": "inner", "geometry": part} for part in a + b[::-1])]
                with self.subTest(first=a, second=b):
                    geometry = app.relation_geometry({"members": members})
                    assert geometry is not None
                    self.assertTrue(geometry.equals(expected))
        # The common edge is one way on the left and two ways on the right.
        right = [{"lon": x, "lat": y} for x, y in [(3, 1), (3, 2), (3, 3), (5, 3), (5, 1), (3, 1)]]
        edges = [points[i:i+2] for points in (ring(1, 3), right) for i in range(len(points) - 1)]
        geometry = app.relation_geometry({"members": [outer, *({"role": "inner", "geometry": edge} for edge in edges)]})
        assert geometry is not None
        self.assertTrue(geometry.equals(box(0, 0, 10, 10).difference(box(1, 1, 5, 3))))

    def test_shared_edge_with_asymmetric_midpoint_splits(self):
        left = [{"lon": x, "lat": y} for x, y in [(3, 1), (3, 2), (3, 3), (1, 3), (1, 1), (3, 1)]]
        right = [{"lon": x, "lat": y} for x, y in [(3, 1), (3, 2), (3, 3), (5, 3), (5, 1), (3, 1)]]
        expected = box(0, 0, 10, 10).difference(box(1, 1, 5, 3))
        for a, b in product(ring_splits(left), ring_splits(right)):
            members = [{"role": "outer", "geometry": ring(0, 10)}]
            members.extend({"role": "inner", "geometry": part} for part in b + a[::-1])
            geometry = app.relation_geometry({"members": members})
            assert geometry is not None
            self.assertTrue(geometry.equals(expected))

    def test_multiple_inner_rings_at_one_junction(self):
        pieces: list[dict] = []
        for x, y in product((1, 2), repeat=2):
            corners = [{"lon": lon, "lat": lat} for lon, lat in box(x, y, x + 1, y + 1).exterior.coords]
            pieces.extend({"role": "inner", "geometry": corners[i:i+2]} for i in range(4))
        outer = {"role": "outer", "geometry": ring(0, 4)}
        for ordered in (pieces, pieces[::-1], pieces[::2] + pieces[1::2]):
            geom = app.relation_geometry({"members": [outer, *ordered]})
            assert geom is not None
            self.assertTrue(geom.equals(box(0, 0, 4, 4).difference(box(1, 1, 3, 3))))

    def test_five_nested_rings_keep_islands_after_splitting(self):
        expected = box(0, 0, 10, 10).difference(box(1, 1, 9, 9)).union(box(2, 2, 8, 8).difference(box(3, 3, 7, 7))).union(box(4, 4, 6, 6))
        levels = [ring_splits(ring(i, 10 - i)) for i in range(5)]
        for split in zip(*levels):
            members = [{"role": "inner" if index % 2 else "outer", "geometry": part} for index, parts in enumerate(split) for part in parts]
            geometry = app.relation_geometry({"members": members[::-1]})
            assert geometry is not None
            self.assertTrue(geometry.equals(expected))
            self.assertEqual(geometry.area, 60)

    def test_incomplete_members_never_suppress_independent_way(self):
        outer = {"type": "way", "ref": 8, "role": "outer", "geometry": ring()}
        way = {"type": "way", "id": 9, "geometry": ring(1, 2)}
        for role in ("outer", "inner"):
            bad_lines: list[list[dict] | None] = [None, [], ring()[:1], ring(1, 2)[:3]]
            for points in bad_lines:
                member = {"type": "way", "ref": 9, "role": role, "geometry": points}
                relation = {"type": "relation", "id": 10, "members": [outer, member]}
                for source in ([way, relation], [relation, way]):
                    with self.subTest(role=role, points=points, first=source[0]["type"]):
                        data = app.convert_to_geojson(source, [0, 0, 4, 4], None, None)
                        self.assertEqual([f["properties"]["osm_id"] for f in data["features"]], [9])
                        self.assertEqual(shape(data["features"][0]["geometry"]).area, 1)
                        self.assertEqual(data["metadata"]["diagnostics"]["incomplete_relation"], 1)
                        self.assertEqual(data["metadata"]["diagnostics"]["duplicate_member_way"], 0)

    def test_relation_reversed_segments_and_touching_holes(self):
        outer = ring(0, 10)
        segments = [{"role": "outer", "geometry": outer[2:][::-1]}, {"role": "outer", "geometry": outer[:3]}]
        for second in (box(3, 1, 5, 3), box(3, 3, 5, 5), box(3, 2, 5, 4)):
            first = box(1, 1, 3, 3)
            for split in (True, False):
                members = list(segments)
                for hole in (first, second):
                    coords = [{"lon": x, "lat": y} for x, y in hole.exterior.coords]
                    pieces = [coords[i:i+2][::-1] for i in range(4)] if split else [coords]
                    members.extend({"role": "inner", "geometry": piece} for piece in pieces)
                with self.subTest(second=second.bounds, split=split):
                    result = app.relation_geometry({"members": members})
                    assert result is not None
                    self.assertTrue(result.is_valid)
                    self.assertTrue(result.equals(box(0, 0, 10, 10).difference(first.union(second))))
                    self.assertEqual(result.area, 92)
                    dangling = {"role": "inner", "geometry": ring(6, 7)[:2]}
                    self.assertIsNone(app.relation_geometry({"members": [*members, dangling]}))

    def test_invalid_two_polygon_shp_cli_rejected_before_union(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bowtie.shp"
            write_invalid_study_area(path)
            argv = ["cli", "--shp", str(path), "--output", str(path.with_suffix(".geojson"))]
            with mock.patch("sys.argv", argv), mock.patch("sys.stderr", new_callable=io.StringIO) as stderr, \
                    mock.patch.object(app, "unary_union") as union, mock.patch.object(app, "fetch_and_convert") as fetch:
                self.assertEqual(app.main(), 1)
                self.assertIn(str(path), stderr.getvalue())
                self.assertIn("invalid polygon", stderr.getvalue())
                union.assert_not_called()
                fetch.assert_not_called()

    def test_shapely_errors_are_reported_with_study_area_path(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "study.shp"
            app.write_shapefile(path, dataset({"id": 1}))
            for stage in ("shape", "unary_union", "transform"):
                with self.subTest(stage=stage), mock.patch.object(app, stage, side_effect=GEOSException("invalid")):
                    with self.assertRaisesRegex(ValueError, "study.shp"):
                        app.load_study_area(path, "EPSG:3857")

    def test_malformed_elements_in_cache_and_live_responses(self):
        way = {"type": "way", "id": 1}
        relation = {"type": "relation", "id": 2}
        member = {"type": "way", "ref": 1}
        bad_elements = [
            None, {**way, "geometry": [None]}, {**way, "geometry": [{"lat": 5}]},
            {**way, "geometry": [{"lon": 1, "lat": True}]}, {**way, "tags": []},
            {**relation, "members": {}}, {**relation, "members": [None]},
            {**relation, "members": [{**member, "geometry": [{"lon": 1, "lat": float("inf")}]}]},
            {**relation, "members": [{**member, "geometry": [None]}]},
        ]
        self.assert_bad_responses_refetched(bad_elements)

    def test_malformed_identifiers_and_roles_require_refetch(self):
        invalid = [{}, {"type": "way"}, {"id": 1}, {"type": "", "id": 1}, {"type": [], "id": 1}]
        bad_ids: tuple[object, ...] = (None, True, [], "9", 9.0)
        invalid.extend({"type": "way", "id": value} for value in bad_ids)
        members = [{"type": "way"}, {"ref": 9}, {"type": "", "ref": 9}, {"type": [], "ref": 9}]
        members.extend({"type": "way", "ref": value} for value in bad_ids)
        members.append({"type": "way", "ref": 9, "role": ["inner"], "geometry": ring(1, 2)})
        invalid.extend({"type": "relation", "id": 10, "members": [m]} for m in members)
        self.assert_bad_responses_refetched(invalid)

    def assert_bad_responses_refetched(self, bad_elements):
        tile: list[float] = [0, 0, 1, 1]
        valid = {"elements": [{"type": "way", "id": 3, "geometry": ring(), "tags": None}]}
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(app.time, "sleep"):
            cache = Path(directory)
            key = app.cache_key(tile, None)
            for element in bad_elements:
                bad = {"elements": [element]}
                app.write_cached_response(cache, key, bad)
                with self.subTest(element=element), mock.patch.object(app, "fetch_json", side_effect=[bad, bad, valid]) as fetch, \
                        mock.patch.object(app, "write_cached_response", wraps=app.write_cached_response) as write:
                    result = app.collect_tile_responses(["first", "backup"], [tile], 10, 1, None, None, 1, cache, False, False)
                    self.assertEqual(result, [valid])
                    self.assertEqual([call.args[0] for call in fetch.call_args_list], ["first", "first", "backup"])
                    write.assert_called_once_with(cache, key, valid)
                    self.assertEqual(app.read_cached_response(cache, key), valid)

    def test_nullable_geometry_uses_diagnostics_without_retry(self):
        response = {"elements": [
            {"type": "way", "id": 1, "tags": None, "geometry": None},
            {"type": "relation", "id": 2, "tags": None, "members": None},
            {"type": "relation", "id": 3, "members": [{"type": "way", "ref": 8, "role": "outer", "geometry": None}]},
        ]}
        checked = app.checked_response(response)
        data = app.convert_to_geojson(checked["elements"], [0, 0, 1, 1], None, None)
        self.assertEqual(data["metadata"]["diagnostics"]["invalid_geometry"], 1)
        self.assertEqual(data["metadata"]["diagnostics"]["incomplete_relation"], 2)

    def test_optional_member_roles_and_node_identity(self):
        for optional in ({}, {"role": None}, {"role": ""}):
            member = {"type": "way", "ref": 8, "geometry": ring(), **optional}
            response = {"elements": [{"type": "relation", "id": 1, "members": [member]}, {"type": "node", "id": 2}]}
            checked = app.checked_response(response)
            data = app.convert_to_geojson(checked["elements"], [0, 0, 4, 4], None, None)
            self.assertEqual(len(data["features"]), 1)
            self.assertEqual(data["metadata"]["diagnostics"]["unsupported_element"], 1)

    def test_overflowing_http_date_uses_regular_backoff(self):
        headers = Message()
        headers["Retry-After"] = "Thu, 01 Jan 99999999999999 00:00:00 GMT"
        self.assertIsNone(app.retry_after_seconds(headers["Retry-After"]))
        error = HTTPError("first", 429, "busy", headers, None)
        with mock.patch.object(app, "fetch_json", side_effect=[error, {"elements": []}]) as fetch, mock.patch.object(app.time, "sleep") as sleep:
            self.assertEqual(app.query_tile(["first"], [0, 0, 1, 1], 10, 1, None), {"elements": []})
            self.assertEqual(fetch.call_count, 2)
            sleep.assert_called_once_with(1)

    def test_huge_retry_after_skips_to_backup_without_sleep(self):
        headers = Message()
        headers["Retry-After"] = "99999999999999999"
        error = HTTPError("first", 429, "busy", headers, None)
        with mock.patch.object(app, "fetch_json", side_effect=[error, {"elements": []}]) as fetch, mock.patch.object(app.time, "sleep") as sleep:
            self.assertEqual(app.query_tile(["first", "backup"], [0, 0, 1, 1], 10, 1, None), {"elements": []})
            self.assertEqual(fetch.call_args.args[0], "backup")
            sleep.assert_not_called()
        with mock.patch.object(app, "fetch_json", side_effect=[error, {"elements": []}]), mock.patch.object(app.time, "sleep") as sleep:
            self.assertEqual(app.query_tile(["first"], [0, 0, 1, 1], 10, 1, None), {"elements": []})
            sleep.assert_called_once_with(1)

    def test_shp_sparse_utf8_fields_roundtrip(self):
        data = dataset({f"k{i}": "楼" for i in range(258)}, {"long": "楼" * 100, "empty": None})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sparse.shp"
            app.write_shapefile(path, data)
            with shapefile.Reader(str(path)) as reader:
                rows = reader.records()
                self.assertEqual(len(rows), 2)
                self.assertEqual(rows[0]["K257"], "楼")
                self.assertEqual(rows[1]["K257"], "")
                self.assertEqual(rows[1]["EMPTY"], "")
                self.assertEqual(rows[1]["LONG"], "楼" * 84)
                widths = {field[0]: field[2] for field in reader.fields[1:]}
                self.assertEqual(widths["K257"], 3)
                self.assertEqual(widths["EMPTY"], 1)

    def test_dbf_length_limits_are_checked_before_writing(self):
        with self.assertRaisesRegex(ValueError, "65535"):
            app.shapefile_fields(dataset({str(i): "x" * 254 for i in range(259)})["features"])
        with self.assertRaisesRegex(ValueError, "header"):
            app.shapefile_fields(dataset({str(i): "x" for i in range(2047)})["features"])

    @unittest.skipIf(app.fiona is None, "requires fiona")
    def test_gpkg_mixed_types_and_reserved_columns(self):
        first = {"name": "a", "Name": "b", "name_1": "c", "fid": "d", "FID": "e", "geom": "f", "mix": 5, "flag": True}
        data = dataset(first, {"mix": False, "flag": False}, {"mix": "ok"})
        columns = app.geopackage_columns(data["features"])
        self.assertEqual(columns["name_1"], "name_1")
        self.assertEqual(columns, app.geopackage_columns(data["features"][::-1]))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mixed.gpkg"
            app.write_geopackage(path, data)
            with app.fiona.open(path) as source:
                rows = [dict(item.properties) for item in source]
        self.assertEqual([row["mix"] for row in rows], ["5", "False", "ok"])
        self.assertEqual([row["flag"] for row in rows], [1, 0, None])
        for key in ("name", "Name", "name_1", "fid", "FID", "geom"):
            self.assertEqual(rows[0][columns[key]], first[key])

    def test_split_bbox_shared_edges_and_no_slivers(self):
        for bbox, count in (([31.0, 121.0, 31.3, 121.3], 6), ([0.3, 0.3, 0.9, 0.9], 12)):
            tiles = app.split_bbox(bbox, 0.05, count**2)
            self.assertEqual(len(tiles), count**2)
            self.assertEqual(tiles[0][:2] + tiles[-1][2:], bbox)
            for i, (s, w, n, e) in enumerate(tiles):
                self.assertAlmostEqual(n - s, 0.05)
                self.assertAlmostEqual(e - w, 0.05)
                if i % count:
                    self.assertEqual(w, tiles[i - 1][3])
                if i >= count:
                    self.assertEqual(s, tiles[i - count][2])
        for size in (-1, float("nan"), float("inf"), 5e-324):
            with self.assertRaises(ValueError):
                app.split_bbox([0, 0, 1, 1], size, 100)
        self.assertEqual(app.split_bbox([0, 0, 1, 1], 0, 1), [[0, 0, 1, 1]])

    def test_partial_or_invalid_response_retries_without_caching(self):
        tile: list[float] = [0, 0, 1, 1]
        partial = {"remark": "runtime error: timed out", "elements": [{"type": "way", "id": 3}]}
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(app.time, "sleep"):
            cache = Path(directory)
            with mock.patch.object(app, "fetch_json", return_value=partial), self.assertRaisesRegex(RuntimeError, "timed out"):
                app.collect_tile_responses(["a"], [tile], 10, 0, None, None, 1, cache, False, False)
            self.assertFalse(list(cache.iterdir()))
            with mock.patch.object(app, "fetch_json", side_effect=[partial, [], {}, {"elements": {}}, {"elements": []}]) as fetch:
                result = app.query_tile(["a", "b"], tile, 10, 3, None)
            self.assertEqual(result, {"elements": []})
            self.assertEqual(fetch.call_args.args[0], "b")

    def test_clipped_collection_keeps_area_and_relation_deduplication(self):
        clip = MultiPolygon([box(0, 0, 1, 1), box(2, 2, 3, 3), box(4, 0, 5, 1)])
        way = {"type": "way", "id": 1, "geometry": ring()}
        relation = {"type": "relation", "id": 2, "members": [{"type": "way", "role": "outer", "ref": 1, "geometry": ring()}]}
        for source in ([way], [way, relation]):
            data = app.convert_to_geojson(source, [0, 0, 5, 5], None, clip)
            self.assertEqual(len(data["features"]), 1)
            self.assertEqual(shape(data["features"][0]["geometry"]).area, 2)
            self.assertEqual(data["metadata"]["diagnostics"]["duplicate_member_way"], len(source) - 1)
        line = app.convert_to_geojson([way], [0, 0, 5, 5], None, box(4, 1, 5, 2))
        self.assertEqual(line["metadata"]["diagnostics"]["non_polygon"], 1)

    def test_nested_island_and_independent_inner_building(self):
        members = [{"type": "way", "role": role, "geometry": ring(a, b), "ref": i}
                   for i, (role, a, b) in enumerate([("outer", 0, 10), ("inner", 1, 9), ("outer", 2, 8), ("inner", 3, 7), ("outer", 12, 13)], 1)]
        relation = {"type": "relation", "id": 9, "tags": None, "members": [*members, {"geometry": None}]}
        inner = {"type": "way", "id": 2, "tags": {"osm_id": 99, "osm_type": "node"}, "geometry": ring(1, 9)}
        features = app.convert_to_geojson([relation, inner], [0, 0, 14, 14], None, None)["features"]
        self.assertEqual(shape(features[0]["geometry"]).area, 100 - 64 + 36 - 16 + 1)
        self.assertEqual(features[1]["properties"], {"osm_id": 2, "osm_type": "way"})

    def test_unclosed_and_null_geometry_bad_relation_id_and_null_tags(self):
        way = {"type": "way", "id": 1, "geometry": ring(), "tags": None}
        relation = {"type": "relation", "id": True, "members": [{"type": "way", "ref": 1, "geometry": ring()}]}
        source = [relation, way, {**way, "id": 2, "geometry": ring()[:-1]}, {**way, "id": 3, "geometry": None}]
        data = app.convert_to_geojson(source, [0, 0, 4, 4], None, None)
        self.assertEqual([feature["properties"]["osm_id"] for feature in data["features"]], [1])
        self.assertEqual(data["metadata"]["diagnostics"]["invalid_geometry"], 2)
        self.assertEqual(app.convert_to_geojson([way], [0, 0, 4, 4], None, None, {"house"})["features"], [])

    def test_retry_after_and_deadline_bound_both_error_paths(self):
        for text in ("NaN", "Inf", "-inf", "bad"):
            self.assertIsNone(app.retry_after_seconds(text))
        self.assertEqual(app.retry_after_seconds("-3"), 0)
        headers = Message()
        headers["Retry-After"] = "1"
        for error in (URLError("disconnected"), HTTPError("a", 429, "busy", headers, None)):
            with mock.patch.object(app.time, "monotonic", return_value=10), mock.patch.object(app.time, "sleep") as sleep:
                with mock.patch.object(app, "fetch_json", side_effect=error) as fetch, self.assertRaises(TimeoutError):
                    app.query_tile(["a"], [0, 0, 1, 1], 10, 1, None, 10.5)
                self.assertEqual(fetch.call_args.args[-1], 0.5)
                sleep.assert_not_called()

    def test_transient_read_errors_generator_and_empty_endpoints(self):
        failures = [http.client.IncompleteRead(b"x"), http.client.BadStatusLine("bad"), ConnectionResetError(), OSError("read")]
        tiles: list[list[float]] = [[0, 0, 1, 1], [1, 1, 2, 2]]
        with mock.patch.object(app, "fetch_json", side_effect=failures + [{"elements": []}] * 2), mock.patch.object(app.time, "sleep"):
            self.assertEqual(len(app.collect_tile_responses(iter(["a"]), tiles, 10, 4, None, None, 1, None, False, False)), 2)
        with self.assertRaisesRegex(ValueError, "endpoint"):
            app.query_tile(iter([]), tiles[0], 10, 0, None)
        with self.assertRaisesRegex(ValueError, "endpoint"):
            app.collect_tile_responses([], tiles, 10, 0, None, None, 1, None, False, False)
        with mock.patch.object(app, "fetch_json", side_effect=ValueError("bug")), self.assertRaisesRegex(ValueError, "bug"):
            app.query_tile(["a"], tiles[0], 10, 1, None)

    def test_corrupt_cache_is_replaced_using_unique_temp_files(self):
        tile: list[float] = [0, 0, 1, 1]
        key = app.cache_key(tile, None)
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(app.os, "replace", wraps=os.replace) as replace:
            cache = Path(directory)
            path = cache / f"{key}.json"
            for content in (b"{", b"\\xff", b"[]", b'{"elements": [], "remark": "timeout"}'):
                path.write_bytes(content)
                with mock.patch.object(app, "fetch_json", return_value={"elements": []}) as fetch:
                    app.collect_tile_responses(["a"], [tile], 10, 0, None, None, 1, cache, False, False)
                fetch.assert_called_once()
                self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"elements": []})
            self.assertEqual(len({call.args[0] for call in replace.call_args_list}), 4)
            self.assertEqual(list(cache.iterdir()), [path])

    def test_cli_rejects_bad_options_before_download(self):
        with mock.patch.object(app, "fiona", None), mock.patch.object(app, "fetch_and_convert") as fetch, mock.patch("sys.stderr", new_callable=io.StringIO):
            for extra in (["--timeout", "0"], ["--tile-size", "inf"], ["--tile-size", "nan"], ["--tile-size", "-1"], ["--output", "bad.txt"], ["--output", "out.gpkg"]):
                with self.subTest(extra=extra), mock.patch("sys.argv", ["cli", "--bbox", "0", "0", "1", "1", "--output", "out.json", *extra]):
                    self.assertEqual(app.main(), 1)
            fetch.assert_not_called()

    def test_cli_reports_download_raw_and_output_errors(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
            argv = ["cli", "--bbox", "0", "0", "1", "1", "--output", str(Path(directory) / "out.json"), "--tile-size", "0"]
            with mock.patch("sys.argv", argv), mock.patch.object(app, "fetch_and_convert", side_effect=OSError("cache error")):
                self.assertEqual(app.main(), 1)
            with mock.patch.object(app, "fetch_json", return_value={"elements": []}):
                with mock.patch("sys.argv", argv + ["--save-raw", directory]):
                    self.assertEqual(app.main(), 1)
                error = app.fiona.errors.FionaError("driver") if app.fiona else OSError("driver")
                with mock.patch("sys.argv", argv), mock.patch.object(app, "write_output", side_effect=error):
                    self.assertEqual(app.main(), 1)
            self.assertIn("Download failed: cache error", stderr.getvalue())
            self.assertEqual(stderr.getvalue().count("Output failed:"), 2)

    def test_fetch_json_uses_certifi_ssl_context(self):
        fake_response = mock.MagicMock()
        fake_response.__enter__.return_value = io.StringIO('{"elements": []}')
        fake_context = mock.Mock()
        with tempfile.TemporaryDirectory() as directory:
            pem = Path(directory) / "cacert.pem"
            pem.write_text("dummy", encoding="utf-8")
            fake_certifi = mock.Mock(where=mock.Mock(return_value=str(pem)))
            with mock.patch.object(app, "certifi", fake_certifi), \
                    mock.patch.object(app.ssl, "create_default_context", return_value=fake_context), \
                    mock.patch.object(app, "urlopen", return_value=fake_response) as open_url:
                result = app.fetch_json("https://example.invalid/api/interpreter", "[out:json];", 15.0)
        self.assertEqual(result, {"elements": []})
        fake_context.load_verify_locations.assert_called_once_with(cafile=str(pem))
        self.assertIs(open_url.call_args.kwargs["context"], fake_context)

    def test_conda_dependencies_align_with_project(self):
        dependencies = Path(__file__).with_name("environment.yml").read_text(encoding="utf-8").lower()
        project = Path(__file__).with_name("pyproject.toml").read_text(encoding="utf-8")
        packages = {line.strip()[2:] for line in dependencies.splitlines() if line.strip().startswith("- ")}
        shared = {"certifi>=2023.7.22", "pyproj>=3.4", "pyshp>=2.3,<3", "shapely>=2.0", "fiona>=1.9"}
        self.assertEqual(packages - {"conda-forge", "pip", "pip:"}, shared | {"python=3.11", "customtkinter==5.2.2"})
        for dependency in shared:
            self.assertIn(f'"{dependency}"', project)
        self.assertIn('gui = ["customtkinter>=5.2"]', project)

    def test_filtered_relation_does_not_hide_matching_member(self):
        ring = [{"lon": 0, "lat": 0}, {"lon": 1, "lat": 0}, {"lon": 1, "lat": 1}, {"lon": 0, "lat": 1}, {"lon": 0, "lat": 0}]
        way = {"type": "way", "id": 1, "tags": {"building": "house"}, "geometry": ring}
        relation = {"type": "relation", "id": 2, "tags": {"building": "apartments"}, "members": [{"type": "way", "ref": 1, "role": "outer", "geometry": ring}]}
        result = app.convert_to_geojson([way, relation], [0, 0, 1, 1], None, None, {"house"})
        self.assertEqual([feature["properties"]["osm_id"] for feature in result["features"]], [1])

    def test_current_cache_expires_but_historical_cache_remains(self):
        tile: list[float] = [0, 0, 1, 1]
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            date = "2024-01-01T00:00:00Z"
            for snapshot in (None, date):
                key = app.cache_key(tile, snapshot)
                app.write_cached_response(cache, key, {"elements": [{"type": "way", "id": 1}]})
                old = time.time() - app.CURRENT_CACHE_MAX_AGE - 1
                os.utime(cache / f"{key}.json", (old, old))
            with mock.patch.object(app, "query_tile", return_value={"elements": [{"type": "way", "id": 2}]}) as query:
                current = app.collect_tile_responses(["endpoint"], [tile], 10, 0, None, None, 1, cache, False, False)
                historical = app.collect_tile_responses(["endpoint"], [tile], 10, 0, date, None, 1, cache, False, False)
            self.assertEqual(current[0]["elements"][0], {"type": "way", "id": 2})
            self.assertEqual(historical[0]["elements"][0], {"type": "way", "id": 1})
            self.assertEqual(query.call_count, 1)

    def test_split_bbox_and_limit(self):
        self.assertEqual(len(app.split_bbox([0, 0, 0.11, 0.11], 0.05, 9)), 9)
        with self.assertRaisesRegex(ValueError, "exceeding"):
            app.split_bbox([0, 0, 0.11, 0.11], 0.05, 8)

    def test_tile_progress_line_format(self):
        self.assertEqual(app.tile_progress_line(2, 5, [1.0, 2.0, 3.0, 4.0]), "[tile 2/5] south=1.0 west=2.0 north=3.0 east=4.0")

    def test_query_tile_honors_retry_after(self):
        headers = Message()
        headers["Retry-After"] = "5"
        rate_limit_error = HTTPError("https://example.invalid/api/interpreter", 429, "Too Many Requests", headers, None)
        responses = [rate_limit_error, {"elements": []}]

        def fake_fetch_json(endpoint: str, query: str, timeout: float):
            """依次返回预设响应，异常对象则直接抛出。"""
            result = responses.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        with mock.patch.object(app, "fetch_json", side_effect=fake_fetch_json), mock.patch.object(app.time, "sleep") as sleep:
            result = app.query_tile(["https://example.invalid/api/interpreter"], [0, 0, 1, 1], 10, 1, None)
        self.assertEqual(result, {"elements": []})
        self.assertIn(5, [call.args[0] for call in sleep.call_args_list])

    def test_query_tile_stops_when_deadline_exceeded(self):
        with mock.patch.object(app, "fetch_json") as fetch_json:
            with self.assertRaisesRegex(TimeoutError, "deadline"):
                app.query_tile(["https://example.invalid/api/interpreter"], [0, 0, 1, 1], 10, 0, None, time.monotonic() - 1)
        fetch_json.assert_not_called()

    def test_overpass_query_contains_date_and_bbox(self):
        """查询语句应包含快照日期子句与四个范围坐标。"""
        query = app.overpass_query([1.5, 2.5, 3.5, 4.5], 60, "2024-01-01T00:00:00Z")
        self.assertIn('[date:"2024-01-01T00:00:00Z"]', query)
        self.assertIn("(1.5,2.5,3.5,4.5)", query)

    def test_query_tile_falls_back_to_next_endpoint(self):
        """首个端点抛出 URLError 后应切换到下一个端点并返回其响应。"""
        first = "https://first.invalid/api/interpreter"
        second = "https://second.invalid/api/interpreter"
        calls = []

        def fake_fetch_json(endpoint: str, query: str, timeout: float):
            """记录请求端点，首个端点失败，第二个端点返回空结果。"""
            calls.append(endpoint)
            if endpoint == first:
                raise URLError("connection refused")
            return {"elements": []}

        with mock.patch.object(app, "fetch_json", side_effect=fake_fetch_json), mock.patch.object(app.time, "sleep"):
            result = app.query_tile([first, second], [0, 0, 1, 1], 10, 0, None)
        self.assertEqual(result, {"elements": []})
        self.assertEqual(calls, [first, second])

    def test_query_tile_reports_all_failures(self):
        """所有端点与重试均失败时应抛出汇总两个端点与尝试次数的 RuntimeError。"""
        first = "https://first.invalid/api/interpreter"
        second = "https://second.invalid/api/interpreter"
        with mock.patch.object(app, "fetch_json", side_effect=URLError("connection refused")), mock.patch.object(app.time, "sleep"):
            with self.assertRaises(RuntimeError) as raised:
                app.query_tile([first, second], [0, 0, 1, 1], 10, 1, None)
        message = str(raised.exception)
        self.assertIn(first, message)
        self.assertIn(second, message)
        self.assertIn("attempt", message)

    def test_query_tile_handles_remote_disconnected(self):
        """连接被远端关闭时应记录失败并抛出包含端点的 RuntimeError。"""
        first = "https://first.invalid/api/interpreter"
        second = "https://second.invalid/api/interpreter"
        with mock.patch.object(app, "fetch_json", side_effect=http.client.RemoteDisconnected("Remote end closed connection without response")), mock.patch.object(app.time, "sleep"):
            with self.assertRaises(RuntimeError) as raised:
                app.query_tile([first, second], [0, 0, 1, 1], 10, 0, None)
        message = str(raised.exception)
        self.assertIn(first, message)
        self.assertIn(second, message)

    def test_query_tile_retries_remote_disconnected(self):
        """连接被远端关闭时应在同一端点重试，重试次数用尽后抛出 RuntimeError。"""
        endpoint = "https://example.invalid/api/interpreter"
        with mock.patch.object(app, "fetch_json", side_effect=http.client.RemoteDisconnected("Remote end closed connection without response")) as fetch_json, mock.patch.object(app.time, "sleep"):
            with self.assertRaises(RuntimeError) as raised:
                app.query_tile([endpoint], [0, 0, 1, 1], 10, 1, None)
        self.assertIn(endpoint, str(raised.exception))
        self.assertEqual(fetch_json.call_count, 2)

    def test_relation_with_hole(self):
        relation = {
            "type": "relation",
            "id": 10,
            "tags": {"building": "yes"},
            "members": [
                {"role": "outer", "geometry": [{"lon": 0, "lat": 0}, {"lon": 2, "lat": 0}, {"lon": 2, "lat": 2}, {"lon": 0, "lat": 2}, {"lon": 0, "lat": 0}]},
                {"role": "inner", "geometry": [{"lon": 0.5, "lat": 0.5}, {"lon": 1.5, "lat": 0.5}, {"lon": 1.5, "lat": 1.5}, {"lon": 0.5, "lat": 1.5}, {"lon": 0.5, "lat": 0.5}]},
            ],
        }
        geometry = app.relation_geometry(relation)
        assert geometry is not None
        self.assertAlmostEqual(geometry.area, 3.0)

    def test_relation_stitches_open_member_ways(self):
        relation = {
            "members": [
                {"role": "outer", "geometry": [{"lon": 0, "lat": 0}, {"lon": 1, "lat": 0}]},
                {"role": "outer", "geometry": [{"lon": 1, "lat": 0}, {"lon": 1, "lat": 1}]},
                {"role": "outer", "geometry": [{"lon": 1, "lat": 1}, {"lon": 0, "lat": 1}]},
                {"role": "outer", "geometry": [{"lon": 0, "lat": 1}, {"lon": 0, "lat": 0}]},
            ]
        }
        geometry = app.relation_geometry(relation)
        assert geometry is not None
        self.assertAlmostEqual(geometry.area, 1.0)

    def test_geojson_deduplication_and_clip(self):
        element = {"type": "way", "id": 1, "tags": {"building": "yes"}, "geometry": [{"lon": 0, "lat": 0}, {"lon": 2, "lat": 0}, {"lon": 2, "lat": 2}, {"lon": 0, "lat": 2}, {"lon": 0, "lat": 0}]}
        data = app.convert_to_geojson([element, element], [0, 0, 2, 2], None, box(0, 0, 1, 1))
        self.assertEqual(len(data["features"]), 1)
        self.assertEqual(data["features"][0]["geometry"]["type"], "Polygon")

    def test_load_study_area_reprojects_shapefile(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "area.shp"
            writer = shapefile.Writer(str(path))
            writer.field("id", "N")
            writer.poly([[[0, 0], [0, 111325.14], [111319.49, 111325.14], [111319.49, 0], [0, 0]]])
            writer.record(1)
            writer.close()
            path.with_suffix(".prj").write_text(app.CRS.from_epsg(3857).to_wkt(), encoding="utf-8")
            area = app.load_study_area(path, None)
        self.assertAlmostEqual(area.bounds[2], 1.0, places=3)
        self.assertAlmostEqual(area.bounds[3], 1.0, places=3)

    def test_reprojection_preserves_multipolygon_and_hole(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "multipart.shp"
            original = MultiPolygon([box(0, 0, 400, 400).difference(box(100, 100, 200, 200)), box(600, 600, 700, 700)])
            with path.with_suffix(".dbf").open("w+b") as dbf, shapefile.Writer(
                shp=str(path), shx=str(path.with_suffix(".shx")), dbf=dbf
            ) as writer:
                writer.field("id", "N")
                writer.shape(mapping(original))
                writer.record(1)
            area = app.load_study_area(path, "EPSG:3857")
        self.assertEqual(area.geom_type, "MultiPolygon")
        self.assertEqual(len(area.geoms), 2)
        self.assertEqual(sum(len(part.interiors) for part in area.geoms), 1)
        self.assertAlmostEqual(area.bounds[2], 0.00628820698884, places=11)
        self.assertAlmostEqual(area.bounds[3], 0.00628820697622, places=11)

    def test_invalid_way_ring_is_discarded_with_reason(self):
        element = {"type": "way", "id": 1, "geometry": [{"lon": 0, "lat": 0}, {"lon": 1, "lat": 1}]}
        data = app.convert_to_geojson([element], [0, 0, 1, 1], None, None)
        self.assertEqual(data["features"], [])
        self.assertEqual(data["metadata"]["diagnostics"]["invalid_geometry"], 1)

    def test_incomplete_relation_is_discarded_with_reason(self):
        relation = {"type": "relation", "id": 3, "members": [{"role": "outer", "geometry": [{"lon": 0, "lat": 0}]}, {"role": "outer", "geometry": [{"lon": 1, "lat": 1}]}]}
        data = app.convert_to_geojson([relation], [0, 0, 1, 1], None, None)
        self.assertEqual(data["features"], [])
        self.assertEqual(data["metadata"]["diagnostics"]["incomplete_relation"], 1)

    def test_relation_member_way_is_not_emitted_twice(self):
        relation = {
            "type": "relation",
            "id": 10,
            "members": [
                {"type": "way", "ref": 5, "role": "outer", "geometry": [{"lon": 0, "lat": 0}, {"lon": 1, "lat": 0}]},
                {"type": "way", "ref": 5, "role": "outer", "geometry": [{"lon": 1, "lat": 0}, {"lon": 1, "lat": 1}]},
                {"type": "way", "ref": 5, "role": "outer", "geometry": [{"lon": 1, "lat": 1}, {"lon": 0, "lat": 1}]},
                {"type": "way", "ref": 5, "role": "outer", "geometry": [{"lon": 0, "lat": 1}, {"lon": 0, "lat": 0}]},
            ],
        }
        way = {"type": "way", "id": 5, "geometry": [{"lon": 0, "lat": 0}, {"lon": 1, "lat": 0}, {"lon": 1, "lat": 1}, {"lon": 0, "lat": 1}, {"lon": 0, "lat": 0}]}
        data = app.convert_to_geojson([relation, way], [0, 0, 1, 1], None, None)
        self.assertEqual([feature["properties"]["osm_type"] for feature in data["features"]], ["relation"])
        self.assertEqual(data["metadata"]["diagnostics"]["duplicate_member_way"], 1)

    def test_incomplete_relation_does_not_hide_valid_member_way(self):
        relation = {
            "type": "relation",
            "id": 11,
            "members": [
                {"type": "way", "ref": 5, "role": "outer", "geometry": [{"lon": 0, "lat": 0}, {"lon": 1, "lat": 0}]},
                {"type": "way", "ref": 5, "role": "outer", "geometry": [{"lon": 2, "lat": 2}, {"lon": 3, "lat": 3}]},
            ],
        }
        way = {"type": "way", "id": 5, "geometry": [{"lon": 0, "lat": 0}, {"lon": 1, "lat": 0}, {"lon": 1, "lat": 1}, {"lon": 0, "lat": 1}, {"lon": 0, "lat": 0}]}
        data = app.convert_to_geojson([relation, way], [0, 0, 1, 1], None, None)
        self.assertEqual(len(data["features"]), 1)
        self.assertEqual(data["features"][0]["properties"]["osm_id"], 5)
        self.assertEqual(data["metadata"]["diagnostics"]["incomplete_relation"], 1)
        self.assertEqual(data["metadata"]["diagnostics"]["duplicate_member_way"], 0)

    def test_node_element_is_unsupported(self):
        data = app.convert_to_geojson([{"type": "node", "id": 7}], [0, 0, 1, 1], None, None)
        self.assertEqual(data["features"], [])
        self.assertEqual(data["metadata"]["diagnostics"]["unsupported_element"], 1)

    def test_diagnostics_metadata_contains_all_keys(self):
        data = app.convert_to_geojson([], [0, 0, 1, 1], None, None)
        self.assertEqual(tuple(data["metadata"]["diagnostics"]), app.DIAGNOSTIC_KEYS)

    def test_building_values_filter_keeps_selected_types(self):
        element_yes = {"type": "way", "id": 1, "tags": {"building": "yes"}, "geometry": [{"lon": 0, "lat": 0}, {"lon": 1, "lat": 0}, {"lon": 1, "lat": 1}, {"lon": 0, "lat": 1}, {"lon": 0, "lat": 0}]}
        element_house = {"type": "way", "id": 2, "tags": {"building": "house"}, "geometry": [{"lon": 2, "lat": 0}, {"lon": 3, "lat": 0}, {"lon": 3, "lat": 1}, {"lon": 2, "lat": 1}, {"lon": 2, "lat": 0}]}
        data = app.convert_to_geojson([element_yes, element_house], [0, 0, 3, 3], None, None, building_values={"yes"})
        self.assertEqual(len(data["features"]), 1)
        self.assertEqual(data["features"][0]["properties"]["osm_id"], 1)
        self.assertEqual(data["metadata"]["diagnostics"]["filtered_elements"], 1)

    @unittest.skipUnless(app.fiona is not None, "需要安装 fiona 才能测试 GeoPackage 输出")
    def test_write_geopackage_preserves_features_and_metadata(self):
        diagnostics = {"invalid_geometry": 1, "incomplete_relation": 0, "non_polygon": 1, "duplicate_member_way": 0, "unsupported_element": 2, "filtered_elements": 0}
        data = {
            "metadata": {"crs": "EPSG:4326", "diagnostics": diagnostics},
            "features": [
                {"type": "Feature", "properties": {"osm_id": 1, "building:levels": "2", "名称": "测试建筑"}, "geometry": {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]]}},
                {"type": "Feature", "properties": {"osm_id": 2, "building:levels": "3"}, "geometry": {"type": "MultiPolygon", "coordinates": [[[[2, 0], [3, 0], [3, 1], [2, 1], [2, 0]]], [[[4, 0], [5, 0], [5, 1], [4, 1], [4, 0]]]]}},
            ],
        }
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "buildings.gpkg"
            self.assertEqual(app.write_output(path, data), "GeoPackage")
            with app.fiona.open(path, layer="buildings") as source:
                schema = source.schema
                properties = [dict(feature["properties"]) for feature in source]
            self.assertEqual(len(properties), 2)
            self.assertEqual(properties[0]["osm_id"], 1)
            self.assertEqual(properties[0]["building:levels"], "2")
            self.assertEqual(properties[0]["名称"], "测试建筑")
            self.assertEqual(properties[1]["building:levels"], "3")
            self.assertEqual(schema["geometry"], "MultiPolygon")
            self.assertIn("building:levels", schema["properties"])
            self.assertIn("名称", schema["properties"])
            metadata = app.json.loads(path.with_suffix(".metadata.json").read_text(encoding="utf-8"))
            self.assertEqual(metadata["diagnostics"], diagnostics)

    def test_cache_roundtrip_and_key_changes(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            cache_dir = Path(temporary_directory)
            key = app.cache_key([0, 0, 1, 1], None)
            self.assertIsNone(app.read_cached_response(cache_dir, key))
            app.write_cached_response(cache_dir, key, {"elements": [{"type": "way", "id": 1}]})
            self.assertEqual(app.read_cached_response(cache_dir, key), {"elements": [{"type": "way", "id": 1}]})
            self.assertIsNone(app.read_cached_response(cache_dir, app.cache_key([0, 0, 2, 2], None)))
            self.assertNotEqual(key, app.cache_key([0, 0, 1, 1], "2024-01-01T00:00:00Z"))

    def test_collect_tile_responses_uses_cache(self):
        tiles: list[list[float]] = [[0, 0, 1, 1], [1, 1, 2, 2], [2, 2, 3, 3]]
        cached = {"elements": [{"type": "way", "id": 2}]}
        calls = []

        def fake_query_tile(endpoints, bbox, timeout, retries, snapshot_date, deadline=None):
            """记录被请求的分块并返回带范围标记的响应。"""
            calls.append(list(bbox))
            return {"elements": [{"type": "way", "id": 1, "bbox": list(bbox)}]}

        with tempfile.TemporaryDirectory() as temporary_directory:
            cache_dir = Path(temporary_directory)
            app.write_cached_response(cache_dir, app.cache_key(tiles[1], None), cached)
            with mock.patch.object(app, "query_tile", side_effect=fake_query_tile):
                responses = app.collect_tile_responses(("https://example.invalid/api/interpreter",), tiles, 10, 0, None, None, 1, cache_dir, False, False)
        self.assertEqual(len(calls), 2)
        self.assertEqual(responses, [{"elements": [{"type": "way", "id": 1, "bbox": tiles[0]}]}, cached, {"elements": [{"type": "way", "id": 1, "bbox": tiles[2]}]}])

    def test_collect_tile_responses_parallel_preserves_order(self):
        tiles: list[list[float]] = [[0, 0, 1, 1], [1, 1, 2, 2], [2, 2, 3, 3], [3, 3, 4, 4]]

        def fake_query_tile(endpoints, bbox, timeout, retries, snapshot_date, deadline=None):
            """按与输入相反的顺序制造完成延迟，并返回带范围标记的响应。"""
            time.sleep(0.05 * (len(tiles) - tiles.index(bbox)))
            return {"elements": [{"type": "way", "id": 1, "bbox": list(bbox)}]}

        with mock.patch.object(app, "query_tile", side_effect=fake_query_tile):
            responses = app.collect_tile_responses(("https://example.invalid/api/interpreter",), tiles, 10, 0, None, None, 4, None, False, False)
        self.assertEqual([response["elements"][0]["bbox"] for response in responses], tiles)

    def test_write_shapefile_preserves_features_and_sidecars(self):
        diagnostics = {"invalid_geometry": 2, "incomplete_relation": 0, "non_polygon": 1, "duplicate_member_way": 0, "unsupported_element": 3, "filtered_elements": 0}
        data = {
            "metadata": {"crs": "EPSG:4326", "diagnostics": diagnostics},
            "features": [
                {"type": "Feature", "properties": {"osm_id": 1, "building:levels": "2", "名称": "测试建筑"}, "geometry": {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]]}},
                {"type": "Feature", "properties": {"osm_id": 2, "building:levels": "3"}, "geometry": {"type": "MultiPolygon", "coordinates": [[[[2, 0], [3, 0], [3, 1], [2, 1], [2, 0]]], [[[4, 0], [5, 0], [5, 1], [4, 1], [4, 0]]]]}},
            ],
        }
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "buildings.shp"
            self.assertEqual(app.write_output(path, data), "Shapefile")
            reader = shapefile.Reader(str(path), encoding="utf-8")
            try:
                self.assertEqual(len(reader), 2)
            finally:
                reader.close()
            self.assertTrue(path.with_suffix(".prj").exists())
            self.assertTrue(path.with_suffix(".cpg").exists())
            mapping = app.json.loads(path.with_suffix(".fields.json").read_text(encoding="utf-8"))
            self.assertIn("building:levels", mapping.values())
            self.assertIn("名称", mapping.values())
            metadata = app.json.loads(path.with_suffix(".metadata.json").read_text(encoding="utf-8"))
            self.assertEqual(metadata["diagnostics"], diagnostics)

    def test_write_shapefile_supports_empty_features(self):
        """要素为空时仍应生成合法的 Shapefile，并回退到 osm_id 字段。"""
        diagnostics = {"invalid_geometry": 0, "incomplete_relation": 0, "non_polygon": 0, "duplicate_member_way": 0, "unsupported_element": 0, "filtered_elements": 0}
        data = {"metadata": {"crs": "EPSG:4326", "diagnostics": diagnostics}, "features": []}
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "buildings.shp"
            self.assertEqual(app.write_output(path, data), "Shapefile")
            reader = shapefile.Reader(str(path), encoding="utf-8")
            try:
                self.assertEqual(len(reader), 0)
                self.assertIn("osm_id", [field[0] for field in reader.fields[1:]])
            finally:
                reader.close()
            self.assertTrue(path.with_suffix(".shp").exists())
            self.assertTrue(path.with_suffix(".shx").exists())
            self.assertTrue(path.with_suffix(".dbf").exists())
            self.assertTrue(path.with_suffix(".metadata.json").exists())
            metadata = app.json.loads(path.with_suffix(".metadata.json").read_text(encoding="utf-8"))
            self.assertEqual(metadata["diagnostics"], diagnostics)


if __name__ == "__main__":
    unittest.main()
