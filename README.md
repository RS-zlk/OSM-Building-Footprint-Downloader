# OSM Building Footprint Downloader

[RS-zlk/OSM-Building-Footprint-Downloader](https://github.com/RS-zlk/OSM-Building-Footprint-Downloader) 是一款 OSM 建筑轮廓下载器，提供命令行（CLI）和桌面界面（GUI），可导出 GeoJSON、Shapefile 和 GeoPackage。

## 核心特性

- 通过 Overpass API 查询最新数据或指定 UTC 时刻的历史快照。
- 按经纬度范围下载，或读取 SHP 研究区、转换坐标系并沿边界裁剪。
- 处理闭合 way 和多面关系，保留孔洞与嵌套岛屿，按 `building` 取值筛选建筑。
- 支持自动分块、并行下载、缓存续跑、失败重试和备用端点切换。
- 记录数据来源、查询范围、快照时间及过滤和丢弃统计。
- 可选接入 TiffGetter，按同一研究区下载影像底图。

## 安装

在项目根目录执行命令。推荐用 Conda 创建含桌面界面和 GeoPackage 支持的 Python 3.11 环境。

```bash
conda env create -f environment.yml
conda activate osm-buildings
```

已有 Python 3.10 及以上环境时，可用 pip 安装。仅需基础命令行时用 `pip install -e .`。

```bash
pip install -e ".[gui,gpkg]"
```

需要底图时，在所选环境中运行以下命令。请先安装 Git，以便 pip 获取指定版本的源码。

```bash
pip install -e ".[gui,gpkg,basemap]"
```

感谢 [TiffGetter](https://github.com/eryieryiya/TiffGetter) 提供底图下载能力。`basemap` 使用 `monorepo-preview.1` 的 Python 包及 GeoTIFF 依赖。
源码联调时，设置 `TIFFGETTER_HOME` 指向已配好依赖的仓库根目录，默认查找同级 `../TiffGetter`。GUI 优先导入已安装的包，随后尝试仓库的 `python/` 子目录，再兼容旧版根目录下的 `satellite_processor.py`。建筑下载可独立运行。

## 快速开始

### 桌面界面

运行 `python gui.py`。通过 pip 安装 GUI 后也可运行 `osm-buildings-gui`。

1. **建筑轮廓**　按南、西、北、东填写经纬度，或切换到“SHP 研究区”，点击“浏览…”选择文件并查看范围预览。选择输出格式后，文件扩展名自动匹配。
2. 选择“最新”、相对日期预设（1、7、30、90 天前或 1 年前）或“自定义”。可用日历选日期，时间填写 `HH:MM:SS`，均按 UTC 解释。
3. 在“高级选项”设置网格大小、重试次数、建筑类型和端点，开始建筑下载后可点击“取消下载”，完成后可点击“打开目录”查看输出文件。
4. **底图**　沿用研究区外接矩形的中心与覆盖半径，单次覆盖半径为 50–5,000 米，超限会实时标红提示，请缩小研究区。选择数据源和缩放级别，支持历史影像时可填写起止日期（不支持历史的数据源自动禁用日期输入），使用标准包下载时支持点击“取消下载”。底图按数据源、中心坐标、半径和缩放级别分目录保存，相同参数可复用已有影像。完成后查看新增、已有、去重跳过、失败和取消数量。
5. **日志**　只读查看两类任务的实时进度和错误，支持“复制日志”与“清空日志”。底图日期与 OSM 快照时间分别设置。

### 命令行

通过 pip 安装后可用 `osm-buildings` 代替 `python download_buildings.py`。使用 `--help` 查看全部参数。

**经纬度与历史快照**　坐标按 WGS84 的南、西、北、东排列。省略 `--date` 即查询最新数据。

```bash
python download_buildings.py --bbox 30.742 120.480 30.750 120.490 --date 2024-01-01T00:00:00Z --output data/wuzhen_2024.geojson
```

**SHP 研究区裁剪**　准备有效的 Polygon 或 MultiPolygon 和同名 `.prj`。程序将研究区转为 WGS84，按外接矩形查询，再沿实际边界裁剪建筑，保留相交结果中的面。

```bash
python download_buildings.py --shp data/study_area.shp --output data/study_buildings.shp
```

**大范围缓存与并行**　中断后重跑同一命令可复用已完成分块。公共服务繁忙时请降低并发或缩小范围。

```bash
python download_buildings.py --bbox 30.742 120.480 30.850 120.600 --tile-size 0.02 --cache-dir data/cache --jobs 2 --output data/buildings.gpkg
```

| 常用参数 | 用法 |
| --- | --- |
| `--shp-crs` | 缺少或需覆盖 `.prj` 时指定输入坐标系，如 `EPSG:3857` |
| `--building-values` | 逗号分隔，如 `yes,house`，默认保留全部 |
| `--tile-size`、`--max-tiles` | 默认网格边长 0.05°，设为 0 关闭分块，默认最多 2000 块 |
| `--jobs` | 并行请求数 1–8，默认 1，按分块顺序输出 |
| `--cache-dir`、`--refresh-cache` | 指定缓存目录，最新数据缓存有效期 24 小时，历史缓存不自动过期，使用 `--refresh-cache` 强制刷新 |
| `--endpoint`、`--retries` | 重复指定端点可依次切换，默认使用内置两个端点，每个端点重试 2 次 |
| `--timeout`、`--deadline` | 请求超时默认 120 秒，总时限默认 0（不限） |
| `--save-raw` | 将各分块的原始 Overpass 响应保存到指定 JSON 文件 |

服务返回运行时错误或连接中断时，程序会尝试重试或切换端点，并考虑 `Retry-After`。损坏或含运行时错误的缓存会重新请求。

## 输出格式

输出坐标系为 WGS84（EPSG:4326），文件扩展名决定格式。

- **GeoJSON**（`.geojson` 或 `.json`）在 FeatureCollection 的 `metadata` 中保存查询信息与诊断统计。
- **Shapefile**（`.shp`）请一并保留 `.shx`、`.dbf`、`.prj`、`.cpg`、`.metadata.json` 和字段映射 `.fields.json`。DBF 字段名和文本长度受限，长文本可能截断。
- **GeoPackage**（`.gpkg`）需要 Fiona，写入 `buildings` 图层，几何统一为 MultiPolygon，另附 `.metadata.json`。重名或保留字段会改名，混合类型可能转为文本。

## 与 TiffGetter 集成

GUI 通过 TiffGetter 的 Python `Client` 获取底图。反向调用时，外部流程可用独立的 `tiffgetter_adapter.py` 下载建筑。适配器直接调用本项目代码，无需安装底图包。

```bash
python tiffgetter_adapter.py --request req.json --result result.json --events events.ndjson
```

`--events` 可省略，指定后逐行记录 `log`、`progress`、`run_summary`。退出码 `0` 表示成功，`2` 表示请求读取、解析或校验失败（包括无效 SHP、CRS 或分块超限），`4` 表示下载或文件读写失败。失败时可查看结果的 `detail`，结果路径不可写时请检查退出码。

<details>
<summary>展开 req.json 与 result.json 示例</summary>

请求中可省略 `options`，显式传 `null` 会被拒绝。`aoi` 也可写成 `{"mode":"shp","path":"data/study_area.shp","crs":null}`。`formats` 支持 `geojson`、`shp`、`gpkg`，默认仅 GeoJSON。

```json
{
  "schema_version": "1.0", "request_id": "demo-1",
  "aoi": {"mode": "bbox", "bbox": [30.742, 120.480, 30.750, 120.490]},
  "options": {"date": null, "endpoints": [], "timeout": 120, "retries": 2, "deadline": 0, "tile_size": 0.05, "max_tiles": 2000, "jobs": 1, "cache_dir": null, "refresh_cache": false, "building_values": []},
  "output": {"root": "data/output/buildings", "formats": ["geojson"]}
}
```

成功结果示例（要素数仅作演示），适配器还会单独写出 `buildings.metadata.json`。

```json
{
  "schema_version": "1.0", "request_id": "demo-1",
  "status": "success", "exit_code": 0,
  "started_at": "2026-01-01T00:00:00+00:00", "finished_at": "2026-01-01T00:00:12+00:00",
  "items": [{
      "aoi_id": "demo-1", "status": "success",
      "assets": {"geojson": "data/output/buildings/buildings.geojson", "shp": null, "gpkg": null, "metadata": "data/output/buildings/buildings.metadata.json"},
      "bounds": {"min_lon": 120.48, "min_lat": 30.742, "max_lon": 120.49, "max_lat": 30.75},
      "feature_count": 128,
      "diagnostics": {"invalid_geometry": 0, "incomplete_relation": 0, "non_polygon": 0, "duplicate_member_way": 0, "unsupported_element": 0, "filtered_elements": 0},
      "detail": null
  }],
  "diagnostics": {"invalid_geometry": 0, "incomplete_relation": 0, "non_polygon": 0, "duplicate_member_way": 0, "unsupported_element": 0, "filtered_elements": 0},
  "detail": null
}
```

</details>

## 桌面打包（Windows / macOS）

在项目根目录执行打包。如需内置底图支持，请安装包含 `basemap` 的依赖（`pip install -e ".[gui,gpkg,basemap,dev]"`）。

**Windows（生成 `.exe`）**：

```powershell
python -m pip install -e ".[gui,gpkg,basemap,dev]"
python -m PyInstaller packaging/osm_buildings_cli.spec --noconfirm --distpath build/exe --workpath build/pyinstaller
python -m PyInstaller packaging/osm_buildings_gui.spec --noconfirm --distpath build/exe --workpath build/pyinstaller
```

产物位于 `build/exe/`，请将 `osm-buildings-gui.exe` 与 `osm-buildings-cli.exe` 放在同一目录。相对路径以可执行文件所在目录为准。

**macOS（生成 `.app` 与 `.dmg`）**：

```bash
python -m pip install -e ".[gui,gpkg,basemap,dev]"
PYTHON=python bash packaging/build_dmg.sh
```

产物位于 `build/release/OSM-Building-Downloader-macOS-<arch>.dmg`，已将 `osm-buildings-cli` 内置进 `OSM Building Downloader.app`。从 `.app` 启动时默认输出目录为 `~/Documents/OSM-Building-Downloader`。未公证的 `.dmg` 首次打开若遇系统拦截，可执行 `xattr -cr "/Applications/OSM Building Downloader.app"` 后再启动。

推送 `v*` 标签或在 GitHub Actions 手动运行 `Release` 工作流可同时构建 Windows 压缩包与 macOS `.dmg` 并生成草稿发行版。

## 数据范围与限制

- 查询带有 `building=*` 的闭合 way 和多面关系。缺失成员、未闭合或拓扑歧义无法解决的关系会跳过，独立合法的建筑 way 仍可保留。逐栋分析前请核查 GeoJSON 的 `metadata.diagnostics.incomplete_relation` 或侧车文件的 `diagnostics.incomplete_relation`。
- 覆盖率取决于当地 OSM 制图情况，历史查询还依赖端点保留的历史数据。请合理使用公共 Overpass 服务，超大范围可考虑 Geofabrik PBF 数据。

## 许可与贡献

使用数据时请保留 [© OpenStreetMap contributors](https://www.openstreetmap.org/copyright) 署名和 [ODbL 1.0](https://opendatacommons.org/licenses/odbl/) 许可信息。项目代码采用 [MIT 许可](LICENSE)。
欢迎提交 [Issue](https://github.com/RS-zlk/OSM-Building-Footprint-Downloader/issues) 或 Pull Request，详见[贡献指南](CONTRIBUTING.md)和[安全策略](SECURITY.md)。
