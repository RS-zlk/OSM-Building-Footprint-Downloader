"""Canvas coordinates are physical Tk pixels. No CTk scaling of mouse events."""

import concurrent.futures
import hashlib
import io
import math
import queue
import threading
import time
import tkinter as tk
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from functools import lru_cache
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import customtkinter as ctk
from shapely.geometry import shape as shapely_shape
import download_buildings as db
from task_model import parse_box, polygon_wkt

Image: Any = None
ImageTk: Any = None
try:
    from PIL import Image as _PILImage, ImageTk as _PILImageTk
except ImportError:
    pass
else:
    Image = _PILImage
    ImageTk = _PILImageTk

LIMIT = 85.0511287798066
USER_AGENT = "OSM-Building-Footprint-Downloader/2.2 (+https://github.com/RS-zlk/OSM-Building-Footprint-Downloader)"


@dataclass(frozen=True)
class TileSource:
    key: str
    label: str
    url: str
    max_zoom: int
    attribution: str


PREVIEW_SOURCES = {
    "esri": TileSource(
        "esri",
        "Esri 影像",
        "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
        18,
        "Imagery © Esri, Maxar, Earthstar Geographics",
    ),
    "osm_de": TileSource(
        "osm_de",
        "OSM 街道(DE)",
        "https://tile.openstreetmap.de/{z}/{x}/{y}.png",
        18,
        "© OpenStreetMap contributors · openstreetmap.de",
    ),
    "opentopomap": TileSource(
        "opentopomap",
        "OpenTopoMap",
        "https://a.tile.opentopomap.org/{z}/{x}/{y}.png",
        17,
        "© OpenStreetMap contributors · OpenTopoMap (CC-BY-SA)",
    ),
    "osm": TileSource(
        "osm",
        "OSM 主站(易受限)",
        "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
        19,
        "© OpenStreetMap contributors · openstreetmap.org/copyright",
    ),
}
DEFAULT_SOURCE = "esri"
SOURCE = PREVIEW_SOURCES[DEFAULT_SOURCE].url
# OSM volunteer tile servers may return a 256x256 "Access blocked 403" PNG with HTTP 200.
OSM_BLOCKED_HASHES = frozenset(
    {
        "109722facb0459991ce2c9983b3ae40232e84be7273aaa454071b50049e3d88b",
        "ed65ab236c17a3d866bd5e097c7a79b433b8bba2d590c8e5d3ff1649437c7ff1",
    }
)


class TileBlockedError(RuntimeError):
    """Raised when a tile server rejects preview requests (HTTP 403 or blocked placeholder PNG)."""


def merc(lat):
    if abs(lat) > LIMIT:
        return math.copysign(180 + (abs(lat) - LIMIT) * 10, lat)
    return math.degrees(math.asinh(math.tan(math.radians(lat))))


def latitude(y):
    if abs(y) > 180:
        return math.copysign(LIMIT + (abs(y) - 180) / 10, y)
    return math.degrees(math.atan(math.sinh(math.radians(y))))


class View:
    def __init__(self, w, h, bbox):
        self.w, self.h = w, h
        s, a, n, b = bbox
        self.lon = (a + b) / 2
        self.y = (merc(s) + merc(n)) / 2
        scale = min(w * 0.76 / max(b - a, 1e-12), h * 0.72 / max(merc(n) - merc(s), 1e-12))
        self.z = max(0, min(23, math.floor(math.log2(scale * 360 / 256))))

    @property
    def scale(self):
        return 256 * 2**self.z / 360

    def point(self, lon, lat):
        return self.w / 2 + (lon - self.lon) * self.scale, self.h / 2 + (self.y - merc(lat)) * self.scale

    def geo(self, x, y):
        return self.lon + (x - self.w / 2) / self.scale, latitude(self.y - (y - self.h / 2) / self.scale)

    def selection(self, start, end):
        a, s = self.geo(*start)
        b, n = self.geo(*end)
        return parse_box((min(s, n), min(a, b), max(s, n), max(a, b)))

    def tiles(self, source=DEFAULT_SOURCE):
        x, y = self.point(-180, LIMIT)
        count = 2**self.z
        items = [
            ((source, self.z, i, j), (x + i * 256, y + j * 256))
            for i in range(max(0, math.floor(-x / 256)), min(count, math.ceil((self.w - x) / 256)))
            for j in range(max(0, math.floor(-y / 256)), min(count, math.ceil((self.h - y) / 256)))
        ]
        cx, cy = self.w / 2, self.h / 2
        items.sort(key=lambda item: (item[1][0] + 128 - cx) ** 2 + (item[1][1] + 128 - cy) ** 2)
        yield from items


def shape_key(path, crs):
    def stamp(p):
        try:
            return p.stat().st_mtime_ns
        except FileNotFoundError:
            return None

    return path, crs, tuple(stamp(path.with_suffix(ext)) for ext in (path.suffix, ".shx", ".dbf", ".prj", ".cpg"))


@lru_cache(maxsize=4)
def preview(key):
    path, crs, _ = key
    g = db.load_study_area(path, crs or None)
    w, s, e, n = g.bounds
    simple = g.simplify(max(n - s, e - w) / 3000, preserve_topology=True)
    parts = getattr(simple, "geoms", [simple])
    rings = [(i > 0, tuple(r.coords)) for part in parts for i, r in enumerate([part.exterior, *part.interiors])]
    if any(abs(a[0] - b[0]) > 180 for _, ring in rings for a, b in zip(ring, ring[1:])):
        raise ValueError("疑似跨日界线，请拆分研究区。")
    return (s, w, n, e), rings


def tile_url(source, z, x, y):
    spec = PREVIEW_SOURCES.get(source)
    if spec is not None:
        return spec.url.format(z=z, x=x, y=y)
    return f"{source}/{z}/{x}/{y}.png"


def _polygon_rings_within_budget(geom, max_points_per_ring):
    """Return validated (is_hole, coords) rings for a Polygon/MultiPolygon with topology-preserving simplification."""
    parts = [geom] if geom.geom_type == "Polygon" else list(geom.geoms) if geom.geom_type == "MultiPolygon" else []
    if not parts:
        return None
    w, s, e, n = geom.bounds
    span = max(e - w, n - s, 1e-9)

    def collect(polygons):
        out = []
        for poly in polygons:
            if poly.is_empty or not poly.is_valid:
                return None
            ext = tuple((pt[0], pt[1]) for pt in poly.exterior.coords)
            if len(ext) < 4 or len(ext) > max_points_per_ring:
                return None
            out.append((False, ext))
            for interior in poly.interiors:
                hole = tuple((pt[0], pt[1]) for pt in interior.coords)
                if len(hole) < 4 or len(hole) > max_points_per_ring:
                    return None
                out.append((True, hole))
        return out

    direct = collect(parts)
    if direct is not None:
        return direct
    for factor in (1e-4, 5e-4, 2e-3, 1e-2, 5e-2, 2e-1):
        simplified = geom.simplify(span * factor, preserve_topology=True)
        sparts = (
            [simplified]
            if simplified.geom_type == "Polygon"
            else list(simplified.geoms)
            if simplified.geom_type == "MultiPolygon"
            else []
        )
        candidate = collect(sparts)
        if candidate is not None:
            return candidate
    return None


def extract_building_rings(geojson, max_features=3000, max_points_per_ring=200, max_total_points=120_000):
    """Extract complete drawable (is_hole, coords) rings with atomic per-building point budgeting."""
    features = geojson.get("features") or []
    total = len(features)
    rings = []
    shown = 0
    used_points = 0
    for feature in features[:max_features]:
        raw_geom = feature.get("geometry")
        if not raw_geom:
            continue
        try:
            geom = shapely_shape(raw_geom)
        except Exception:
            continue
        if geom.is_empty or geom.geom_type not in {"Polygon", "MultiPolygon"}:
            continue
        feat_rings = _polygon_rings_within_budget(geom, max_points_per_ring)
        if not feat_rings:
            continue
        feat_points = sum(len(coords) for _, coords in feat_rings)
        if used_points + feat_points > max_total_points:
            break
        rings.extend(feat_rings)
        used_points += feat_points
        shown += 1
    return rings, total, shown


@lru_cache(maxsize=128)
def fetch_tile(key):
    src, z, x, y = key
    request = Request(tile_url(src, z, x, y), headers={"User-Agent": USER_AGENT})
    with urlopen(request, timeout=5) as r:
        raw = r.read(1024 * 1024)
        if src == "osm" and hashlib.sha256(raw).hexdigest() in OSM_BLOCKED_HASHES:
            raise TileBlockedError("OSM 主站拦截了当前请求（403），请切换至 Esri 影像或 OSM 街道(DE)。")
        with Image.open(io.BytesIO(raw)) as img:
            if img.size != (256, 256):
                raise ValueError("unexpected tile size")
            return img.convert("RGB")


class Layer:
    """Rate-limited bounded concurrent tile loader with per-source backoff and clean shutdown."""

    def __init__(self):
        self.cache: dict[Any, Any] = {}
        self.pending: queue.Queue[Any] = queue.Queue(maxsize=1)
        self.results: queue.Queue[Any] = queue.Queue()
        self._lock = threading.Lock()
        self.generation = 0
        self.resume: float = 0.0
        self._source_resume: dict[str, float] = {}
        self._source_reason: dict[str, str] = {}
        self._active_source = ""
        self.offline = False
        self.blocked = False
        self._closed = False
        self._pool = None
        self.worker: threading.Thread | None = None

    def set_source(self, source):
        with self._lock:
            self._active_source = source
            until = self._source_resume.get(source, 0)
            reason = self._source_reason.get(source, "")
            self.resume = until
            self.offline = False
            self.blocked = reason == "blocked" and time.time() < until

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self.generation += 1
        try:
            self.pending.get_nowait()
        except queue.Empty:
            pass
        try:
            self.pending.put_nowait(None)
        except queue.Full:
            pass

    def request(self, keys):
        with self._lock:
            if self._closed:
                return
            self.generation += 1
            gen = self.generation
        missing = [k for k in keys if k not in self.cache]
        if not missing:
            self.offline = False
            self.blocked = False
            return
        if not self.worker:
            self.worker = threading.Thread(target=self.run, daemon=True)
            self.worker.start()
        try:
            self.pending.get_nowait()
        except queue.Empty:
            pass
        self.pending.put((gen, missing))

    def _source_key(self, key):
        return key[0] if isinstance(key, tuple) else str(key)

    def _record_error(self, src, delay, is_blocked):
        now = time.time()
        candidate = now + delay
        with self._lock:
            prev_until = self._source_resume.get(src, 0)
            prev_reason = self._source_reason.get(src, "")
            # Never shorten an active server-imposed backoff window.
            until = max(prev_until, candidate)
            if is_blocked or (prev_reason == "blocked" and prev_until > now):
                reason = "blocked"
            else:
                reason = "offline"
            self._source_resume[src] = until
            self._source_reason[src] = reason
            if not self._active_source or src == self._active_source:
                self.resume = max(self.resume, until)
            return reason

    def _fetch_one(self, generation, key):
        time.sleep(0.05)
        with self._lock:
            if self._closed or generation != self.generation:
                return None
            src = self._source_key(key)
            until = self._source_resume.get(src, self.resume if not self._active_source else 0)
            reason = self._source_reason.get(src, "blocked" if self.blocked else "offline")
        if time.time() < until:
            return (None, reason or "offline")
        try:
            img = fetch_tile(key)
        except Exception as exc:
            is_blocked = isinstance(exc, TileBlockedError) or (isinstance(exc, HTTPError) and exc.code == 403)
            delay: float = 60.0 if is_blocked else 30.0
            if isinstance(exc, HTTPError) and exc.code == 429:
                retry = exc.headers.get("Retry-After", "60") if exc.headers is not None else "60"
                try:
                    delay = max(
                        60.0, int(retry) if retry.isdigit() else parsedate_to_datetime(retry).timestamp() - time.time()
                    )
                except (ValueError, TypeError, OverflowError):
                    delay = 60.0
            # Always record backoff even if viewport generation changed, so server limits are respected.
            reason = self._record_error(src, delay, is_blocked)
            with self._lock:
                if self._closed or generation != self.generation:
                    return None
            return (None, reason)
        with self._lock:
            if self._closed or generation != self.generation:
                return None
        return (key, img)

    def run(self):
        # Single scheduler thread owns the 4-worker pool and strictly bounds total in-flight futures <= 4 across generations.
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=4)
        in_flight: dict[concurrent.futures.Future[Any], int] = {}
        current_gen: int | None = None
        current_iter: Any = iter(())
        current_aborted = False
        try:
            while True:
                with self._lock:
                    if self._closed:
                        break
                if not in_flight and current_gen is None:
                    item = self.pending.get()
                    if item is None:
                        break
                    gen, keys = item
                    with self._lock:
                        if self._closed:
                            break
                        if gen != self.generation:
                            continue
                    current_gen = gen
                    current_iter = iter(keys)
                    current_aborted = False
                else:
                    try:
                        item = self.pending.get_nowait()
                    except queue.Empty:
                        item = False
                    if item is None:
                        break
                    if item is not False:
                        gen, keys = item
                        with self._lock:
                            if self._closed:
                                break
                            if gen == self.generation:
                                current_gen = gen
                                current_iter = iter(keys)
                                current_aborted = False
                while current_gen is not None and not current_aborted and len(in_flight) < 4:
                    with self._lock:
                        if self._closed or current_gen != self.generation:
                            current_gen = None
                            break
                    try:
                        nxt = next(current_iter)
                    except StopIteration:
                        current_gen = None
                        break
                    in_flight[pool.submit(self._fetch_one, current_gen, nxt)] = current_gen
                if not in_flight:
                    continue
                done, _ = concurrent.futures.wait(
                    list(in_flight), timeout=0.05, return_when=concurrent.futures.FIRST_COMPLETED
                )
                for future in done:
                    fgen = in_flight.pop(future, None)
                    if future.cancelled():
                        continue
                    outcome = future.result()
                    if outcome is None:
                        continue
                    with self._lock:
                        active = not self._closed and fgen == self.generation
                    if not active:
                        continue
                    self.results.put((fgen, outcome[0], outcome[1]))
                    if outcome[0] is None and fgen == current_gen:
                        current_aborted = True
                        current_gen = None
        finally:
            for future in list(in_flight):
                future.cancel()
            pool.shutdown(wait=False, cancel_futures=True)

    def drain(self):
        changed = False
        while not self.results.empty():
            gen, key, img = self.results.get_nowait()
            with self._lock:
                current = self.generation
            if gen != current:
                continue
            changed = True
            if key is None or img is None:
                self.offline = True
                self.blocked = img == "blocked"
            else:
                self.offline = False
                self.blocked = False
                if len(self.cache) >= 128:
                    self.cache.pop(next(iter(self.cache)))
                self.cache[key] = ImageTk.PhotoImage(img)
        return changed


class Map(tk.Canvas):
    def __init__(self, parent, select, notice, select_polygon=None):
        super().__init__(parent, width=1, height=1, highlightthickness=0)
        self.select, self.notice = select, notice
        self.select_polygon = select_polygon
        self.mode = tk.StringVar(value="浏览")
        self.online = tk.BooleanVar(value=False)
        self.source = tk.StringVar(value=DEFAULT_SOURCE)
        self.source_label = tk.StringVar(value=PREVIEW_SOURCES[DEFAULT_SOURCE].label)
        self.layer = Layer()
        self.layer.set_source(DEFAULT_SOURCE)
        self.locked = False
        self.start = (0, 0)
        self._right_origin = (0, 0)
        self._pan_last = (0, 0)
        self._action = "none"
        self._right_dragged = False
        self.draft_points = []
        self._cursor_geo = None
        self.view = self.bounds = None
        self.rings = []
        self.buildings = []
        self.building_note = ""
        self._poll_job = None
        self.bind("<Configure>", lambda e: self.fit())
        self.bind("<MouseWheel>", lambda e: self.zoom(1 if e.delta > 0 else -1, e.x, e.y))
        self.bind("<Button-4>", lambda e: self.zoom(1, e.x, e.y))
        self.bind("<Button-5>", lambda e: self.zoom(-1, e.x, e.y))
        self.bind("<Button-1>", self.press)
        self.bind("<B1-Motion>", self.drag)
        self.bind("<ButtonRelease-1>", self.release)
        self.bind("<Double-Button-1>", self.double_click)
        self.bind("<Motion>", self.motion)
        for button in (2, 3):
            self.bind(f"<Button-{button}>", self.right_press)
            self.bind(f"<B{button}-Motion>", self.right_drag)
            self.bind(f"<ButtonRelease-{button}>", self.right_release)
        self.bind("<Escape>", lambda _e: self.cancel_draft())
        self.bind("<Return>", lambda _e: self.finish_polygon())
        self.bind("<BackSpace>", lambda _e: self.undo_vertex())
        self.bind("<Destroy>", self._on_destroy)
        self._poll_job = self.after(100, self.poll)

    def _on_destroy(self, event):
        if event.widget is not self:
            return
        if self._poll_job is not None:
            try:
                self.after_cancel(self._poll_job)
            except tk.TclError:
                pass
            self._poll_job = None
        self.layer.close()

    def set_mode(self, mode):
        self.mode.set(mode)
        self._action = "none"
        if mode != "多边形" and self.draft_points:
            self.cancel_draft()
        else:
            self.draw(False)

    def set_source(self, source_key):
        key = source_key if source_key in PREVIEW_SOURCES else DEFAULT_SOURCE
        self.source.set(key)
        self.layer.set_source(key)
        self.draw()

    def set_buildings(self, rings=(), note=""):
        self.buildings = list(rings)
        self.building_note = note
        self.draw(False)

    def cancel_draft(self):
        self._action = "none"
        if self.draft_points or self._cursor_geo is not None:
            self.draft_points = []
            self._cursor_geo = None
            self.draw(False)

    def undo_vertex(self):
        if not self.locked and self.draft_points:
            self.draft_points.pop()
            self.draw(False)

    def finish_polygon(self):
        self._action = "none"
        if self.locked or len(self.draft_points) < 3:
            if not self.locked and self.draft_points:
                self.notice("多边形至少需要点击 3 个顶点，再双击或点击起点闭合。")
            return
        try:
            wkt, bounds, rings = polygon_wkt(self.draft_points)
        except ValueError as exc:
            self.notice(str(exc))
            return
        self.draft_points = []
        self._cursor_geo = None
        if self.select_polygon:
            self.select_polygon(wkt, bounds, rings)
        else:
            self.area(bounds, rings)

    def poll(self):
        self._poll_job = None
        if self.layer.drain():
            self.draw(False)
        try:
            if self.winfo_exists():
                self._poll_job = self.after(100, self.poll)
        except tk.TclError:
            pass

    def area(self, bbox, rings=()):
        if self.bounds != bbox or self.rings != rings:
            self.bounds, self.rings = bbox, rings
            self.fit()

    def fit(self):
        self.view = View(self.winfo_width(), self.winfo_height(), self.bounds or (-50, -120, 50, 120))
        self.draw()

    def zoom(self, step, x=None, y=None):
        v = self.view
        if not v:
            return
        if x is None:
            x, y = v.w / 2, v.h / 2
        lon, lat = v.geo(x, y)
        v.z = max(0, min(23, v.z + step))
        v.lon = lon - (x - v.w / 2) / v.scale
        v.y = merc(lat) + (y - v.h / 2) / v.scale
        self.draw()

    def press(self, e):
        self.focus_set()
        self.start = (e.x, e.y)
        mode = self.mode.get()
        shift = bool(getattr(e, "state", 0) & 0x0001)
        if self.locked:
            self._action = "pan"
            return
        if mode == "多边形" and not shift:
            self._action = "polygon"
            return
        if shift or mode in ("矩形", "框选"):
            self._action = "box"
        else:
            self._action = "pan"

    def motion(self, e):
        if not self.locked and self.mode.get() == "多边形" and self.draft_points and self.view:
            self._cursor_geo = self.view.geo(e.x, e.y)
            self.draw(False)

    def drag(self, e):
        x, y = self.start
        if self._action == "box" and not self.locked:
            self.delete("drag")
            self.create_rectangle(x, y, e.x, e.y, outline="#358aff", width=2, tags="drag")
        elif self._action == "pan" or self.locked:
            v = self.view
            if not v:
                return
            v.lon += (x - e.x) / v.scale
            v.y += (e.y - y) / v.scale
            self.start = (e.x, e.y)
            self.draw()

    def release(self, e):
        self.delete("drag")
        action = self._action
        self._action = "none"
        if self.locked:
            return
        if action == "box" and self.view and min(abs(self.start[0] - e.x), abs(self.start[1] - e.y)) > 3:
            try:
                self.select(self.view.selection(self.start, (e.x, e.y)))
            except ValueError as exc:
                self.notice(str(exc))
        elif action == "polygon" and self.mode.get() == "多边形" and self.view:
            if max(abs(self.start[0] - e.x), abs(self.start[1] - e.y)) > 6:
                return
            if len(self.draft_points) >= 3:
                fx, fy = self.view.point(*self.draft_points[0])
                if math.hypot(e.x - fx, e.y - fy) <= 12:
                    self.finish_polygon()
                    return
            lon, lat = self.view.geo(e.x, e.y)
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                self.notice("点击位置超出 WGS84 经纬度有效范围。")
                return
            self.draft_points.append((lon, lat))
            self._cursor_geo = (lon, lat)
            self.draw(False)

    def double_click(self, _e):
        self._action = "none"
        if not self.locked and self.mode.get() == "多边形":
            # The preceding single-click already appended the cursor vertex; deduplicate if needed.
            if len(self.draft_points) >= 4 and self.draft_points[-1] == self.draft_points[-2]:
                self.draft_points.pop()
            self.finish_polygon()

    def right_press(self, e):
        self._right_origin = (e.x, e.y)
        self._pan_last = (e.x, e.y)
        self._right_dragged = False

    def right_drag(self, e):
        ox, oy = self._right_origin
        if math.hypot(e.x - ox, e.y - oy) > 3:
            self._right_dragged = True
        if self.locked or self.mode.get() == "多边形":
            v = self.view
            if not v:
                return
            lx, ly = self._pan_last
            v.lon += (lx - e.x) / v.scale
            v.y += (e.y - ly) / v.scale
            self._pan_last = (e.x, e.y)
            self.draw()
        else:
            self.delete("drag")
            self.create_rectangle(ox, oy, e.x, e.y, outline="#358aff", width=2, tags="drag")

    def right_release(self, e):
        self.delete("drag")
        if self.locked:
            return
        if self.mode.get() == "多边形":
            if not self._right_dragged:
                self.undo_vertex()
            return
        ox, oy = self._right_origin
        if self._right_dragged and self.view and min(abs(ox - e.x), abs(oy - e.y)) > 3:
            try:
                self.select(self.view.selection((ox, oy), (e.x, e.y)))
            except ValueError as exc:
                self.notice(str(exc))

    def draw(self, request=True):
        v = self.view
        if not v:
            return
        dark = ctk.get_appearance_mode() == "Dark"
        bg, line, ink, blue = (
            ("#17202c", "#293546", "#acbed4", "#60a5ff") if dark else ("#f1f5fa", "#dbe3ee", "#526783", "#2463df")
        )
        self.configure(bg=bg)
        self.delete("all")
        spec = PREVIEW_SOURCES.get(self.source.get(), PREVIEW_SOURCES[DEFAULT_SOURCE])
        high = abs(v.y) + v.h / 2 / v.scale > 180
        enabled = self.online.get() and not high and Image is not None and v.z <= spec.max_zoom
        tiles = dict(v.tiles(spec.key)) if enabled else {}
        if request:
            self.layer.request(tiles)
        offline = not enabled or self.layer.offline
        if not offline:
            for k, pos in tiles.items():
                if k in self.layer.cache:
                    self.create_image(*pos, image=self.layer.cache[k], anchor="nw")
        else:
            left, top = v.geo(0, 0)
            right, bottom = v.geo(v.w, v.h)
            for horiz, start, end, pixels in [(True, bottom, top, v.h), (False, left, right, v.w)]:
                target = (end - start) * (65 if horiz else 125) / pixels
                unit = 10 ** math.floor(math.log10(target))
                step = next(m * unit for m in (1, 2, 2.5, 5, 10) if m * unit >= target)
                for i in range(math.ceil(start / step), math.ceil(end / step)):
                    val = i * step
                    if abs(val) > (90 if horiz else 180):
                        continue
                    x, y = v.point(v.lon, val) if horiz else v.point(val, 0)
                    if horiz:
                        self.create_line(0, y, v.w, y, fill=line)
                    else:
                        self.create_line(x, 0, x, v.h, fill=line)
                    if (horiz and 40 < y < v.h - 35) or (not horiz and 80 < x < v.w - 45):
                        self.create_text(
                            8 if horiz else x,
                            y if horiz else 15,
                            text=f"{val:.8f}".rstrip("0").rstrip(".") + "°",
                            anchor="w" if horiz else "center",
                            fill=ink,
                            font=("Menlo", 11),
                        )
        # Render previewed OSM building vectors above basemap and below AOI boundary.
        bldg_color = "#ff8c00" if not offline else ("#fb923c" if dark else "#ea580c")
        buildings = getattr(self, "buildings", ())
        for hole, ring in buildings if isinstance(buildings, (list, tuple)) else ():
            coords = [coord for pt in ring for coord in v.point(*pt[:2])]
            if len(coords) >= 6:
                self.create_line(*coords, fill=bldg_color, width=1.6 if not hole else 1.2, dash=(2, 2) if hole else ())
        if self.bounds:
            s, w, n, e = self.bounds
            x, y = v.point(w, n)
            a, b = v.point(e, s)
            if not offline:
                self.create_rectangle(x, y, a, b, outline="#ffffff", width=4, dash=(6, 4) if self.rings else ())
            self.create_rectangle(
                x, y, a, b, outline=ink if self.rings else blue, width=2, dash=(6, 4) if self.rings else ()
            )
            for hole, ring in self.rings:
                coords = [coord for pt in ring for coord in v.point(*pt[:2])]
                if not offline:
                    self.create_line(*coords, fill="#ffffff", width=5 if not hole else 4, dash=(3, 2) if hole else ())
                self.create_line(*coords, fill=blue, width=3 if not hole else 2, dash=(3, 2) if hole else ())
            if not self.rings:
                for i in (x, a):
                    for j in (y, b):
                        self.create_oval(i - 4, j - 4, i + 4, j + 4, fill=bg, outline=blue, width=2)
            title = self.create_text(
                (x + a) / 2,
                y - 14,
                text="查询外框  ·  BBOX" if self.rings else "研究区  ·  WGS84",
                fill=ink if self.rings else blue,
            )
            if not offline:
                box = self.bbox(title)
                if box:
                    pill = self.create_rectangle(*box, fill=bg, outline=bg, width=4)
                    self.tag_lower(pill, title)
        # Render in-progress irregular polygon vertices & rubber-band segments.
        draft = getattr(self, "draft_points", ())
        if isinstance(draft, (list, tuple)) and draft:
            pts = [v.point(*pt) for pt in draft]
            if len(pts) >= 2:
                flat = [c for p in pts for c in p]
                self.create_line(*flat, fill="#ffffff", width=4)
                self.create_line(*flat, fill="#10b981", width=2)
            cursor_geo = getattr(self, "_cursor_geo", None)
            if isinstance(cursor_geo, tuple) and len(cursor_geo) == 2:
                cx, cy = v.point(*cursor_geo)
                lx, ly = pts[-1]
                self.create_line(lx, ly, cx, cy, fill="#10b981", width=2, dash=(4, 3))
                if len(pts) >= 2:
                    fx, fy = pts[0]
                    self.create_line(cx, cy, fx, fy, fill="#10b981", width=1.5, dash=(2, 4))
            for idx, (px, py) in enumerate(pts):
                r = 6 if idx == 0 and len(pts) >= 3 else 4
                fill = "#10b981" if idx == 0 else "#ffffff"
                self.create_oval(px - r, py - r, px + r, py + r, fill=fill, outline="#047857", width=2)
        bldg_note = getattr(self, "building_note", "")
        if isinstance(bldg_note, str) and bldg_note:
            btag = self.create_text(12, 16, anchor="w", text=bldg_note, fill=bldg_color)
            bbox_b = self.bbox(btag)
            if bbox_b:
                bback = self.create_rectangle(*bbox_b, fill=bg, outline=bg, width=5)
                self.tag_lower(bback, btag)
        note = "经纬网格"
        if high:
            note += " · 高纬区域"
        elif Image is None:
            note += " · 无在线底图（未安装 Pillow）"
        elif v.z > spec.max_zoom:
            note += f" · 超出{spec.label}层级（最大 Z{spec.max_zoom}）"
        elif self.online.get() and offline:
            note += " · 当前图源受限（403），请切换底图源" if getattr(self.layer, "blocked", False) is True else " · 离线"
        if not offline:
            note = f"{spec.label} · {spec.attribution}"
        tag = self.create_text(12, v.h - 16, anchor="w", text=f"Z{v.z}   {note}", fill=ink)
        back = self.create_rectangle(*self.bbox(tag), fill=bg, outline=bg, width=5)
        self.tag_lower(back, tag)
