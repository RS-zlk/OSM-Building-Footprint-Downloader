#!/usr/bin/env python3
"""Download current or historical OSM building footprints as GeoJSON, SHP or GeoPackage."""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import http.client
import importlib.util
import json
import math
import os
import ssl
import struct
import sys
import time
import threading
import uuid
from collections import Counter
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from itertools import product
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

# Prefer the active Conda environment's projection database over an inherited
# base-environment path. This must happen before importing pyproj.
_PROJ_DATA = Path(sys.prefix) / "share" / "proj"
if _PROJ_DATA.is_dir():
    os.environ["PROJ_DATA"] = str(_PROJ_DATA)
    os.environ["PROJ_LIB"] = str(_PROJ_DATA)

import shapefile  # noqa: E402
from pyproj import CRS, Transformer, datadir  # noqa: E402
from shapely import STRtree, transform, wkt as shapely_wkt  # noqa: E402
from shapely.errors import ShapelyError  # noqa: E402
from shapely.geometry import LineString, MultiPolygon, Polygon, mapping, shape  # noqa: E402
from shapely.ops import linemerge, unary_union  # noqa: E402

try:
    import certifi
except ImportError:
    certifi = None  # type: ignore[assignment]

try:
    # Prefer Fiona's bundled database for pip wheels over inherited system paths.
    fiona_spec = importlib.util.find_spec("fiona")
    if not _PROJ_DATA.is_dir() and fiona_spec and fiona_spec.origin:
        fiona_proj_data = Path(fiona_spec.origin).parent / "proj_data"
        if (fiona_proj_data / "proj.db").is_file():
            os.environ["PROJ_DATA"] = str(fiona_proj_data)
            os.environ["PROJ_LIB"] = str(fiona_proj_data)
    import fiona
except ImportError:
    fiona = None  # type: ignore[assignment]

FIONA_REQUIRED = 'Writing GeoPackage requires fiona. Install it with pip install "osm-building-downloader[gpkg]".'
OUTPUT_ERRORS = (OSError, ValueError, RuntimeError, shapefile.ShapefileException) + ((fiona.errors.FionaError,) if fiona is not None else ())

DEFAULT_ENDPOINTS = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
)
USER_AGENT = "osm-building-downloader/2.2 (local data export)"
# 丢弃与过滤诊断项的固定顺序，保证 CLI 摘要与元数据输出稳定
DIAGNOSTIC_KEYS = ("invalid_geometry", "incomplete_relation", "non_polygon", "duplicate_member_way", "unsupported_element", "filtered_elements")
MAX_RETRY_AFTER_SECONDS = 120
CURRENT_CACHE_MAX_AGE = 24 * 60 * 60

if _PROJ_DATA.is_dir():
    datadir.set_data_dir(str(_PROJ_DATA))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Download OSM building footprints within a WGS84 extent.")
    extent = parser.add_mutually_exclusive_group(required=True)
    extent.add_argument("--bbox", nargs=4, type=float, metavar=("SOUTH", "WEST", "NORTH", "EAST"), help="WGS84 extent, ordered south west north east.")
    extent.add_argument("--shp", type=Path, help="Study-area ESRI Shapefile. Its geometry is used to clip results.")
    extent.add_argument("--polygon", help="Study-area WGS84 Polygon/MultiPolygon in WKT. Its geometry is used to clip results.")
    parser.add_argument("--output", type=Path, required=True, help="Destination .geojson, .json, .shp, or .gpkg path.")
    parser.add_argument("--building-values", help="逗号分隔的 building 取值；留空表示全部。")
    parser.add_argument("--cache-dir", type=Path, help="分块响应缓存目录，用于断点续跑。")
    parser.add_argument("--refresh-cache", action="store_true", help="忽略已有缓存并重新请求每个分块。")
    parser.add_argument("--jobs", type=int, default=1, help="并行分块查询数，取值 1-8（默认: 1）。")
    parser.add_argument("--endpoint", action="append", help="Overpass API URL. Repeat to define fallback endpoints.")
    parser.add_argument("--date", help="Optional historical OSM snapshot in ISO 8601 UTC, e.g. 2024-01-01T00:00:00Z.")
    parser.add_argument("--timeout", type=int, default=120, help="Overpass and HTTP timeout in seconds (default: 120).")
    parser.add_argument("--retries", type=int, default=2, help="Retries per endpoint after a transient failure (default: 2).")
    parser.add_argument("--deadline", type=int, default=0, help="整次运行的总时限（秒），0 表示不限制。")
    parser.add_argument("--tile-size", type=float, default=0.05, help="Maximum tile width/height in degrees; use 0 to disable splitting (default: 0.05).")
    parser.add_argument("--max-tiles", type=int, default=2_000, help="Safety limit for generated query tiles (default: 2000).")
    parser.add_argument("--shp-crs", help="Override the input SHP CRS, e.g. EPSG:3857. Otherwise its .prj file is required.")
    parser.add_argument("--progress-json", action="store_true", help="Emit JSON events prefixed with @osm on stdout.")
    parser.add_argument("--save-raw", type=Path, help="Optional path to save raw Overpass responses as JSON.")
    return parser.parse_args()


def validate_bbox(bbox: list[float]) -> None:
    south, west, north, east = bbox
    if not (-90 <= south < north <= 90 and -180 <= west < east <= 180):
        raise ValueError("Invalid bbox. Expected -90 <= south < north <= 90 and -180 <= west < east <= 180.")


def parse_snapshot_date(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError("Invalid --date. Use ISO 8601 UTC, e.g. 2024-01-01T00:00:00Z.") from error
    if parsed.tzinfo is None or parsed.utcoffset() != timezone.utc.utcoffset(parsed):
        raise ValueError("Invalid --date. Specify UTC with Z or +00:00.")
    return parsed.strftime("%Y-%m-%dT%H:%M:%SZ")


def load_study_area(path: Path, crs_override: str | None) -> Any:
    """Load all polygonal SHP features, transform them to WGS84, and dissolve them."""
    try:
        with shapefile.Reader(str(path)) as reader:
            geometries = [shape(record.shape.__geo_interface__) for record in reader.shapeRecords() if record.shape.shapeType != shapefile.NULL]
    except (OSError, struct.error, shapefile.ShapefileException, ShapelyError) as error:
        raise ValueError(f"Could not read shapefile {path}: {error}") from error
    if not geometries:
        raise ValueError(f"Shapefile {path} contains no geometries.")
    if not all(geometry.geom_type in {"Polygon", "MultiPolygon"} for geometry in geometries):
        raise ValueError("--shp must contain Polygon or MultiPolygon features.")
    if crs_override:
        source_crs = CRS.from_user_input(crs_override)
    else:
        prj_path = path.with_suffix(".prj")
        if not prj_path.exists():
            raise ValueError(f"Missing {prj_path.name}. Provide --shp-crs to specify the shapefile CRS.")
        source_crs = CRS.from_wkt(prj_path.read_text(encoding="utf-8"))
    try:
        for index, geometry in enumerate(geometries, start=1):
            if geometry.is_empty or not geometry.is_valid:
                raise ValueError(f"Shapefile {path} contains an empty or invalid polygon at feature {index}.")
        area = unary_union(geometries)
        if source_crs != CRS.from_epsg(4326):
            transformer = Transformer.from_crs(source_crs, "EPSG:4326", always_xy=True)

            def reproject(coords: Any) -> Any:
                projected = coords.copy()
                projected[:, 0], projected[:, 1] = transformer.transform(coords[:, 0], coords[:, 1])
                return projected

            area = transform(area, reproject)
        if area.is_empty or not area.is_valid:
            raise ValueError(f"Study-area geometry in {path} is empty or invalid.")
    except ShapelyError as error:
        raise ValueError(f"Could not process geometry in {path}: {error}") from error
    west, south, east, north = area.bounds
    validate_bbox([south, west, north, east])
    return area


def load_polygon_wkt(text: str) -> Any:
    """Parse and validate an inline WGS84 Polygon or MultiPolygon WKT string."""
    raw = text.strip()
    if not raw:
        raise ValueError("Invalid --polygon: WKT string is empty.")
    try:
        geometry = shapely_wkt.loads(raw)
    except ShapelyError as error:
        raise ValueError(f"Invalid --polygon WKT: {error}") from error
    if geometry.is_empty or geometry.geom_type not in {"Polygon", "MultiPolygon"}:
        raise ValueError("--polygon must be a non-empty Polygon or MultiPolygon WKT.")
    if not geometry.is_valid:
        raise ValueError("--polygon geometry is invalid (e.g. self-intersecting). Please redraw without crossing edges.")
    west, south, east, north = geometry.bounds
    if not all(math.isfinite(value) for value in (south, west, north, east)):
        raise ValueError("--polygon coordinates must be finite WGS84 values.")
    validate_bbox([south, west, north, east])
    return geometry


def tile_grid(bbox: list[float], tile_size: float) -> tuple[int, int]:
    """Count rows and columns without allocating edges or tiles."""
    validate_bbox(bbox)
    if not math.isfinite(tile_size) or tile_size < 0:
        raise ValueError("--tile-size must be finite and non-negative.")
    if tile_size == 0:
        return 1, 1
    south, west, north, east = bbox

    def count(start: float, end: float) -> int:
        span = end - start
        ratio = span / tile_size
        if not math.isfinite(ratio):
            raise ValueError("--tile-size is too small for --max-tiles.")
        # Subtraction of nearby coordinates can lose precision before division.
        nearest = round(ratio)
        tolerance = 4 * max(math.ulp(start), math.ulp(end), math.ulp(span))
        if nearest and abs(nearest * tile_size - span) <= tolerance:
            return nearest
        return max(1, math.ceil(ratio))

    return count(south, north), count(west, east)


def split_bbox(bbox: list[float], tile_size: float, max_tiles: int) -> list[list[float]]:
    rows, columns = tile_grid(bbox, tile_size)
    if tile_size == 0:
        return [bbox]
    if max_tiles < 1:
        raise ValueError("--max-tiles must be at least 1.")
    south, west, north, east = bbox
    if rows * columns > max_tiles:
        raise ValueError(f"Query would create {rows * columns} tiles, exceeding --max-tiles={max_tiles}. Increase --tile-size or --max-tiles.")

    def intervals(start: float, end: float, n: int) -> list[tuple[float, float]]:
        edges = [start]
        for index in range(1, n):
            edge = start + index * tile_size
            if edges[-1] < edge < end:
                edges.append(edge)
        edges.append(end)
        return list(zip(edges, edges[1:]))

    latitudes = intervals(south, north, rows)
    longitudes = intervals(west, east, columns)
    return [[s, w, n, e] for s, n in latitudes for w, e in longitudes]


def tile_progress_line(index: int, total: int, bbox: list[float]) -> str:
    """返回单个分块查询的进度行，包含分块序号与四至范围。"""
    return f"[tile {index}/{total}] south={bbox[0]} west={bbox[1]} north={bbox[2]} east={bbox[3]}"


def overpass_query(bbox: list[float], timeout: int, snapshot_date: str | None) -> str:
    south, west, north, east = bbox
    date_clause = f'[date:"{snapshot_date}"]' if snapshot_date else ""
    return f'[out:json][timeout:{timeout}]{date_clause};(way["building"]({south},{west},{north},{east});relation["building"]["type"="multipolygon"]({south},{west},{north},{east}););out geom;'


def _ssl_context() -> ssl.SSLContext:
    """构造 HTTPS 校验上下文：在系统默认证书之外补充 certifi，避免打包环境缺少 CA 证书链。"""
    context = ssl.create_default_context()
    if certifi is not None:
        cafile = certifi.where()
        if cafile and Path(cafile).is_file():
            context.load_verify_locations(cafile=cafile)
    return context


def fetch_json(endpoint: str, query: str, timeout: float) -> dict[str, Any]:
    """请求 Overpass 接口并解析 JSON，超时值由调用方直接决定。"""
    request = Request(endpoint, data=urlencode({"data": query}).encode("utf-8"), headers={"User-Agent": USER_AGENT})
    with urlopen(request, timeout=timeout, context=_ssl_context()) as response:
        return json.load(response)


def retry_after_seconds(value: str | None) -> float | None:
    """解析 Retry-After 响应头，支持纯数字秒与 HTTP-date，无法解析时返回 None。"""
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        seconds = float(text)
        return max(seconds, 0.0) if math.isfinite(seconds) else None
    except ValueError:
        pass
    try:
        target = parsedate_to_datetime(text)
    except (ValueError, OverflowError):
        return None
    if target.tzinfo is None:
        target = target.replace(tzinfo=timezone.utc)
    return max((target - datetime.now(timezone.utc)).total_seconds(), 0.0)


def valid_overpass_geometry(points: Any) -> bool:
    """Missing geometry is handled by feature diagnostics, malformed points require a retry."""
    if points is None:
        return True
    if not isinstance(points, list):
        return False
    for point in points:
        if not isinstance(point, dict):
            return False
        for key in ("lon", "lat"):
            value = point.get(key)
            try:
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                    return False
            except OverflowError:
                return False
    return True


def valid_osm_identity(item: Any, key: str) -> bool:
    return isinstance(item, dict) and item.get("type") in ("way", "node", "relation") and type(item.get(key)) is int


def checked_response(response: Any) -> dict[str, Any]:
    """Overpass can report a failed or partial query with HTTP 200."""
    if not isinstance(response, dict) or not isinstance(response.get("elements"), list):
        raise http.client.HTTPException("Invalid Overpass response: expected an elements list.")
    remark = str(response.get("remark") or "").lower()
    if any(marker in remark for marker in ("error", "timeout", "timed out")):
        raise http.client.HTTPException(f"Overpass: {remark}")
    for element in response["elements"]:
        if not valid_osm_identity(element, "id"):
            raise http.client.HTTPException("Invalid Overpass element.")
        tags = element.get("tags")
        if tags is not None and (not isinstance(tags, dict) or isinstance(tags.get("building"), (list, dict))):
            raise http.client.HTTPException("Invalid Overpass tags.")
        if not valid_overpass_geometry(element.get("geometry")):
            raise http.client.HTTPException("Invalid Overpass geometry.")
        members = element.get("members")
        if members is None:
            continue
        if not isinstance(members, list):
            raise http.client.HTTPException("Invalid Overpass members.")
        for member in members:
            if not valid_osm_identity(member, "ref"):
                raise http.client.HTTPException("Invalid Overpass member type or ref.")
            if member.get("role") is not None and not isinstance(member["role"], str):
                raise http.client.HTTPException("Invalid Overpass member role.")
            if not valid_overpass_geometry(member.get("geometry")):
                raise http.client.HTTPException("Invalid Overpass member geometry.")
    return response


def query_tile(endpoints: Iterable[str], bbox: list[float], timeout: int, retries: int, snapshot_date: str | None, deadline: float | None = None) -> dict[str, Any]:
    """查询单个分块，按端点与重试次数请求，并遵守总时限与 Retry-After。"""
    endpoints = tuple(endpoints)
    if not endpoints:
        raise ValueError("At least one Overpass endpoint is required.")
    query = overpass_query(bbox, timeout, snapshot_date)
    errors: list[str] = []
    for index, endpoint in enumerate(endpoints):
        for attempt in range(retries + 1):
            request_timeout = float(timeout + 15)
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("已超出总时限（--deadline）")
                request_timeout = min(request_timeout, remaining)
            try:
                return checked_response(fetch_json(endpoint, query, request_timeout))
            except (OSError, http.client.HTTPException, json.JSONDecodeError, UnicodeDecodeError) as error:
                errors.append(f"{endpoint} (attempt {attempt + 1}): {error}")
                if attempt == retries:
                    continue
                wait = retry_after_seconds(error.headers.get("Retry-After")) if isinstance(error, HTTPError) and error.headers else None
                if wait is None:
                    wait = min(2**attempt, 4)
                if deadline is not None and wait >= deadline - time.monotonic():
                    raise TimeoutError("重试等待将超出总时限（--deadline）") from error
                if wait > MAX_RETRY_AFTER_SECONDS:
                    if index + 1 < len(endpoints):
                        break
                    wait = min(2**attempt, 4)
                time.sleep(wait)
    raise RuntimeError("All Overpass requests failed:\n" + "\n".join(errors))


def cache_key(bbox: list[float], snapshot_date: str | None) -> str:
    """根据范围和快照时刻生成稳定的缓存键。"""
    payload = json.dumps({"bbox": list(bbox), "snapshot_date": snapshot_date}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def read_cached_response(cache_dir: Path, key: str, max_age: float | None = None) -> dict[str, Any] | None:
    """读取分块缓存响应，文件不存在时返回 None。"""
    path = cache_dir / f"{key}.json"
    if not path.exists():
        return None
    if max_age is not None and time.time() - path.stat().st_mtime >= max_age:
        return None
    try:
        return checked_response(json.loads(path.read_text(encoding="utf-8")))
    except (json.JSONDecodeError, UnicodeDecodeError, http.client.HTTPException):
        return None


def write_cached_response(cache_dir: Path, key: str, response: dict[str, Any]) -> None:
    """先写临时文件再原子替换，避免中断留下半截缓存。"""
    cache_dir.mkdir(parents=True, exist_ok=True)
    temporary = cache_dir / f"{key}.{uuid.uuid4().hex}.tmp"
    try:
        temporary.write_text(json.dumps(response, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, cache_dir / f"{key}.json")
    finally:
        temporary.unlink(missing_ok=True)


def collect_tile_responses(endpoints: Iterable[str], tiles: list[list[float]], timeout: int, retries: int, snapshot_date: str | None, deadline: float | None, jobs: int, cache_dir: Path | None, refresh_cache: bool, show_progress: bool, on_progress: Callable[[str], None] | None = None, on_done: Callable[[int, int], None] | None = None) -> list[dict[str, Any]]:
    """按分块收集 Overpass 响应，支持缓存命中与并行执行。"""
    endpoints = tuple(endpoints)
    if not endpoints:
        raise ValueError("At least one Overpass endpoint is required.")

    def fetch(item: tuple[int, list[float]]) -> dict[str, Any]:
        """处理单个分块：输出进度、读取缓存、必要时请求并写回缓存。"""
        index, tile = item
        if on_progress is not None:
            on_progress(tile_progress_line(index, len(tiles), tile))
        elif show_progress:
            print(tile_progress_line(index, len(tiles), tile), flush=True)
        if cache_dir is not None:
            key = cache_key(tile, snapshot_date)
            if not refresh_cache:
                cached = read_cached_response(cache_dir, key, CURRENT_CACHE_MAX_AGE if snapshot_date is None else None)
                if cached is not None:
                    return cached
        response = query_tile(endpoints, tile, timeout, retries, snapshot_date, deadline)
        if cache_dir is not None:
            write_cached_response(cache_dir, key, response)
        return response

    lock = threading.Lock()

    def process(item: tuple[int, list[float]]) -> dict[str, Any]:
        response = fetch(item)
        if on_done is not None:
            with lock:
                on_done(item[0], len(tiles))
        return response

    items = list(enumerate(tiles, start=1))
    if jobs <= 1:
        return [process(item) for item in items]
    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as executor:
        return list(executor.map(process, items))


def fetch_and_convert(*, bbox: list[float], snapshot_date: str | None, clip_geometry: Any | None, endpoints: Iterable[str], timeout: int, retries: int, deadline: float | None, tile_size: float, max_tiles: int, jobs: int, cache_dir: Path | None, refresh_cache: bool, building_values: set[str] | None, show_progress: bool, on_progress: Callable[[str], None] | None = None, on_done: Callable[[int, int], None] | None = None) -> tuple[dict[str, Any], list[list[float]], list[dict[str, Any]]]:
    """分块查询并转换为 GeoJSON，同时返回分块范围与原始响应，供命令行与适配器复用。"""
    tiles = split_bbox(bbox, tile_size, max_tiles)
    raw_responses = collect_tile_responses(endpoints, tiles, timeout, retries, snapshot_date, deadline, jobs, cache_dir, refresh_cache, show_progress, on_progress, on_done)
    elements = [element for response in raw_responses for element in response.get("elements", [])]
    data = convert_to_geojson(elements, bbox, snapshot_date, clip_geometry, building_values=building_values)
    data["metadata"]["query_tiles"] = len(tiles)
    return data, tiles, raw_responses


def polygon_from_ring(coordinates: list[dict[str, float]]) -> Polygon | None:
    points = [(point["lon"], point["lat"]) for point in coordinates]
    if len(points) < 4 or points[0] != points[-1]:
        return None
    polygon = Polygon(points)
    return polygon if polygon.is_valid and not polygon.is_empty else None


Point = tuple[float, float]
RingPath = tuple[Point, ...]
MAX_RING_SEARCH_STEPS = 4096


def _components(paths: list[RingPath]) -> Iterable[list[RingPath]]:
    """Partition by original way endpoints only, without noding interior crossings."""
    adjacent: dict[Point, list[int]] = {}
    for i, path in enumerate(paths):
        for endpoint in (path[0], path[-1]):
            adjacent.setdefault(endpoint, []).append(i)
    for start in list(adjacent):
        if start not in adjacent:
            continue
        pending = [start]
        indices: set[int] = set()
        while pending:
            for i in adjacent.pop(pending.pop(), []):
                if i not in indices:
                    indices.add(i)
                    pending.extend((paths[i][0], paths[i][-1]))
        yield [paths[i] for i in indices]


def _planar_rings(paths: list[RingPath]) -> list[Polygon] | None:
    """Trace faces keeping the interior to the left. Shared edges count twice."""
    counts = Counter(min(path, path[::-1]) for path in paths)
    directed = [edge for path in counts for edge in (path, path[::-1])]
    outgoing: dict[Point, list[int]] = {}
    angles = []
    for i, edge in enumerate(directed):
        (x, y), (a, b) = edge[:2]
        angles.append(math.atan2(b - y, a - x))
        outgoing.setdefault(edge[0], []).append(i)

    # i ^ 1 reverses a directed path. Take the clockwise neighbor of the
    # reverse, never a U-turn. Tied tangents need explicit endpoint pairing.
    successor = [0] * len(directed)
    for edges in outgoing.values():
        edges.sort(key=angles.__getitem__)
        for j, edge_id in enumerate(edges):
            previous = edges[j - 1]
            if angles[previous] == angles[edge_id]:
                return None
            successor[edge_id ^ 1] = previous

    owner = [-1] * len(directed)
    faces: list[list[int]] = []
    polygons = []
    exterior = []
    for start in range(len(directed)):
        if owner[start] != -1:
            continue
        current = start
        boundary: list[int] = []
        coords: list[Point] = []
        while owner[current] == -1:
            owner[current] = len(faces)
            boundary.append(current)
            coords.extend(directed[current][:-1])
            current = successor[current]
        if len(coords) < 3:
            return None
        polygon = Polygon(coords)
        if not polygon.exterior.is_ccw:
            exterior.append(len(faces))
        faces.append(boundary)
        polygons.append(polygon)
    if len(exterior) != 1:
        return None

    # Across a single way exactly one face belongs to this role. Across a
    # duplicated way both do. Starting outside removes the arbitrary pairing
    # of two rings that touch at more than one vertex.
    multiplicity = list(counts.values())
    selected = {exterior[0]: 0}
    while exterior:
        face = exterior.pop()
        for edge_id in faces[face]:
            other = owner[edge_id ^ 1]
            value = multiplicity[edge_id // 2] - selected[face]
            if value not in (0, 1) or selected.get(other, value) != value:
                return None
            if other not in selected:
                selected[other] = value
                exterior.append(other)
    rings = [polygon for i, polygon in enumerate(polygons) if selected.get(i)]
    if len(selected) != len(faces) or not rings or any(r.is_empty or not r.is_valid for r in rings):
        return None
    return rings


class _SearchLimit(Exception):
    """The relation could not be resolved within its shared search budget."""


def _step(budget: Iterator[int]) -> None:
    if next(budget, None) is None:
        raise _SearchLimit


def _pairings(paths: list[RingPath], budget: Iterator[int]) -> Iterable[list[Polygon]]:
    """Bounded fallback for coincident tangents. Only whole paths can be paired."""
    adjacent: dict[Point, set[int]] = {}
    for i, path in enumerate(paths):
        for endpoint in (path[0], path[-1]):
            adjacent.setdefault(endpoint, set()).add(i)
    # Sibling alternatives share the remaining-edge set until actually explored.
    pending: list[tuple[set[int], int | None, RingPath, list[Polygon]]] = [(set(range(len(paths))), None, (), [])]
    while pending:
        _step(budget)
        unused, taken, chain, rings = pending.pop()
        if taken is not None:
            unused = unused - {taken}
        if not unused:
            if not chain:
                yield rings
            continue
        if not chain:
            first = next(iter(unused))
            pending.append((unused, first, paths[first], rings))
            continue
        options = {}
        directions: Counter[Point] = Counter()
        neighbors = adjacent[chain[-1]] & unused
        for i in neighbors:
            _step(budget)
            path = paths[i]
            if path[0] != chain[-1]:
                path = path[::-1]
            options[path] = i
            directions[path[1]] += 1
        forced = next((p for p, n in directions.items() if 2 * n > len(neighbors)), None)
        for continuation, i in options.items():
            if forced is not None and continuation[1] != forced:
                continue
            joined = chain + continuation[1:]
            if joined[0] == joined[-1]:
                ring = Polygon(joined)
                if ring.is_valid and not ring.is_empty and not any(ring.overlaps(r) or ring.equals(r) for r in rings):
                    pending.append((unused, i, (), [*rings, ring]))
            elif LineString(joined).is_simple:
                pending.append((unused, i, joined, rings))


def _assemble_rings(labeled: list[tuple[bool, Polygon]]) -> Any | None:
    """Validate all components together. The smallest containing ring must have the opposite role."""
    polygons = [ring for _, ring in labeled]
    tree = STRtree(polygons)
    children: dict[int, list[Polygon]] = {}
    for i, (inner, ring) in enumerate(labeled):
        parent = None
        for j in tree.query(ring, predicate="intersects"):
            if j == i:
                continue
            other = polygons[j]
            if other.touches(ring):
                continue
            if other.covers(ring):
                if ring.equals(other):
                    return None
                if parent is None or other.area < polygons[parent].area:
                    parent = j
            elif not ring.covers(other):
                return None
        if parent is None:
            if inner:
                return None
        elif inner == labeled[parent][0]:
            return None
        elif inner:
            children.setdefault(parent, []).append(ring)
    parts = [ring.difference(unary_union(children[i])) if i in children else ring
             for i, (inner, ring) in enumerate(labeled) if not inner]
    geometry = unary_union(parts)
    return geometry if not geometry.is_empty and geometry.is_valid else None


def _resolve_rings(fixed: list[tuple[bool, Polygon]], groups: list[tuple[bool, list[RingPath]]]) -> Any | None:
    if any(r.is_empty or not r.is_valid for _, r in fixed):
        return None
    if not groups:
        return _assemble_rings(fixed)
    primary = list(fixed)
    planar = []
    ambiguous = []
    for inner, paths in groups:
        degree = Counter(p for path in paths for p in (path[0], path[-1]))
        if any(n % 2 for n in degree.values()):
            return None
        rings = _planar_rings(paths)
        if rings is None:
            ambiguous.append((inner, paths))
        else:
            planar.append((inner, paths))
            primary.extend((inner, r) for r in rings)
    if not ambiguous:
        result = _assemble_rings(primary)
        if result is not None:
            return result

    # Keep planar choices only while they admit a globally valid result.
    # Reuse both the earlier options and the remaining budget when unlocking them.
    budget = iter(range(MAX_RING_SEARCH_STEPS))
    result = None
    try:
        choices = []
        roles = []
        for base, additional in ((primary, ambiguous), (fixed, planar)):
            if not additional:
                continue
            for inner, paths in additional:
                options = list(_pairings(paths, budget))
                if not options:
                    return None
                choices.append(options)
                roles.append(inner)
            for combination in product(*choices):
                _step(budget)
                labeled = list(base)
                for inner, rings in zip(roles, combination):
                    labeled.extend((inner, r) for r in rings)
                candidate = _assemble_rings(labeled)
                if candidate is None:
                    continue
                if result is not None and not result.equals(candidate):
                    return None
                result = candidate
            if result is not None:
                break
    except _SearchLimit:
        return None
    return result


def relation_geometry(element: dict[str, Any]) -> Any | None:
    """拼接完整的内外环，仅从包含庭院的外环扣除庭院，保留其中的岛屿。"""
    outer_lines: list[LineString] = []
    inner_lines: list[LineString] = []
    for member in element.get("members") or []:
        role = member.get("role")
        if member.get("type") != "way" and role not in ("outer", "inner"):
            continue
        points = [(point["lon"], point["lat"]) for point in member.get("geometry") or []]
        if len(points) < 2:
            return None
        line = LineString(points)
        if not line.is_valid:
            return None
        (inner_lines if role == "inner" else outer_lines).append(line)

    fixed: list[tuple[bool, Polygon]] = []
    groups: list[tuple[bool, list[RingPath]]] = []
    for inner, lines in ((False, outer_lines), (True, inner_lines)):
        fixed.extend((inner, Polygon(line.coords)) for line in lines if line.is_closed)
        fragments = [line for line in lines if not line.is_closed]
        if not fragments:
            continue
        merged = linemerge(fragments)
        chains = [merged] if merged.geom_type == "LineString" else list(merged.geoms)
        branches = []
        for chain in chains:
            if chain.is_closed:
                fixed.append((inner, Polygon(chain.coords)))
            else:
                branches.append(tuple(chain.coords))
        groups.extend((inner, paths) for paths in _components(branches))
    return _resolve_rings(fixed, groups)


def element_geometry_with_reason(element: dict[str, Any]) -> tuple[Any | None, str | None]:
    """返回要素几何及其失败原因；成功时原因为 None。"""
    if element.get("type") == "way":
        geometry = polygon_from_ring(element.get("geometry") or [])
        return (geometry, None) if geometry is not None else (None, "invalid_geometry")
    if element.get("type") == "relation":
        geometry = relation_geometry(element)
        return (geometry, None) if geometry is not None else (None, "incomplete_relation")
    return None, "unsupported_element"


def polygonal_part(geometry: Any) -> Any | None:
    """Retain polygonal intersections even when the clip also touches an edge."""
    if geometry.is_empty:
        return None
    if geometry.geom_type in {"Polygon", "MultiPolygon"} and geometry.is_valid:
        return geometry
    if geometry.geom_type in {"GeometryCollection", "MultiPolygon"}:
        parts = [part for child in geometry.geoms if (part := polygonal_part(child)) is not None]
        if parts:
            return unary_union(parts)
    return None


def convert_to_geojson(source: Iterable[dict[str, Any]], bbox: list[float], snapshot_date: str | None, clip_geometry: Any | None, building_values: set[str] | None = None) -> dict[str, Any]:
    """把 Overpass 元素转换为 GeoJSON，并在元数据中记录丢弃诊断。"""
    member_way_refs: set[int] = set()
    diagnostics = {key: 0 for key in DIAGNOSTIC_KEYS}
    features = []
    seen: set[tuple[str, int]] = set()
    for element in source:
        osm_type, osm_id = element.get("type"), element.get("id")
        if osm_type not in {"way", "relation"} or type(osm_id) is not int:
            diagnostics["unsupported_element"] += 1
            continue
        key = (osm_type, osm_id)
        if key in seen:
            continue
        seen.add(key)
        tags = element.get("tags") or {}
        if building_values and tags.get("building") not in building_values:
            diagnostics["filtered_elements"] += 1
            continue
        geometry, reason = element_geometry_with_reason(element)
        if geometry is None:
            if reason is not None:
                diagnostics[reason] += 1
            continue
        if clip_geometry is not None:
            geometry = geometry.intersection(clip_geometry)
            if geometry.is_empty:
                continue
        geometry = polygonal_part(geometry)
        if geometry is None:
            diagnostics["non_polygon"] += 1
            continue
        if osm_type == "relation":
            member_way_refs.update(
                member["ref"] for member in element.get("members") or []
                if member.get("type") == "way" and member.get("role") != "inner" and type(member.get("ref")) is int
            )
        properties = {**tags, "osm_type": osm_type, "osm_id": osm_id}
        features.append({"type": "Feature", "properties": properties, "geometry": mapping(geometry)})
    # Only retained relations suppress member ways, regardless of input order.
    if member_way_refs:
        retained = [feature for feature in features if feature["properties"]["osm_type"] != "way" or feature["properties"]["osm_id"] not in member_way_refs]
        diagnostics["duplicate_member_way"] = len(features) - len(retained)
        features = retained
    note = "Contains OSM building ways and multipolygon relations."
    if clip_geometry is not None:
        note += " Features are clipped to the supplied study-area geometry."
    return {"type": "FeatureCollection", "metadata": {"source": "OpenStreetMap contributors, via Overpass API", "licence": "ODbL 1.0", "crs": "EPSG:4326 (WGS 84)", "query_bbox_wgs84_south_west_north_east": bbox, "requested_osm_snapshot_utc": snapshot_date, "downloaded_at_utc": datetime.now(timezone.utc).isoformat(), "note": note, "diagnostics": diagnostics}, "features": features}


def shapefile_field_name(name: str, used: set[str]) -> str:
    """Return a unique DBF-compatible field name (ASCII and at most 10 chars)."""
    normalized = "".join(character if character.isascii() and (character.isalnum() or character == "_") else "_" for character in name).upper().strip("_") or "FIELD"
    normalized = normalized[:10]
    candidate = normalized
    suffix = 1
    while candidate in used:
        suffix_text = str(suffix)
        candidate = f"{normalized[:10 - len(suffix_text)]}{suffix_text}"
        suffix += 1
    used.add(candidate)
    return candidate


def shapefile_fields(features: list[dict[str, Any]]) -> list[tuple[str, str, str, int, int]]:
    """Create DBF field definitions while preserving all feature properties."""
    property_names = sorted({name for feature in features for name in feature["properties"]})
    used: set[str] = set()
    definitions = []
    for name in property_names:
        values = [feature["properties"].get(name) for feature in features if feature["properties"].get(name) is not None]
        field_name = shapefile_field_name(name, used)
        if values and all(isinstance(value, bool) for value in values):
            definitions.append((name, field_name, "L", 1, 0))
        elif values and all(isinstance(value, int) and not isinstance(value, bool) for value in values):
            definitions.append((name, field_name, "N", 18, 0))
        elif values and all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in values):
            definitions.append((name, field_name, "F", 18, 6))
        else:
            width = max((len(str(value).encode("utf-8")) for value in values), default=1)
            definitions.append((name, field_name, "C", min(254, max(1, width)), 0))
    if 1 + sum(field[3] for field in definitions) > 65535:
        raise ValueError("DBF record exceeds 65535 bytes. Use GeoJSON or GeoPackage.")
    if 33 + 32 * len(definitions) > 65535:
        raise ValueError("Too many fields for a DBF header. Use GeoJSON or GeoPackage.")
    return definitions


SHP_OUTPUT_EXTENSIONS = (".shp", ".shx", ".dbf", ".prj", ".cpg", ".metadata.json", ".fields.json")
SHP_INPUT_EXTENSIONS = SHP_OUTPUT_EXTENSIONS + (".shp.xml", ".qpj", ".sbn", ".sbx", ".qix", ".ain", ".aih", ".ixs", ".mxs", ".atx", ".fix")


def protect_study_area(source: Path | None, output: Path, raw: Path | None = None) -> None:
    """Protect both named and resolved SHP families, including inode aliases."""
    if source is None:
        return
    sources = {source}
    for base in (source, source.resolve()):
        for ext in SHP_INPUT_EXTENSIONS:
            sources.update((base.with_suffix(ext), base.with_suffix(ext.upper())))
    targets = {output}
    if output.suffix.lower() == ".shp":
        targets.update(output.with_suffix(ext) for ext in SHP_OUTPUT_EXTENSIONS)
    elif output.suffix.lower() == ".gpkg":
        targets.add(output.with_suffix(".metadata.json"))
        targets.update(Path(str(output) + ext) for ext in ("-journal", "-wal", "-shm"))
    if raw is not None:
        targets.add(raw)

    def identity(path: Path) -> tuple[int, int] | None:
        try:
            info = path.stat()
        except FileNotFoundError:
            return None
        return info.st_dev, info.st_ino

    names = {str(path.resolve()).casefold() for path in sources}
    nodes = {node for path in sources if (node := identity(path)) is not None}
    for target in targets:
        if str(target.resolve()).casefold() in names or identity(target) in nodes:
            raise ValueError(f"输出路径与研究区 SHP 或配套文件冲突，请更换文件名或目录：{target}")


def write_geojson(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def write_shapefile(path: Path, data: dict[str, Any]) -> None:
    """Write polygon features plus CRS, metadata and DBF field mapping sidecars."""
    path.parent.mkdir(parents=True, exist_ok=True)
    features = data["features"]
    fields = shapefile_fields(features)
    if not fields:
        fields = [("osm_id", "osm_id", "N", 10, 0)]
    with shapefile.Writer(str(path), shapeType=shapefile.POLYGON, encoding="utf-8") as writer:
        for _original, field_name, field_type, size, decimal in fields:
            writer.field(field_name, field_type, size=size, decimal=decimal)
        for feature in features:
            writer.shape(feature["geometry"])
            record = []
            for original, _field_name, field_type, size, _decimal in fields:
                value = feature["properties"].get(original)
                if field_type == "C":
                    value = "" if value is None else str(value).encode("utf-8")[:size].decode("utf-8", errors="ignore")
                record.append(value)
            writer.record(*record)
    path.with_suffix(".prj").write_text(CRS.from_epsg(4326).to_wkt(), encoding="utf-8")
    path.with_suffix(".cpg").write_text("UTF-8\n", encoding="ascii")
    path.with_suffix(".metadata.json").write_text(json.dumps(data["metadata"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    field_mapping = {field_name: original for original, field_name, _type, _size, _decimal in fields}
    path.with_suffix(".fields.json").write_text(json.dumps(field_mapping, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def geopackage_columns(features: list[dict[str, Any]]) -> dict[str, str]:
    """Map original keys to unique columns without taking another tag's name."""
    names = sorted({key for feature in features for key in feature["properties"]})
    reserved = {key.casefold() for key in names}
    used = {"fid", "geom"}
    columns = {}
    for name in names:
        column = name
        suffix = 0
        while column.casefold() in used or (suffix and column.casefold() in reserved):
            suffix += 1
            column = f"{name}_{suffix}"
        used.add(column.casefold())
        columns[name] = column
    return columns


def geopackage_schema(features: list[dict[str, Any]], columns: dict[str, str] | None = None) -> dict[str, Any]:
    """按属性并集推导 GeoPackage schema，几何类型固定为 MultiPolygon。"""
    properties = {}
    for name, column in (columns or geopackage_columns(features)).items():
        values = [feature["properties"].get(name) for feature in features if feature["properties"].get(name) is not None]
        if values and all(type(value) is int for value in values):
            properties[column] = "int" if all(-2**63 <= value < 2**63 for value in values) else "str"
        elif values and all(isinstance(value, bool) for value in values):
            properties[column] = "int"
        elif values and all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in values):
            # A mixed numeric column must not round large OSM integers to binary64.
            properties[column] = "str" if any(type(value) is int and abs(value) > 2**53 for value in values) else "float"
        else:
            properties[column] = "str"
    return {"geometry": "MultiPolygon", "properties": properties}


def write_geopackage(path: Path, data: dict[str, Any]) -> None:
    """把要素写入 GeoPackage，并生成与 SHP 侧车一致的元数据文件。"""
    if fiona is None:
        raise ValueError(FIONA_REQUIRED)
    path.parent.mkdir(parents=True, exist_ok=True)
    features = data["features"]
    columns = geopackage_columns(features)
    schema = geopackage_schema(features, columns)
    try:
        with fiona.open(path, "w", driver="GPKG", schema=schema, crs="EPSG:4326", layer="buildings") as sink:
            for feature in features:
                geometry = shape(feature["geometry"])
                if geometry.geom_type == "Polygon":
                    geometry = MultiPolygon([geometry])
                properties = {}
                for name, column in columns.items():
                    value = feature["properties"].get(name)
                    field_type = schema["properties"][column]
                    if value is not None and field_type == "str":
                        value = str(value)
                    elif value is not None and field_type == "float":
                        value = float(value)
                    elif field_type == "int" and isinstance(value, bool):
                        value = int(value)
                    properties[column] = value
                sink.write({"geometry": mapping(geometry), "properties": properties})
    except fiona.errors.CRSError as error:
        raise ValueError("GeoPackage CRS error; check PROJ_DATA/PROJ_LIB for a conflicting PROJ installation: " + str(error)) from error
    path.with_suffix(".metadata.json").write_text(json.dumps(data["metadata"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def write_output(path: Path, data: dict[str, Any]) -> str:
    suffix = path.suffix.lower()
    if suffix in {".geojson", ".json"}:
        write_geojson(path, data)
        return "GeoJSON"
    if suffix == ".shp":
        write_shapefile(path, data)
        return "Shapefile"
    if suffix == ".gpkg":
        write_geopackage(path, data)
        return "GeoPackage"
    raise ValueError("--output must end in .geojson, .json, .shp, or .gpkg.")


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(errors="replace")
            except (OSError, ValueError):
                pass
    args = parse_args()
    try:
        protect_study_area(args.shp, args.output, args.save_raw)
        suffix = args.output.suffix.lower()
        if suffix not in {".geojson", ".json", ".shp", ".gpkg"} or args.output.is_dir():
            raise ValueError("--output must be a .geojson, .json, .shp, or .gpkg file.")
        if suffix == ".gpkg" and fiona is None:
            raise ValueError(FIONA_REQUIRED)
        if args.timeout <= 0:
            raise ValueError("--timeout must be positive.")
        if args.shp:
            clip_geometry = load_study_area(args.shp, args.shp_crs)
        elif args.polygon is not None:
            clip_geometry = load_polygon_wkt(args.polygon)
        else:
            clip_geometry = None
        if clip_geometry is not None:
            west, south, east, north = clip_geometry.bounds
            bbox = [south, west, north, east]
        else:
            bbox = args.bbox
        validate_bbox(bbox)
        if args.retries < 0:
            raise ValueError("--retries must be zero or greater.")
        if args.deadline < 0:
            raise ValueError("--deadline must be zero or greater.")
        if not 1 <= args.jobs <= 8:
            raise ValueError("--jobs must be between 1 and 8.")
        building_values = {value.strip() for value in args.building_values.split(",") if value.strip()} if args.building_values else None
        snapshot_date = parse_snapshot_date(args.date)
        deadline = time.monotonic() + args.deadline if args.deadline > 0 else None
        endpoints = tuple(args.endpoint) if args.endpoint else DEFAULT_ENDPOINTS
        def completed(index: int, total: int) -> None:
            print("@osm " + json.dumps(dict(event="tile_done", tile=index, total=total)), flush=True)

        show_progress = not args.progress_json and math.prod(tile_grid(bbox, args.tile_size)) > 1
        geojson, tiles, raw_responses = fetch_and_convert(
            bbox=bbox,
            snapshot_date=snapshot_date,
            clip_geometry=clip_geometry,
            endpoints=endpoints,
            timeout=args.timeout,
            retries=args.retries,
            deadline=deadline,
            tile_size=args.tile_size,
            max_tiles=args.max_tiles,
            jobs=args.jobs,
            cache_dir=args.cache_dir,
            refresh_cache=args.refresh_cache,
            building_values=building_values,
            show_progress=show_progress,
            on_done=completed if args.progress_json else None,
        )
    except (ValueError, RuntimeError, OSError) as error:
        print(f"Download failed: {error}", file=sys.stderr)
        return 1
    try:
        if args.save_raw:
            protect_study_area(args.shp, args.output, args.save_raw)
            args.save_raw.parent.mkdir(parents=True, exist_ok=True)
            args.save_raw.write_text(json.dumps({"responses": raw_responses}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        protect_study_area(args.shp, args.output, args.save_raw)
        output_format = write_output(args.output, geojson)
    except OUTPUT_ERRORS as error:
        print(f"Output failed: {error}", file=sys.stderr)
        return 1
    diagnostics = geojson["metadata"]["diagnostics"]
    if args.progress_json:
        print("@osm " + json.dumps(dict(event="written", features=len(geojson["features"]), diagnostics=diagnostics, path=str(args.output))), flush=True)
    if any(diagnostics.values()):
        print("丢弃/过滤统计：" + ", ".join(f"{key}={value}" for key, value in diagnostics.items() if value), flush=True)
    print(f"Saved {len(geojson['features'])} building footprints as {output_format} from {len(tiles)} tile(s) to {args.output}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
