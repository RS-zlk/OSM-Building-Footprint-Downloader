# 更新日志

本文件记录本项目的变更，格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)。

## [2.2.0] - 2026-12-24

### 新增

- **全新交互式桌面工作区**：重构桌面界面（`desktop.py`、`map_view.py`、`task_model.py`、`gui.py`），采用浅色/深色主题、左侧可滚动参数栏、右侧交互式地图画布与底部常驻进度/可展开实时日志面板，兼容 `1280×720` 与 `1024×640` 小屏布局。
- **无切换地图交互与手绘不规则多边形**：默认左键平移、滚轮缩放，`Shift+左键`（浏览/矩形模式也支持右键拖拽）随时框选矩形；新增鼠标逐点点击绘制不规则多边形（右键撤销/拖动平移、双击或点起点闭合、`Esc` 取消），CLI 新增 `--polygon <WKT>` 互斥参数并走真实多边形裁剪流水线。
- **多源 WGS84 在线底图预览**：新增可选 `preview` 依赖（Pillow），支持中心优先、4 槽有界并发拉取 **Esri 卫星影像**（默认）、**OSM 街道(DE)**、**OpenTopoMap** 与 **OSM 主站**，自动识别 OSM 假 200 403 拦截图并按源独立退避、断网优雅降级为经纬网格。
- **底图按需建筑矢量预览**：新增「预览建筑」按钮，按当前研究区（矩形/多边形/SHP 裁剪）、UTC 快照与建筑类型向 Overpass 拉取建筑轮廓并叠加在卫星底图上预览，内置 4 块及 0.12° 安全上限、保拓扑简化与整栋原子点数预算。
- **完整高级参数暴露与精确分块进度**：GUI 折叠面板补全 `--jobs`、`--cache-dir`/`--refresh-cache`、`--shp-crs`、`--timeout`、`--deadline`、`--max-tiles`、`--save-raw` 与一键复制等价 CLI 命令；后端抽离 O(1) 实时分块计数并新增可选 `--progress-json` 去重分块进度与最终写盘确认事件。

### 修复与加固

- **数据与状态安全**：GUI 与 CLI 双重拦截输入研究区 SHP 与主输出、侧车文件及 `--save-raw` 路径冲突以防覆盖源文件；切换 SHP 文件或重绘多边形时自动清空旧 `--shp-crs` 与在途读取状态；运行中锁定研究区与参数控件、隔离建筑与底图任务状态，并严格互斥预览查询与下载任务。
- **打包配置**：`packaging/hooks/hook-map_view.py` 条件收集 `PIL.ImageTk`、`PngImagePlugin` 与 `JpegImagePlugin`，`.github/workflows/release.yml` 同步补入 `preview` 可选依赖。

## [2.1.0]

### 变更

- 新增可选的 `basemap` 安装项，GUI 通过 TiffGetter `Client` 接收事件并分别统计成功、已有、去重、失败和取消的条目，兼容本地源码和旧版。打包按构建环境动态收集底图模块。
- 优化桌面界面跨平台字体与缩放、禁用态视觉区分、研究区预览跨度/边界标注、底图超限半径实时警示与取消按钮、快捷“打开目录”、只读日志复制/清空及居中弹窗。
- 新增 macOS `.app`/`.dmg` 打包脚本（`packaging/build_dmg.sh`）与跨平台草稿发行工作流（`.github/workflows/release.yml`，内置底图支持并同时产出 Windows `.zip` 与 macOS `.dmg`）。
- 清理未使用的预设、日期辅助函数及几何包装函数，SHP 重投影改用 Shapely 2 的数组接口，消除 `shapely.ops.transform` 弃用警告。
- 重构 README，集中说明安装、桌面操作、命令行示例和常用参数，折叠适配器 JSON 示例。

- GUI 输出位置默认改为 `data/buildings.geojson`，并保持路径显示左对齐。
- 下载失败时输出可读的失败原因，便于定位网络、参数或输出问题。
- GUI 实时显示下载子进程日志，支持取消下载并报告结束状态。
- 新增 `--deadline` 总时限与 Retry-After 响应头支持，重试等待不再固定。
- 新增 GeoPackage（`.gpkg`）输出，几何统一为 MultiPolygon 并附 `.metadata.json`。
- 新增 `--building-values` 建筑类型过滤，并记录过滤与丢弃诊断统计。
- 新增 `--cache-dir` 分块缓存与 `--refresh-cache`，支持断点续跑。
- 新增 `--jobs` 并行分块查询，输出顺序与分块顺序一致。
- 新增 `pyproject.toml` 打包配置与 `osm-buildings`、`osm-buildings-gui` 两个命令行入口。
- 新增 PyInstaller 配置，可构建 `osm-buildings-cli.exe` 与 `osm-buildings-gui.exe`。
- 新增 TiffGetter 独立契约适配器 `tiffgetter_adapter.py`，以请求/结果 JSON 与 NDJSON 事件对接外部流程。
- CI 覆盖 Ubuntu 与 Windows，执行 ruff、mypy、unittest，并在 Windows 构建并上传 exe。

### 修复

- **Shapefile 与 GeoPackage 导出**：修复 Shapefile 缺失字符串属性写入字面量 `"None"` 的问题，改为按实际 UTF-8 字节长度动态分配 DBF 字段宽度并在写出前校验 65535 字节记录与表头上限；修复 GeoPackage 混合类型列（含 `int+str`、`int+float`、`>2^53` 大整数及超出有符号 64 位范围整数）静默丢值，并自动规避大小写重名及 `fid`/`geom` 保留列冲突。
- **分块、网络与缓存健壮性**：修复 `split_bbox` 浮点误差生成零面积或倒置分块以及非法 `tile_size` 漏洞；拦截 Overpass HTTP 200 `remark` 运行时错误与损坏的响应/缓存结构（不入缓存并自动回退重试）；补齐 `IncompleteRead`/`BadStatusLine`/`ConnectionResetError` 重试、超大数值/日期型 `Retry-After` 处理、`--deadline` 统一约束与并发安全缓存写回；在 CLI 发起请求前提前校验 `--output`、`fiona`、`--timeout` 与 `--tile-size`。
- **几何构建与 SHP 裁剪**：严格要求建筑 way 首尾闭合；采用按原始端点平面面追踪 + STRtree 全局拓扑校验 + 搜索预算保护重构 multipolygon relation 拼接，支持嵌套岛屿、双点接触、共边/共点孔洞与跨分量混合回退，避免残缺 relation 误删独立建筑 way；提取裁剪后 `GeometryCollection` 中的有效多边形；在 `load_study_area` 前置校验每个要素并将 `ShapelyError` 转为可读 `ValueError`。
- **桌面界面（GUI）**：修复 SHP 模式“浏览…”按钮反向禁用；统一冻结模式（指向可执行文件目录）与源码模式的工作基准目录；补回历史快照“自定义”标签并在手改或日历选择后实时同步高亮与状态栏；加固 `_basemap_bbox` 异常处理、子进程 UTF-8 解码与取消竞态处理、底图日志去重、`.gpkg` 自动命名、SHP 预览刷新与输入校验一致性。
- **TiffGetter 适配器与环境依赖**：修复 `tiffgetter_adapter.py` 在非法 CRS、`--events` 不可写或超 `max_tiles` 时的退出码契约，收紧 `options` 严格类型与 `endpoints` URL（含 Unicode C0/C1 控制符与空主机标签）校验；对齐 `environment.yml` 与 `pyproject.toml` 依赖约束（核心依赖、`customtkinter` 与 `fiona`），移除对 `requests` 和 `pillow` 的直接声明。
