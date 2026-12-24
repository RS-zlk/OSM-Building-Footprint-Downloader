"""Immutable execution plans, progress state and non-sensitive preferences."""

from dataclasses import dataclass, field
from pathlib import Path
import shlex
import os
import json
import tempfile
import math
from download_buildings import load_polygon_wkt, tile_grid


def polygon_wkt(points):
    """Build and validate a closed WGS84 Polygon WKT from (lon, lat) vertices."""
    pts = [(round(float(lon), 6), round(float(lat), 6)) for lon, lat in points]
    if len(pts) < 3:
        raise ValueError("多边形至少需要 3 个顶点。")
    if pts[0] != pts[-1]:
        pts.append(pts[0])
    if any(abs(a[0] - b[0]) > 180 for a, b in zip(pts, pts[1:])):
        raise ValueError("疑似跨日界线，请拆分研究区。")
    wkt = "POLYGON ((" + ", ".join(f"{lon:.6f} {lat:.6f}" for lon, lat in pts) + "))"
    geom = load_polygon_wkt(wkt)
    west, south, east, north = geom.bounds
    return wkt, (south, west, north, east), [(False, tuple(pts))]


def parse_box(values):
    if isinstance(values, str):
        values = values.replace("，", ",").strip()
        values = values.split(",") if "," in values else values.split()
    try:
        s, w, n, e = map(float, values)
    except ValueError:
        raise ValueError("请按南、西、北、东输入四个 WGS84 数值。") from None
    if w > e or w < -180 or e > 180:
        raise ValueError("西经度须小于东经度，跨日界线请拆分为两次查询。")
    if not (-90 <= s < n <= 90 and -180 <= w < e <= 180):
        raise ValueError("范围无效，请检查南 < 北、西 < 东和经纬度界限。")
    return s, w, n, e


@dataclass(frozen=True)
class Plan:
    cwd: Path
    bounds: tuple
    tile_size: float
    limit: int
    argv: tuple = ()
    destination: Path | None = None

    @property
    def grid(self):
        return tile_grid(list(self.bounds), self.tile_size)

    def check(self):
        if self.limit < 1:
            raise ValueError("分块上限至少为 1。")
        count = math.prod(self.grid)
        if count > self.limit:
            raise ValueError(f"预计 {count} 块，超过上限 {self.limit}，请调大网格或调高上限。")

    def shell(self, windows=os.name == "nt"):
        if windows:

            def quote(v):
                return "'" + str(v).replace("'", "''") + "'"

            return "Set-Location -LiteralPath " + quote(self.cwd) + " -ErrorAction Stop; & " + " ".join(map(quote, self.argv))
        return "cd " + shlex.quote(str(self.cwd)) + " && " + shlex.join(self.argv)


@dataclass
class Progress:
    structured: bool = False
    total: int = 0
    done: set = field(default_factory=set)
    written: dict | None = None

    def accept(self, line):
        if not line.startswith("@osm "):
            return False
        try:
            data = json.loads(line[5:])
        except ValueError:
            return False
        if not isinstance(data, dict):
            return False
        if (
            data.get("event") == "written"
            and type(data.get("features")) is int
            and data["features"] >= 0
            and isinstance(data.get("diagnostics"), dict)
        ):
            self.written = data
            return True
        i, total = data.get("tile"), data.get("total")
        if (
            data.get("event") != "tile_done"
            or type(i) is not int
            or type(total) is not int
            or not 1 <= i <= total
            or self.total not in (0, total)
        ):
            return False
        self.total = total
        self.done.add(i)
        return True


PREFS = Path.home() / ".osm-buildings" / "ui.json"


def preferences(path=PREFS):
    try:
        data = json.loads(path.read_text("utf8"))
        if data.get("version") == 1 and data.get("theme") in ("Light", "Dark"):
            return data["theme"]
    except (OSError, ValueError, AttributeError):
        pass
    return "Light"


def save_theme(theme, path=PREFS):
    if theme is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as f:
        json.dump(dict(version=1, theme=theme), f)
    try:
        os.replace(f.name, path)
    finally:
        Path(f.name).unlink(missing_ok=True)
