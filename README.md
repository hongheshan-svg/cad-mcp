# cad-mcp

> 专有软件，许可见 [LICENSE](LICENSE)。

**让 Claude Code / Codex / Antigravity / ChatGPT 通过 MCP 驱动机械 CAD 完成建模和出图。**

AI 根据需求写一份与 CAD 无关的**设计规格（spec）**。平台负责标准查表、规则检查、出图规划，并通过 SolidWorks、Creo、Inventor、Siemens NX、Solid Edge、CATIA V5、FreeCAD 或 SolveSpace 适配器生成原生文件。目标是由 AI 完成非标自动化设备的日常建模和制图，工程师负责设计决策与审核。

<p align="center">
  <img src="docs/images/part-drawing.png" width="49%" alt="零件图示例：电机安装板">
  <img src="docs/images/assembly-drawing.png" width="49%" alt="装配图示例：气缸推料工位">
</p>
<p align="center">
  <img src="docs/images/shaft-drawing.png" width="49%" alt="轴类零件图示例：传动轴（键槽断面、挡圈槽）">
</p>
<p align="center"><sub>上左：Claude Code 根据一句中文需求生成的零件图（模拟 CAD 预览）；上右：示例装配图，含明细表与序号；下：轴类零件图，键槽按 GB/T 1095 查表并自动出断面图</sub></p>

> **项目主线**。优先接入 SolidWorks、Creo、Siemens NX、CATIA、Inventor 和 Solid Edge 等专业机械 CAD，按原生建模、出图、改版和发布证据验收。商业 CAD 的端到端流程待 Windows 实机验证。FreeCAD 和 SolveSpace 提供补充工作流与跨软件验证。[实现状态](docs/DESIGN.md#17-cad-接入与工程验收)

## 工作原理

```
需求 ──AI──► spec（JSON：参数、基体、孔、型腔、基准、装配、出图要求）
               │
               ├─ IR 解析       参数表达式求值、螺纹/沉孔标准展开、质量估算
               ├─ 设计规则       孔边距、破边、盲孔深度、螺纹深度、孔距、钣金折弯边距…
               ├─ 出图规划       图幅比例、GB 第一角布局、坐标尺寸、孔标注、技术要求、标题栏、明细表
               │
               └─ 适配器编译 ──► SolidWorks（COM）/ Creo（CREOSON + TOOLKIT）/ Inventor（COM）/ NX（NX Open）/ Solid Edge（COM）/ CATIA V5（COM）/ FreeCAD（Python）/ SolveSpace（CLI）/ Mock
                                   └─ 回读再生错误、实测质量 → 与 spec 对账
```

- 同一份 spec 可在具备对应能力的 CAD 目标上编译。用 `cad_get_capabilities` 查询各目标的能力。
- **参数化与关联更新**：改一个参数，零件、引用它的装配和图纸自动重建。
- **不破坏原始数据**：所有修改在隔离工作区进行，支持检查点与回滚；发布版本不可覆盖；新版本 CAD 默认只读打开旧版本文件。
- **图纸保存位置**：`cad_change_begin` 的 `output_dir`（AI 当前项目文件夹的绝对路径）决定图纸保存在哪：`<output_dir>/<项目>/模型图纸`、`导出`，发布在 `<output_dir>/发布/<项目>/<版次>`；工作区只留源文件副本、快照和操作记录。安装版必须传。
- **多版本共存**：SolidWorks 2022/2024/2026 用带版本号的 ProgID 精确连接，Creo 7/9/10 各配独立 CREOSON。

## 快速开始（任意平台，模拟 CAD）

需要 [uv](https://docs.astral.sh/uv/)。

```bash
git clone https://github.com/hongheshan-svg/cad-mcp.git
cd cad-mcp
uv sync
uv run pytest -q          # 全部通过
uv run cadmcp doctor      # 查看可用目标（默认两个模拟目标：mock-sw2024、mock-creo10）
```

在仓库目录启动 Claude Code，项目自带的 `.mcp.json` 会提示启用 `cad` 服务器，然后试试：

```
用 cad MCP 设计一块电机安装板，材料 AL6061-T6，外形 250×150，厚 12，四角 R5。
中心 Φ50H7 止口通孔；周围 4×M5 螺纹孔（深10，螺纹深8）均布在 Φ70 圆上，起始角45°；
四角 4×M6 内六角沉孔，孔中心距边 15。图号 MP-001，表面处理 阳极氧化黑。出图并提交版本 A。
```

工程图 SVG 预览和发布文件会出现在 `~/cadmcp/` 下（可用 `CADMCP_WORKSPACE` 修改）。

### 接入 Codex

```toml
# ~/.codex/config.toml
[mcp_servers.cad]
command = "uv"
args = ["run", "--project", "/path/to/cad-mcp", "cadmcp", "serve", "--stdio"]
tool_timeout_sec = 900
```

日常出图可在 `serve --stdio` 后加 `--tool-profile drawing`，只加载建模、装配、工程图和审图等常用工具的目录。
专项计算按名称追加，例如 `--extra-tool cad_plan_buffer_rack`，可重复指定。改完参数后重新连接。
模式只缩小客户端收到的工具目录，保留各项输入校验和工程检查。默认 `full` 和 HTTP 继续提供完整目录。

标准接口（MCP + REST `/v1`，OpenAPI 见 `interface/v1/openapi.json`）：工具清单、spec JSON Schema、错误码、能力项见 [`docs/INTERFACE.md`](docs/INTERFACE.md) 与 `interface/v1/`（语义化版本，v1 内只加不删）；接入新 CAD 见 [`docs/ADAPTER_SDK.md`](docs/ADAPTER_SDK.md)。

学习公司现有 SolidWorks/Creo 项目（出图习惯、技术要求、标题栏、材料与编号惯例、标准件、相似件），人工确认后生效：见 [`docs/LEARN.md`](docs/LEARN.md)。

Windows 实机（SolidWorks）上让 Codex 自己完成部署、批量出图验证并把结果推回仓库：见 [`docs/CODEX_WINDOWS.md`](docs/CODEX_WINDOWS.md)，对 Codex 说“按 docs/CODEX_WINDOWS.md 执行”即可。

也支持 Streamable HTTP：`uv run cadmcp serve --http 127.0.0.1:8765`。对外提供（非本机地址或经隧道/反向代理）时必须带访问令牌（`cadmcp token` 生成，`--token` 或 `CADMCP_HTTP_TOKEN`），否则拒绝启动。

### 接入 Google Antigravity

把 [`config/antigravity.mcp_config.example.json`](config/antigravity.mcp_config.example.json) 合并到 `~/.gemini/config/mcp_config.json`（全部项目）或仓库内 `.agents/mcp_config.json`（仅本项目），`/path/to/cad-mcp` 换成仓库路径（Windows 写 `D:/cad-mcp`），`CADMCP_NODE_CONFIG` 指向节点配置（只用模拟目标时可删掉）。`timeoutSeconds` 设为 900：Antigravity 默认单次工具调用只等 3 分钟，SolidWorks 出图可能超时。Antigravity 会自动发现仓库的 `.agents/skills/mechanical-drawing`，它指向同一份出图工作流；不读技能文件的客户端可调用只读工具 `cad_get_workflow` 获取。

### 安装包（托盘常驻）

面向用户交付的是三平台安装包：Windows 安装后常驻右下角托盘（关闭窗口不退出），内含服务、授权激活、各客户端接入配置、开机自启与日志。构建、授权签发与发布见 [`docs/DESKTOP.md`](docs/DESKTOP.md)。

### 接入 ChatGPT

桌面版与 Codex 共用配置，写好上面的 Codex 配置后重启即可，不需要隧道。网页版只连公网 HTTPS 的远程 MCP 服务：以 HTTP 模式运行并带访问令牌，经反向代理或隧道对外，在 ChatGPT 开发者模式里添加连接器，地址填 `https://<域名>/mcp/<令牌>`、认证选“不认证”。步骤见 [`docs/CHATGPT.md`](docs/CHATGPT.md)。

## 连接 SolidWorks / Creo（Windows）

```powershell
git clone https://github.com/hongheshan-svg/cad-mcp.git D:\cad-mcp
cd D:\cad-mcp
powershell -ExecutionPolicy Bypass -File scripts\win\setup.ps1
uv run python scripts\win\probe_sw.py --version 2024 --node-config D:\cadmcp\node.yaml
```

使用 `scripts/win/accept_commercial.py` 对已授权的 SolidWorks、Creo、Inventor、Siemens NX 或 Solid Edge 节点收集 MCP 建模、出图、改参、归档与导出证据。脚本回读发布文件，并验证原生尺寸编辑可更新装配和工程图。五种 CAD 的验收均包含空心轴纵剖、内孔公差、实际加载的原生引用，以及改版前后的 PDF 和 STEP。[节点配置](config/node.windows.example.yaml) · [实机测试手册](docs/WINDOWS_TEST.md)

SolidWorks 的普通直肩阶梯轴和单通孔轴套使用原生驱动尺寸。可通过 MCP 修改各轴段长度、半径和通孔孔径，回读会按实际圆柱面核对轴肩位置、通孔范围和体积。单通孔轴套全长纵剖提供关联标注和中心线，改径时重算配合偏差，并检查原生剖视中的孔壁和剖面线。轴类发布与改版用例需在授权 Windows 节点运行。[SolidWorks 轴类验收](docs/WINDOWS_TEST.md#solidworks-阶梯轴原生改版)

SolidWorks 单实体钣金件可通过 `cad_export` 或 `cad_export_release` 导出原生展开 DXF，包含下料轮廓、孔和折弯线。工程图展开视图使用规划比例，原生回读提供比例和折弯线数量。待在授权 SolidWorks 节点验收。[SolidWorks 钣金验收](docs/WINDOWS_TEST.md#solidworks-钣金展开-dxf)

## 连接 Autodesk Inventor（Windows）

配置 `adapter: inventor` 的 Windows 节点。适配器用原生特征生成普通圆通孔矩形板、直肩阶梯轴及带单个同轴通孔的轴套（`.ipt`），支持平行或正交坐标系装配（`.iam`）。板厚、每个通孔的 X/Y 位置、同组孔径、各轴段长度和直径、同轴孔径以及直接引用参数的装配偏移可在原生文件中编辑。板件和轴类的原生回读核对实际圆柱面、通孔深度和实体体积。关联 `.idw` 覆盖板件、轴类和装配。轴类图提供全长纵向视图、原生轴线、关联尺寸和配合偏差，空心轴另提供沿轴线剖切的全长纵剖。装配图包含总体尺寸、原生明细表和引线序号。节点可调用实体干涉检测并导出 STEP 和 PDF。`cadmcp doctor` 会核对实际启动的 Inventor 版本。授权 Windows 实机验收待完成。[节点配置](config/node.windows.example.yaml) · [Inventor 验收步骤](docs/WINDOWS_TEST.md#autodesk-inventor)

Inventor 2025 及更新版本的钣金路径支持矩形底板、一个或两个相对的 90° 上翻边及底板圆通孔。原生 IPT 保留厚度、折弯半径、翻边高度和孔径控制。工程图包含折弯视图、关联展开视图、展开尺寸和原生折弯注释。DXF 分层输出外轮廓、孔和折弯线。此路径待授权 Inventor 验收。[钣金验收步骤](docs/WINDOWS_TEST.md#inventor-钣金支架与展开)

## 连接 Siemens NX（Windows）

`adapter: nx` 通过 NX 随附的 `run_journal.exe` 调用 NX Open。当前实现公制矩形板及圆通孔、直阶梯轴及单个同轴通孔、嵌套装配 `.prt`、原生固定与刚性组约束、实体干涉检测、归档引用回读及 STEP 导出。板厚、同组孔径、各轴段的长度及直径和轴孔直径可在原生文件中改动。装配偏移通过规格改参重建。独立 `.prt` 工程图关联模型，提供板件尺寸与通孔标注、直肩实心轴的长度、直径、配合偏差、中心线和断开视图，以及装配总尺寸、一级明细表和关联实例的引线序号。带单个同轴通孔的直肩轴支持全长纵剖、剖面线及关联内孔直径，细长空心轴可指定 `broken_view=false` 画全长。改动内外径跨尺寸档时，图纸刷新按共享的 GB/T 1800.2 表格重算原生上下偏差。工程图可导出 PDF，授权 NX 节点实机验收待完成。[节点配置](config/node.windows.example.yaml) · [NX 验收步骤](docs/WINDOWS_TEST.md#siemens-nx)

## 连接 Solid Edge（Windows）

配置 `adapter: solidedge` 的 Windows 节点。适配器用 Ordered 建模生成带普通圆通孔的矩形板 `.par`，可修改拉伸深度、整组孔径和每个孔的 X/Y 位置。直肩台阶轴和带单个同轴通孔的轴套使用原生完整回转，可修改各轴段长度、外径及内孔直径。冷打开后核对原生剖面、实际圆柱面及实体体积。嵌套 `.asm` 支持平移、旋转、阵列实例及原生固定约束，装配位姿可通过规格改参重建。`cad_check_interference` 使用 Solid Edge 实体分析，报告确认穿入的具体实例对、未确认接触及标准件包络占位。零件和装配可导出 STEP。板件图 `.dft` 提供关联尺寸和孔标注，孔位调整后按实体几何校核原有坐标尺寸。轴类图支持全长主视、轴线、关联轴段尺寸及配合标注，轴套另提供贯穿全长的纵剖。装配图提供关联总体尺寸、顶层明细表、序号气泡和按装配 Y 坐标定位的主视图全剖。原生图纸可刷新、归档及导出 PDF，发布前验证搬移包引用。授权节点实机验收待完成。`version` 取 COM `Application.Version` 的首段。[节点配置](config/node.windows.example.yaml) · [Solid Edge 验收步骤](docs/WINDOWS_TEST.md#siemens-solid-edge)

## 连接 CATIA V5（Windows）

配置 `adapter: catia` 的 Windows 节点。适配器生成可编辑的矩形板 `.CATPart` 和嵌套 `.CATProduct`，支持原生修改板件长宽、厚度和孔位，另支持装配干涉检查及 STEP 导出。矩形板图可标注总体尺寸、圆通孔孔径、俯视图孔位及板角零点。通过尺寸和链接校验的板件图可发布，归档包含带可编辑修订表的 `.CATDrawing`、同包零件及 PDF。装配审阅图可生成原生圆圈序号及明细表，并回读校验两处的编号。授权 Windows 实机验收待完成。[节点配置](config/node.windows.example.yaml) · [CATIA 验收步骤](docs/WINDOWS_TEST.md#catia-v5)

## 连接 FreeCAD（开源）

Apple Silicon macOS 可使用 FreeCAD 官方安装包。安装到 `/Applications/FreeCAD.app` 后，将节点配置传给 `doctor` 或 `serve`。自定义安装位置时，更新配置中的 `python` 和 `module_path`，使用与 FreeCAD 原生模块配套的 Python。需要打印导出时，在 `gui` 中配置同版本 FreeCAD 的图形程序，并在有图形会话的节点上运行。[FreeCAD 官方安装包](https://github.com/FreeCAD/FreeCAD/releases) · [节点配置](config/node.freecad.example.yaml)

```bash
uv run cadmcp doctor --node-config config/node.freecad.example.yaml
uv run cadmcp serve --stdio --node-config config/node.freecad.example.yaml
CADMCP_FREECAD_TEST_CONFIG=config/node.freecad.example.yaml uv run pytest -q tests/test_freecad.py
```

当前零件支持部分拉伸特征，包括板件外形、凸台、型腔和孔，可回读特征与质量、导出 STEP。原生 TechDraw 支持带圆角的矩形板以及从顶面或底面加工的圆形通孔，包含矩形孔阵列和等距孔列。工程图提供关联的总体尺寸、孔径、基线孔位尺寸、节距和阵列中心线，以及可编辑标题栏和技术要求。

零件图 `*_DRW.FCStd` 包含生成时的原生零件副本，可独立打开。孔表、圆周均布孔、配合孔、沉孔、剖视和形位公差属于后续范围。

装配使用 FreeCAD 原生组件链接。命名坐标系、偏置和阵列以定位表达式关联，可读取质量、发布整套 `.FCStd` 并导出装配 STEP。打开或传递发布装配时需保留同目录的引用文件。`cad_check_interference` 返回原生实体的相交体积。通过 `lib:` 引用的标准件以包络几何参与计算，结果会列出相关实例。

装配图引用同目录的原生装配，支持正投影、轴测图、总体尺寸、可见圆形通孔的安装孔距、零件序号和可编辑明细表。通过 `cad_set_parameters` 改规格会重建下游装配和工程图。装配剖视与配合标注仍待扩展。

配置图形节点后，可用 `cad_export(name="Fixture_DRW", format="pdf")` 或 `format="svg"` 导出 TechDraw 原生打印页。发布会更新图纸版本和更改记录，发布后导出可得到含对应更改记录的副本。

## 连接 SolveSpace（开源）

将 `cli` 配置为 SolveSpace 3.3 自带的 `solvespace-cli`。macOS 安装包内的可执行文件位于 `SolveSpace.app/Contents/MacOS/solvespace-cli`。[官方发行版](https://github.com/solvespace/solvespace/releases/tag/v3.3) · [节点配置](config/node.solvespace.example.yaml)

```bash
uv run cadmcp doctor --node-config config/node.solvespace.example.yaml
uv run cadmcp serve --stdio --node-config config/node.solvespace.example.yaml
CADMCP_SOLVESPACE_TEST_CONFIG=config/node.solvespace.example.yaml uv run pytest -q tests/test_solvespace.py
```

当前支持直角矩形板与圆形拉伸件的原生 `.slvs`。圆形通孔可来自顶面或底面，同组孔径使用原生等半径约束。可用 `cad_inspect_existing` 查尺寸名，再通过 `cad_edit_existing` 修改工作区副本上的驱动尺寸。模型的发布包同时保存规格，便于用 `cad_set_parameters` 联动重建工程图。

`cad_build_drawing` 生成经原生几何复核的多视图 SVG 工程图。`cad_export` 可输出 STEP 实体，也可用 SolveSpace 原生导出器输出 XY 投影的 DXF、PDF 和 SVG。多视图图纸由平台维护。手动修改 `.slvs` 后，现有 SVG 仍需重新出图。SolveSpace 装配、圆角板、剖视和原生工程图对象属于后续范围。

## spec 示例

```json
{
  "name": "CS01-002_CylMountPlate", "part_no": "CS01-002", "title": "气缸安装板",
  "material": "AL6061-T6", "surface_treatment": "阳极氧化黑",
  "parameters": {"L": 200, "W": 80, "T": 12, "pitch": 160},
  "base": {"type": "extrude", "profile": {"shape": "rect", "width": "L", "height": "W"}, "thickness": "T"},
  "features": [
    {"feature": "hole", "name": "Post", "type": "counterbore", "size": "M8",
     "positions": [["-pitch/2", 0], ["pitch/2", 0]]},
    {"feature": "hole", "name": "Cyl", "type": "clearance", "size": "M6",
     "pattern": {"kind": "circular", "radius": 17, "count": 4, "start_angle": 45}},
    {"feature": "hole", "name": "Rod", "type": "simple", "size": 26, "positions": [[0, 0]]}
  ],
  "references": [{"name": "CS_Cyl", "origin": [0, 0, "T"]}]
}
```

孔只需写类型和公制规格，底孔、过孔、沉孔尺寸由平台按标准查表；与外购件对接的孔用 `mount` 特征按库登记的接口自动生成，装配时还会校验装的是不是同一个件；装配只按命名坐标系（`CS_*`）定位，不选面、不选边。完整示例见 [`examples/cylinder_station.py`](examples/cylinder_station.py)。

## MCP 工具

| 分组 | 工具 |
|------|------|
| 目标 | `cad_list_targets` `cad_select_target` `cad_get_capabilities` |
| 变更会话 | `cad_change_begin` `cad_change_status` `cad_checkpoint` `cad_change_rollback` `cad_change_commit` |
| 建模和改版 | `cad_build_part` `cad_build_assembly` `cad_build_frame` `cad_build_drawing` `cad_set_parameters` `cad_set_project_parameters` `cad_move_plate_holes` |
| 读取 | `cad_get_model` `cad_search_library` `cad_open_existing` |
| 修改现有模型 | `cad_inspect_existing` `cad_edit_existing` `cad_change_writeback`（改尺寸/变量/属性/材料、压缩特征、装配换件并比对安装接口；自动更新引用的图纸并查悬空标注；发布后回写原位置） |
| 选型计算 | `cad_calc`（气缸、伺服+丝杠、同步带、螺栓组，输出计算书） |
| 校验与输出 | `cad_validate` `cad_verify_drawing` `cad_check_interference` `cad_export_bom`（xlsx/csv：多级 BOM、汇总 BOM、采购清单、原材料汇总、下料明细；ERP 导入列映射与物料编码对照） `cad_export` |

每个工具都带只读/写入注解，便于客户端审批；出错时返回的 `error.hint` 是写给 AI 看的下一步建议。出图工作流见 [`skills/mechanical-drawing/SKILL.md`](skills/mechanical-drawing/SKILL.md)。

改版已发布项目时，用 `cad_change_begin(project="fixture", base_revision="A")` 恢复登记的规格和原生文件。新会话默认使用归档记录的 CAD 目标，核对文件校验和及本次实际加载的引用，并将工作副本作为初始检查点。SolidWorks 和 Creo 已有未纳入规格的原生改动时，`restored_native_models` 返回受影响的工作区文件。用这些文件调用 `cad_edit_existing` 继续编辑，发布时更新恢复图纸的修订号和配套 PDF。其他模型的规格可通过 `restored_models` 续用。下一版的发布报告记录来源版本。早期归档缺少规格校验和时，响应中的 `spec_sha256_verified` 为 `false`。[实机验收](docs/WINDOWS_TEST.md#矩形通孔板改版与重出图)

`cad_set_parameters` 可用 `dry_run=true` 预检参数改动。结果列出受影响零件、装配和工程图，返回预计图幅、尺寸和逐模型规则结果，原文件和工作区历史保持原样。SolidWorks 和 Creo 的矩形通孔板厚度改动还可组合 `preserve_native=true`，读取原生视图布局和关联尺寸，预判视图出界、重叠及尺寸能否沿用。

`preserve_native=true` 也可修改在 SolidWorks 或 Creo 中已有原生驱动尺寸的已登记直肩阶梯轴。系统更新原生驱动尺寸和登记参数，刷新原工程图，并复核保留的标注、视图、实体和工作 PDF。预检返回 `native_edits`。已有图纸需要更换图幅、比例或视图时，可按新的规格重建。

SolidWorks 和 Creo 的装配规格可用 `place.mode: fixed` 建立可原位改参的固定组件。与它通过原生坐标系配合连接的组件可以跟随移动。用 `cad_set_parameters` 或 `cad_set_project_parameters` 配合 `preserve_native=true` 修改登记的数值参数。预检列出直接移动的实例、依配合移动的实例及其目标。保存后核对组件 ID、配合、实际位姿、实体干涉、原图纸关联尺寸与 PDF。SolidWorks 路径适用于单配置装配，Creo 需要当前 TOOLKIT 插件。

SolidWorks 和 Creo 的 `place.mode: offset_csys` 可用装配内的可编辑坐标系驱动偏移配合。`align` 指定组件中显式命名的坐标系。SolidWorks 通过原生 3D 草图的三个定位点驱动装配坐标系，Creo 使用装配中的偏移基准坐标系。`preserve_native=true` 的预检返回待修改的坐标系特征 ID，执行后复核配合与工程图。节点通过 `build_assembly.offset_csys` 公布这项能力。

需要一次性重建整条依赖链时，调用 `cad_set_parameters(atomic=true)`。平台先预检，再建立工作区检查点。任一零件、装配或图纸再生失败或规则检查不通过时，恢复原有文件、PDF 和登记规格。成功会返回可用于撤销本次修改的 `rollback_to`。SolidWorks 和 Creo 在开始前会核对原生依赖以及图纸和模型中未登记的改动。

同一工作区有多份规格需要协调改版时，用 `cad_set_project_parameters` 一次提交，例如 `{"updates":{"Plate":{"Thickness":12},"Fixture":{"Seat":-6}},"dry_run":true}`。预检按合并后的规格返回 `planned_order`、各模型规则和图纸尺寸。提交后只创建一个检查点，按依赖顺序重建，共用装配和工程图各重建一次。写入成功返回 `rebuilt_order` 和 `rollback_to`。

SolidWorks 和 Creo 可加 `require_clear_assemblies=true`。预检列出将测量的装配，提交时从磁盘重开重建后的装配，核对实际加载的组件并测量原生实体干涉。存在干涉、占位组件或测量不完整时整批回滚。成功时 `assembly_verification` 记录装配及实测组件的 SHA-256。

加 `verify_drawing_pdfs=true` 可将工作 PDF 纳入同一批次。预检返回 `planned_pdf_checks`。提交时从磁盘重新打开受影响的工程图，核对实际加载的原生引用，再导出 PDF 并检查纸幅和每个计划视图。任一失败时恢复本批改版前的模型、图纸和工作 PDF。成功结果中的 `drawing_pdf_inspection` 记录 PDF 与原生文件的 SHA-256。

SolidWorks 和 Creo 可用 `verify_drawing_dimensions=true` 将关联尺寸复核纳入同一批次。预检返回 `planned_dimension_checks`。提交时核对原生图纸布局、标称值及关联的总体尺寸和轴段标注，任一不符即回滚。`drawing_dimension_verifications` 记录逐图实测值及原生文件的 SHA-256。

出图检查按视图在纸面上的四条边判断是否越界。`D004` 会指出越界视图、纸边和超出的毫米数。启用发布图纸视图校验时，PDF 核验也检查完整视图区。

SolidWorks 和 Creo 在创建视图前应用工程图规格中的第一角或第三角。发布时可用 `cad_change_commit(verify_native_layout=true)` 从最终归档的单页原生图纸回读投影法、纸幅和视图轮廓。投影法与规格不符或视图越界时撤回整版。

发布前可用 `cad_verify_drawing(name=...)` 只读复核工作区内的 SolidWorks 和 Creo 单页原生图纸。它重开图纸，检查原生引用、纸幅、投影法和视图边界，再逐项核对总体尺寸和轴段长度。新生成的常规零件图与装配图会将总体尺寸绑定到原生尺寸标识和所在视图。复核时，原尺寸缺失或出现在其他视图会报错。旧图缺少绑定记录时按标称值逐一匹配。结果列出实测值、原生尺寸名称、所在视图及文件 SHA-256。

用 `cad_change_commit(verify_drawing_dimensions=true)` 可把尺寸复核设为发布条件。平台分别重开工作图纸和写入修订号后的归档图纸，核对总体尺寸和轴段长度的标注身份、所属视图、关联状态和实测值。任一图纸校验失败都会撤回整版。通过结果列在 `verified_drawing_dimensions`，报告同时保存工作原生文件、归档原生文件、规格和 PDF 的 SHA-256。打包、接收和恢复该版本时，平台会从重绑后的原生图纸重新核对标注。交付报告的 `drawing_dimension_verifications` 和续改响应的 `restored_drawing_dimension_verifications` 记录各自实际核对的文件校验和。

`cad_move_plate_holes` 用于当前会话生成的直角矩形通孔板。先用 `cad_get_capabilities` 确认 `revise_plate_holes` 可用，再按孔组及从 1 开始的规格序号提交改动，例如 `{"group":"Mount","index":2,"y":5}` 将第二个孔的绝对 Y 坐标设为 5 mm。可用 `dry_run=true` 预检。平台修改原生孔位并保留孔阵列定义和未改坐标的参数表达式，按登记规格重建关联装配和工程图，再回读保存结果。重建失败时回滚本次改动。当前接入 SolidWorks（拉伸切除孔）、Creo（需 TOOLKIT）、Siemens NX、Inventor 和 Solid Edge。[实机验收](docs/WINDOWS_TEST.md#矩形通孔板改版与重出图)

Siemens NX、Solid Edge 和 Inventor 可在原有的矩形板零件图上更新孔位尺寸，保留视图、手工备注和更改记录。共用坐标分开时，新增坐标仍使用原生基准。保存后重新打开图纸核对关联与备注。[原图改版验收](docs/WINDOWS_TEST.md#矩形通孔板改版与重出图)

## 能力边界

| 支持 | 暂不支持 |
|------|---------|
| 板/块/L 形件（外形、螺纹孔/过孔/沉孔/销孔/腰型孔、型腔、凸台、倒角圆角，含内侧面特征） | 斜孔、螺纹轴端 |
| 剖视图（自动全剖/阶梯剖/局部剖，指定半剖、左视图剖；剖面线、螺纹画法、剖切符号按 GB/T 4458.6）；孔表（孔多时自动）；引出标注自动避让 | 旋转剖、断面图（轴类除外） |
| 阶梯轴（键槽、挡圈槽、退刀槽、端部倒角、配合公差，自动出断面图） | |
| 铸件（板/块类：自动生成毛坯件与毛坯图，加工余量、铸孔、铸后钻孔，铸造技术要求，GB/T 6414 公差） | 拔模与铸造圆角建模、复杂箱体 |
| 钣金（直边折弯、翻边孔、展开图含折弯线与说明） | 复杂曲面 |
| 铝型材机架（立柱+多层横梁、下料清单、角码紧固件） | |
| 焊接件（方管/矩形管/角钢/圆管/扁钢/槽钢/工字钢 + 焊接板；自动识别焊缝与焊脚、GB/T 324 焊缝符号（周围焊/双面焊/焊接方法）、切割清单与序号、焊接技术要求） | 斜撑、型钢端部切角、焊缝实体 |
| 标准件/外购件装配、BOM；Creo 从零建模与出图细节（拉伸件/轴类，经 TOOLKIT 服务 `creo_toolkit/`，待实机编译） | Creo 钣金/焊接件/装配建模 |
| 基准、几何公差、表面粗糙度（含配合面粗糙度检查）；SolidWorks 原生基准符号、公差框格、表面结构符号 | 引线关联到模型边线待实机确认 |

## 目录

```
src/cadmcp/
  ir/            spec 模型与解析          rules.py      设计规则
  detailing/     出图规划与检查           render_svg.py 工程图预览
  adapters/      mock / solidworks / creo / freecad    gateway/ 会话、策略、MCP 服务
docs/            DESIGN.md（架构设计）  WINDOWS_TEST.md（实机测试手册）
scripts/win/     Windows 安装与探针脚本  skills/      AI 出图工作流
```

## 文档

- [架构设计](docs/DESIGN.md)：多版本共存、统一接口、文件安全、适配器实现要点、分阶段计划
- [Windows 实机测试手册](docs/WINDOWS_TEST.md)

## 许可证

专有商业软件，见 [LICENSE](LICENSE)。2026-11-30 之前公开发布的版本仍按 Apache-2.0 授权。
