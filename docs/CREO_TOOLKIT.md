# Creo TOOLKIT 服务（cadmcp_tk）设计与协议

> 状态：首期面向 Creo 10.0（Visual Studio 2022，x86e_win64）。源码在 `creo_toolkit/`，需在装有 Creo + TOOLKIT 的 Windows 上编译。

## 1. 为什么、怎么接

CREOSON（J-Link）能打开模型、读写参数、建视图、导出，但不能从零建特征、标尺寸、写注释、建表格。
使用方持有 Creo TOOLKIT 授权时：

| 能力 | 走哪条路 |
|---|---|
| 打开/参数/再生/保存/导出、一般视图与投影视图、BOM 路径、改尺寸（修改现有模型） | CREOSON（已实现，保留） |
| 从零建模（拉伸、旋转、孔、型腔、凸台、圆角倒角、基准、装饰螺纹） | **cadmcp_tk**（本文） |
| 出图细节（尺寸、注释、表格、基准/公差/粗糙度符号、剖视、球标） | **cadmcp_tk**（本文） |

`cadmcp_tk.exe` 是 TOOLKIT **异步模式**程序：启动后 `ProEngineerConnect` 连到已运行的 Creo 会话（同一台机器），
在 `127.0.0.1:<port>`（默认 9057）监听 TCP，单线程逐条处理请求并直接调用 TOOLKIT。不用 DLL 插件模式，
原因：DLL 模式下 TOOLKIT 只能在 Creo 主线程调用，要收网络请求得绕线程；异步程序崩溃不拖垮 Creo，重启调试方便。

## 2. 传输协议

- TCP，UTF-8，**每行一个 JSON 对象**（`\n` 结尾，JSON 内不含裸换行）。
- 请求：`{"id": 17, "cmd": "drw.note", "args": {...}}`
- 应答：`{"id": 17, "ok": true, "result": {...}}` 或
  `{"id": 17, "ok": false, "error": "说明", "code": "PRO_TK_E_NOT_FOUND"}`（code 为 ProError 名或 `BAD_ARGS` / `UNKNOWN_CMD` / `EXCEPTION`）。
- 单位：**长度 mm，角度 deg**（模型用 mmNs 单位制；C++ 端负责与模型/图纸单位换算）。
- 图纸坐标：**图纸左下角为原点，mm**（与规划层 `DrawingPlan` 一致；C++ 端换算成图纸单位）。
- 模型坐标：零件默认坐标系（`PRT_CSYS_DEF`），mm。
- 名称：字符串 UTF-8，C++ 端转 `wchar_t`（`ProName` 最长 31 字符，超长报 BAD_ARGS）。
- 服务端出错不得崩溃：每条命令包在 try/catch 中，TOOLKIT 返回非 `PRO_TK_NO_ERROR` 即应答 ok=false。

## 3. 命令

### 3.1 会话（cmd_session.cpp）
| cmd | args | result |
|---|---|---|
| `ping` | – | `{"creo": "10.0.x", "toolkit": "..." }` |
| `model.open` | `file`（完整路径） | `{"name", "type": "part|assembly|drawing"}` |
| `model.new_part` | `name`, `start_part`（可空：空则 `ProSolidCreate` 并设 mmNs 单位） | `{"name"}` |
| `model.regenerate` | `name` | `{"status": "ok|errors", "failed": [特征名]}` |
| `model.save` | `name`, `dir`（可空） | `{"path"}` |
| `model.modified` | `name`（用含扩展名的会话模型名） | `{"modified": bool}` |
| `model.feature_status` | `name` | `{"features": [{"name","id","type","status"}]}` |
| `model.param_set` | `name`, `param`, `value`, `type`（string/double/int/bool） | – |

### 3.2 建模（cmd_model.cpp）
所有特征命令都带 `model`（模型名）与 `feature`（新特征名，创建后 `ProModelitemNameSet`），返回 `{"id": 特征 id}`。
草图截面统一用 **2D 实体列表**，坐标为草绘平面内 (u, v)，mm：
`{"type":"line","p1":[u,v],"p2":[u,v]}`、`{"type":"arc","center":[u,v],"r":R,"a0":deg,"a1":deg}`、`{"type":"circle","center":[u,v],"r":R}`。
草绘平面 `plane` 为 `{"ref": "TOP|FRONT|RIGHT", "offset": mm, "datum": "已有基准面名称"}`。省略 `datum` 时，非零偏移会创建 `<feature>_PLN`。指定 `datum` 时，特征使用该原生基准面作为草绘参照，`ref` 和 `offset` 给出构造草绘时的坐标系。
平面 → 模型坐标约定：TOP：u=+X，v=+Y，法向 +Z；FRONT：u=+X，v=+Z，法向 −Y；RIGHT：u=+Y，v=+Z，法向 +X。

**IR 坐标 → Creo 坐标**：协议中的模型坐标一律是平台 IR 坐标（Z 向上）。Creo 默认 Y 向上，C++ 端在边界做刚体旋转
`IR (x, y, z) → Creo (x, z, −y)`。于是 IR 的 TOP/FRONT/RIGHT 正好是 Creo 默认基准面 TOP/FRONT/RIGHT，
CREOSON 按命名视图 FRONT/TOP/RIGHT 建的工程图视图与规划层一致。偏移基准面沿参照面正法向偏移（IR TOP→+Z，FRONT→−Y，RIGHT→+X）。
草绘 (u, v) → IR 三维点 → Creo 三维点 → 用 `ProSectionLocationGet` 的逆矩阵得截面二维坐标，不依赖草绘器 H/V 约定。

**实现说明**：`feat.hole` 用拉伸切除实现——同一组孔的所有孔口圆放在一个草图里，沉孔一级、钻孔一级；沉头孔用 D×D 倒角
（D = (csink − d)/2）；`drill_point` 首期不建钻尖（返回 `"drill_point": "omitted"`，剖视由规划层画出）。
`feat.cosmetic_thread` 用 `PRO_FEAT_THREAD` 元素树（ProThread.h）：孔特征中每个孔（圆柱面按轴线去重）建一个简单螺纹，起始面取孔拉伸特征的草绘平面，盲深 `length`；结果 `{"id": 第一个, "features": [全部]}`，其余命名 `<feature>_2`…
`feat.pattern_points` 预留，不注册。

厚度由独立数值参数给出的简单拉伸件可保留原生板厚关系。请求 `report_dimension` 时，TOOLKIT 按元素树返回拉伸深度或基准偏移尺寸，结果字段 `dimension` 给出 Creo 原生符号。平台通过 CREOSON 写入模型关系，再生并回读成功后才保存。顶部未指定固定高度的孔及型腔会以 `MP_Top` 为草绘参照，跟随顶面移动。厚度关系会避开同时驱动其他几何的参数。

拉伸件顶面和底面无配合公差的普通圆通孔使用同组 `CADMCP_DIA_<孔组>` 数值参数。参数以毫米存储，模型关系按模型单位驱动每个圆的直径。`feat.hole` 响应的 `diameters` 给出对应尺寸符号列表。工程图引线文字使用 `&CADMCP_DIA_<孔组>:att_mdl`，并显示 `mm`。保存前比较标注的求值结果与引线所指的原生圆边。

简单矩形安装板保存逐组孔元数据。孔草图投影两条板边，并将每个圆心以两条独立原生尺寸定位。调用 `feat.hole` 返回草图尺寸对应的模型符号。平台把板边距离转换成零件坐标系中的有符号 X/Y 值。通过 `model.plate_holes` 从现有切除特征回读 Creo 实体圆柱壁、原生直径尺寸和特征 ID。建模、改版、读档和发布时检查实际孔心、直径、贯穿范围、圆柱面面积和实体体积。一孔由多个圆柱面构成时合并同轴面。新图纸保留原生坐标标注与所定位孔的对应关系，并在刷新、读档和导出时对照当前孔心。使用新控制需要重新编译并加载 TOOLKIT 桥接器。 [PTC 投影草图示例](https://support.ptc.com/help/creo_toolkit/protoolkit_pma/r12/usascii/creo_toolkit/api/samples/Ug3DSection_c.html)

直肩轴的轴段长度与外径用 `CADMCP_SHAFT_L<n>`、`CADMCP_SHAFT_D<n>` 控制，同轴通孔用 `CADMCP_BORE_D1` 控制。各阶梯基准和 `MP_End1` 的偏移由原生长度关系式累加。`model.shaft_geometry` 从单实体回读圆柱面的轴、直径、轴向范围、内外方向及原生轴端基准。平台在保存、回读、发布和导出时核对关系式、形状及实体体积。

| cmd | 关键 args |
|---|---|
| `model.shaft_geometry` | `name`（返回 `cylinders` 和 `end_datum`，长度用 mm，坐标遵循 IR） |
| `model.plate_holes` | `name`, `features`（现有孔组切除特征名；返回逐组特征 ID、直径尺寸符号和圆柱数据，长度和面积分别用 mm 和 mm²，坐标遵循 IR） |
| `model.shaft_section` | `name`, `section`（用 FRONT 基准面创建过轴线的原生剖截面） |
| `feat.extrude` | `plane`, `entities`, `depth`, `direction`（`normal`/`reverse`/`both`）, `op`（`add`/`cut`）, `through_all`（bool，cut 用）, `report_dimension`（要求有深度值）, `report_diameters`（创建并返回圆形草图的驱动直径符号） |
| `feat.revolve` | `plane`（含轴线的草绘面）, `entities`（闭合半截面）, `axis`（`{"p1":[u,v],"p2":[u,v]}` 草绘中心线）, `angle`（默认 360）, `op` |
| `feat.hole` | `face`（`top|bottom|front|back|left|right`）, `points`（模型坐标孔口中心列表）, `diameter`, `depth`, `through`, `cbore`（`[直径, 深度]`或 null）, `csink`（直径或 null）, `drill_point`（bool，盲孔 118° 尖）, `datum`（可选，已有草绘基准面）, `report_diameters`（为每个孔圆创建原生直径）, `position_datums`（矩形安装板的两条外缘拾取点，返回逐孔 X/Y 原生尺寸符号） |
| `feat.cosmetic_thread` | `hole_feature`（孔特征名）, `major_diameter`, `length`；轴外螺纹改用 `edge_point`（螺纹圆柱面端部圆边上一点）+ `start_edge_point`（起始端面上一条边上的点），按边的邻面取圆柱面与起始平面 |
| `feat.round` | `edges`（模型坐标的边中点列表）, `radius` |
| `feat.chamfer` | `edges`, `distance` |
| `datum.plane` | `ref`（`TOP|FRONT|RIGHT|<面名>`）, `offset`, `report_dimension` |
| `datum.axis` | `p1`, `p2`（模型坐标） |
| `datum.point` | `at`（模型坐标） |
| `datum.csys` | `origin`, `x_dir`, `y_dir`（IR 模型坐标），新建时 `editable` 保留位移和旋转控制，传 `id` 时重定义同一特征 |
| `datum.csys_readback` | `model`（`.prt` 或 `.asm`）、`feature` → 原生特征 `id`、坐标系 `geometry_id` 和 IR 坐标中的实测 `frame`（mm） |
| `feat.pattern_points` | 预留（首期孔用 `points` 多点一次建） |

### 3.3 出图（cmd_drawing.cpp）
视图由 CREOSON 建（视图名与 `creo/drawing.py` 的 `view_name()` 一致，如 `V_FRONT`），本服务只做细节。
所有命令带 `drawing`（图纸名）。带 `view` 的命令可按视图名找 `ProView`；需要选中模型边线的命令给 **图纸坐标点**，
C++ 端在该视图内找投影距离最近的模型边（容差 1.5 mm 图纸），找不到应答 `PRO_TK_E_NOT_FOUND`。

| cmd | 关键 args |
|---|---|
| `drw.note` | `text`（可多行）, `at`（文字左下角）, `height`（mm，默认 3.5）, `leader_to`（图纸点或 null：有则引线指向该点处的模型边）, `view`（引线所属视图）, `shaft_rim`（轴向位置及直径，mm，以实际圆边作为引线参照）, `plate_table_mark`（受管孔号或原点，按图纸坐标变换安放） |
| `drw.update_note` | `id`, `text` → 修改单行注释内容，保留原生 ID、位置及引线 |
| `drw.dim` | `view`, `kind`（`linear|diameter|radius|ordinate`）, `p1`, `p2`（被标注边上的点；diameter/radius 只用 p1；ordinate 的 p1 为基准轮廓边、p2 为要素边，孔量到圆心）, `at`（尺寸文字位置）, `orient`（`h|v|aligned`；ordinate 须 h/v）, `text`（覆盖文字，可空；如 `Φ20k6`）, `tol`（可选 `[上偏差, 下偏差]` mm，原生正负公差叠写显示；应答带 tol_set 布尔）, `shaft_rims`（两组轴向位置及圆边直径）, `symbol`（设置原生尺寸符号）, `base_from`（可选，复用同视图中已有坐标尺寸的原生基线）, `pitch`（可选，线性孔距的原生前后缀） → 首个坐标尺寸使用 `ProDrawingOrdbaselineCreate`，后续使用 `ProDrawingDimToOrdinate`；p2 与基准同一条边时只返回基线 |
| `drw.delete_ordinate` | `view`, `id`（图纸自有且关联原生基线的坐标尺寸 ID） → 删除指定坐标尺寸，返回其 ID |
| `drw.delete_plate_pitch` | `view`, `id`（图纸自有且有平台孔距符号的线性尺寸 ID） → 删除已登记的节距标注，返回其 ID |
| `drw.datum` | `view`, `at`（贴边点）, `label` → 创建原生基准标记，Creo 根据所选的边和点放置标记。回读 `id`、字母、显示及附着状态。 |
| `drw.gtol` | `view`, `at`（被测要素点，null 表示不带引线）, `pos`, `type`（flatness/position/... 与 IR 同名）, `value`（mm）, `diameter`（bool）, `datums`（按顺序，至多三个字母） → `{"id", "type", "value_mm", "diameter", "datums", "attached", "shown"}` |
| `drw.gtol_readback` | `view`, `id`（图纸自有的原生形位公差 ID） → 返回与 `drw.gtol` 相同的字段，可用于重新打开已保存图纸后的核对 |
| `drw.surface_finish` | `view`, `at`（可为 null：自由放在 `pos`）, `pos`, `ra`（µm）, `removal`（`required|prohibited`）, `angle`（可选，度，逆时针） → 在图纸中创建可编辑的系统粗糙度符号，回读 `id`、`roughness_text`、`attached` 和 `shown`。 |
| `drw.table` | `origin`（左下角）, `columns`（`[{"title","width"}]`）, `rows`（字符串二维表）, `row_height`（默认 6）, `header_bottom`（bool：GB 明细表表头在下）, `sheet`（可选，从 1 开始，默认当前页） → `{"id", "rows", "cols"}` |
| `drw.plate_hole_table` | `id`（孔表 ID）, `notes`（孔号及原点注释 ID，可带新的图纸毫米位置）, `cells`（X/Y 坐标修改，每格含行列、孔号及原值） → 原生表格范围、单元格 ID、原始及显示文字、图纸注释及引线圆边中心。纯读取时传空的坐标修改列表。写入后需再生并重新读取验证。 |
| `drw.delete_table` | `id`（原生表格 ID） → `{"id"}` |
| `drw.section` | `parent`（画剖切线的视图，显示剖切箭头；local 可空）, `replaces`（被设为剖视的已有视图）, `label`, `kind`（full/step/half/local）, `cut_points`（模型坐标折线，在零件顶面上；full/half/local 取前两点）, `center`（视图位置，仅校验）, `boundary`（local 必填：局部区域闭合折线，图纸 mm） → `ProXSectionOffsetCreate` 建剖截面（一段=平面剖，多段=阶梯剖）后 `ProDrawingView2DSectionSet`；half 的分界面为垂直剖切线的默认基准面 |
| `drw.shaft_view` | `model`, `view`, `section`, `at`, `scale` → 创建轴线水平的原生主视图并指定模型中的纵向全剖 |
| `drw.removed_section` | `view`（CREOSON 已建的沿轴线观察视图，如 V_SEC_A）, `label`（剖截面名，如 A）, `z`（剖切位置：IR Z 坐标=轴向，mm）, `parent`（画剖切箭头的视图，可空）, `half_span`（剖切线半长，默认 500） → 偏移剖截面（平面 IR z=const）+ 2D 剖视 + 只显示切面（`ProDrawingView2DSectionAreaSet`） |
| `drw.detail_view` | `parent`（父视图）, `view`（新视图别名，如 V_DET_I；后续 drw.dim 用它）, `circle`（`[cx, cy, r]` 图纸 mm：放大区域）, `center`（放大图位置，图纸 mm）, `scale`（放大比例，如 5） → 圆内最近模型边作参考点 + 圆形样条边界 → `ProDrawingViewDetailCreate` → `ProDrawingViewScaleSet`；返回 `{"view", "scale_set"}` |
| `drw.line` | `points`（两个图纸点）, `font`（线型名，默认 SOLIDFONT；点画线 CTRLFONT）, `width`（mm，0 = 默认）, `view`（可空：关联视图） → `ProDtlentityCreate`（草绘直线）；返回 `{"font_set", "width_set"}` |
| `drw.balloon` | `view`, `component`（含一个顶层实例名的列表）, `item`, `at`, `pos` → 指定实例上的引线注释 |
| `drw.native_bom_create` | `view`, `origin`, `table_directory`, `instances` → 导入目录中的 `cadmcp_bom.tbl`，按实例显示原生球标并返回表 ID |
| `drw.native_bom_readback` | `table_id` → 回读重复区域文本、行对应的原生模型、显示的 BOM 球标及实际引线实例 |
| `drw.show_axes` | `view` → 遍历零件基准轴（`ProSolidAxisVisit`），逐个 `ProAnnotationShow` 显示在该视图中（孔/圆柱中心线）；返回 `{"axes", "shown", "failed"}`，失败不中断 |
| `drw.readback` | `layout_views`（可选，原生视图名列表） → `{"dims": n, "notes": n, "tables": [{"id", "rows": [[...]], "displayed_rows": [[...]], "note_ids": [...]}], "views": [...], "symbols": n}`。请求 `layout_views` 时，还返回 `sheet_size_mm` 和以原生视图名为键的 `view_outlines_mm`，坐标为图纸毫米。 |
| `drw.sheet_sizes` | → `{"sheet_sizes_mm": [[宽, 高], ...]}`，按原生页序返回每页纸幅，单位 mm。 |
| `drw.projection` | 可选 `projection` → 设置第一角 `first_angle` 或第三角 `third_angle`，返回原生回读结果 `{"projection": "first_angle"}`。省略时只读取。 |
| `drw.regenerate` | → `{"sheet_count": n}`。在已显示的图纸中逐页切换并再生，恢复原活动页。 |
| `drw.annotations` | `section_view`（可选，要验证的轴类主视图）、`include_dimension_targets`（可选，布尔值） → 读取已显示的线性和坐标尺寸、图纸单位和注释。请求几何引用时，对可完整识别附着对象的图纸原生线性尺寸返回 `attachment_targets`。注释包含已求值文字、符号文字及圆边引线附着信息。指定视图时额外回读原生剖切类型、轴向投影、被剖实体数量和剖面线状态。 |
| `drw.annotation_references` | → `{"items": [...]}`。逐页记录可见原生尺寸、基准标记、带附着的备注、形位公差框格及粗糙度符号。通用字段为 `kind`、`id`、`sheet`、`references`、`dangling` 和 `targets`。尺寸和基准附带所属视图及模型标识，基准在 `content` 中返回字母。框格使用承载它的图纸注释 ID，并在 `content` 中返回原生框格 ID、公差类型、含符号的公差字符串、基准顺序和附着类型。能确定单位的单值框格还返回 `tolerance`，内含公差类型、毫米值、直径符号及基准顺序。粗糙度符号回读原生 `roughness_height` 可变字段和引线。 |

`drw.dim` 可以拾取零件视图和装配视图中的模型边。装配视图遍历显示的零件实例，使用完整组件路径将每条候选边变换到视图所在的图纸，所选边附带具体实例路径。实机验收时应检查跨两个零件的总高尺寸，以及同一个零件在不同实例重复使用时的附着位置。

`drw.gtol` 创建原生形位公差框格，按图纸符号字体写入直径符号，并用参考视图的模型单位换算公差值。创建后回读类型、毫米值、基准字母顺序、显示状态和引线关联。带引线的框格须指向选中的模型边。随孔标注排布的位置度框格使用自由放置。重新编译并加载 TOOLKIT 桥接器后使用新协议。 [PTC 形位公差接口](https://support.ptc.com/help/creo_toolkit/protoolkit_plus/usascii/creo_toolkit/api/dita/progtol_h.html) · [PTC 公差框格附着接口](https://support.ptc.com/help/creo_toolkit/protoolkit_pma/r12/usascii/creo_toolkit/api/dita/progtolattach_h.html)

直肩空心轴使用模型 `FRONT` 平面上的原生全剖，轴向尺寸关联模型圆边，外径及孔径通过带原生引线的参数化注释显示。刷新图纸时按当前直径重新求配合偏差，原地更新注释文字。保存、归档回读及 PDF 导出时核对剖视状态、圆边附着点、尺寸实测值和配合文字。

### 3.4 装配（cmd_assembly.cpp）
所有装配命令带 `asm`（装配名）。打开/参数/再生/保存仍用 §3.1 的 `model.*`（`name` = 装配名）。
位姿 `transform` 为 **IR 坐标** 的 4×4 齐次矩阵（列向量约定：`p_asm = T · p_comp`，平移在第 4 列，mm），
C++ 端换算为 Creo 坐标：`T_creo = Q · T · Qᵀ`，Q 为 IR→Creo 的旋转 `(x, y, z) → (x, z, −y)`，再转成 `ProMatrix`（行向量约定）。

| cmd | 关键 args |
|---|---|
| `asm.new` | `name`, `start_asm`（可空：空则 `ProSolidCreate(PRO_ASSEMBLY)` 并设 mmNs） → `{"name"}` |
| `asm.add_component` | `file`（零件/子装配完整路径，未在会话中则先打开）, `name`（实例 id，服务端记住实例 id 与元件特征 id 的对应，供后续 `target` 引用）, `transform`（4×4，IR）, `csys`（可空，含 `ref` 元件坐标系名、`target` 目标实例 id 或 null=装配本身、`target_ref` 目标坐标系名、`required` 可选） → `{"id": 元件特征 id, "placement": "csys|fixed"}`。`required` 要求实际重合约束成立，且求解位姿符合 `transform`。 |
| `asm.occurrences` | 可选 `include_constraints`、`include_coordinate_targets` → 装配特征的 ID、名称和状态，以及各活动实例的 ID、模型与求解后位姿。位姿使用 Creo 行向量矩阵，平移单位为 mm。启用约束时还返回每个实例的放置约束类型、属性以及 Mate/Align 距离偏置。偏置使用装配模型单位。同时启用坐标系目标时还返回可解析的目标组件路径和坐标系 ID。 |
| `asm.move_fixed` | `id`（已登记的顶层组件特征 ID），`transform`（IR 4×4，平移单位 mm） → 更新只使用单个固定约束的实例位姿并恢复该约束。调用者负责再生、保存及冷读校验。 |
| `asm.offset_csys` | `name`（装配管理的坐标系名），`frame`（IR 4×4，平移单位 mm），`id`（可选，原坐标系特征 ID） → 建立偏移坐标系或按原特征 ID 修改其位姿，并返回特征 ID。 |
| `asm.interference` | – → `{"pairs": [{"components": [顶层实例名, 顶层实例名], "component_paths": [[特征 ID, ...], [特征 ID, ...]], "volume_mm3": v}]}`。精确计算全局实体干涉，实例路径从根装配一直记录到相交零件。 |

## 4. Python 端
- `src/cadmcp/adapters/creo/toolkit.py`：`ToolkitClient(host, port)`：`call(cmd, **args)`，超时、id 递增、ok=false 抛 `ToolkitError(code, msg)`。
- 装配：`creo/compile.py` 的 `compile_assembly_tk(spec, asm, files, library_root)` → `tk.asm.*` + `tk.model.*`。
- 建模：`creo/compile.py` 的 `compile_part_tk(spec, resolved)` → `NativeOp("tk.<cmd>", args)`；CREOSON 只做打开/参数/保存。
- 出图：`creo/drawing.py` 现有 `ext.cadmcp_*` 粗粒度命令改为逐项 `tk.drw.*`（坐标来自规划层：`Dim.extra["label"]`、`sheet_pts`、`sheet_pos`、`sheet_at`，`hole_table_box` 等；尺寸文字放置点用 `detailing.dim_text_pos`——有 `text_x` 时 x 取 `text_x`）。
- 测试用 `tests/fake_toolkit.py`：本地线程起一个假服务，按本文 schema 校验 args（缺必填/多余键报 BAD_ARGS）。

## 5. 编译与部署（Windows）
见 `creo_toolkit/README.md`：CMake + VS2022，`PROTOOLKIT_DIR` 指向 `<Creo>\Common Files\protoolkit\x86e_win64`；
运行时需 Creo 已启动，`cadmcp_tk.exe --port 9057`；`config.yaml` 中 creo 目标加 `toolkit: {host, port}`。
