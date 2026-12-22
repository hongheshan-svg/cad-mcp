# Windows 实机测试手册

## 0. 测试机准备

| 项目 | 要求 |
|------|------|
| 系统 | Windows 10/11 64 位 |
| SolidWorks | 2024（已授权）。**本机最好只装这一个 SW 大版本** |
| Creo | 10.0（已授权），安装时勾选 **J-Link / Object TOOLKIT Java**（CREOSON 需要） |
| CREOSON | 从 GitHub SimplifiedLogic/creoson releases 下载与 Creo 10 匹配的版本，解压后运行 `CreosonSetup.exe`，指向 Creo 10 安装目录，点 Start |
| Inventor | 2026（已授权），确认系统注册的 Inventor COM 版本与节点配置一致 |
| Siemens NX | 原生文件模式及建模、装配、制图、STEP 转换许可，节点配置使用本机安装的 `run_journal.exe` |
| Solid Edge | 已授权且注册 `SolidEdge.Application` COM 的桌面安装，包含 Draft 和 STEP 转换 |
| CATIA V5 | 已授权且注册 `CATIA.Application` COM 的桌面安装，包含 Part Design、Assembly Design、Generative Drafting 与 STEP 转换，且可通过 `SPAWorkbench` 测量零件面 |
| Git | 已安装 |
| 磁盘 | 有 D 盘（或修改配置里的 D:/ 路径） |
| 可选 | Claude Code、Codex CLI（第 5 步用） |

## 1. 安装平台（约 5 分钟）

```powershell
cd D:\
git clone <仓库地址> cad-mcp        # 或把仓库打包拷贝到 D:\cad-mcp
cd D:\cad-mcp
powershell -ExecutionPolicy Bypass -File scripts\win\setup.ps1
```

期望看到：
- `全部通过`（模拟测试，证明平台本身正常）
- `cadmcp doctor` 输出中 `targets` 含 `sw2024`；若 SolidWorks 连接失败会出现在 `unavailable` 中并给出原因
- `creo10` 需要 Creo 和 CREOSON 已启动，否则也会在 `unavailable`（第 4 步再测）

### 完整工作流验收

SolidWorks 的 `.drwdot` 图幅和方向必须与规划一致。已实测 SW 2024 SP05 的内置 `gb_a4.drwdot` 为横向，纵向 A4 规划需配置 `templates.sheet_format_A4`，指向对应的 `a4 - gb.slddrt`。平台在创建视图前回读实际纸幅，尺寸不符时拒绝继续。配置的图框会替换新图纸中的旧格式注释；标准 GB 图框的图号、名称、材料、质量、设计者和日期链接到平台填写的图纸属性。公司自定义图框应预先使用对应属性链接。示例见 `config/node.windows.example.yaml`。

直接使用内置 GB 图纸模板时，平台把模板内的图号及图名链接到当前工程图的 `PartNo` 和 `Description`。出图及复验应检查 `title_metadata_print_checks` 是否覆盖相应单元格，A4 横向按两个图号位置及图名位置核对。旧图保留的图样代号或图样名称占位符会列在复核包的 `title_placeholders`。

使用 SolidWorks 内置 A3 国标模板出装配图时，配套 `templates.sheet_format_A3` 指向本机 `a3 - gb.slddrt`。系统实测原生左内框并以 `drawing_frame_left_mm` 为最小边距排版。在 `drawing_frame_inspection` 中核对实测和采用的数值。工作 PDF 在生成原生图后只读重开导出。在 `drawing_pdf_inspection.balloon_frame_print` 查看已匹配序号的实际圆圈边界、最近内框边和间距。检出越框时停止交付，并报告序号及超出量。无法识别矩形内框或唯一配准圆圈时记录 `unmeasured`。归档时可启用 `verify_drawing_views`、`verify_drawing_freshness`、`verify_drawing_dimensions` 和 `verify_assembly_bom` 复验。

导入装配图并生成复核包，在「序号图框待复核」打开对应 PDF 页。用 `cad_edit_existing` 的 `rebuild_bom_balloon` 和 `mode: "move"` 调整圆圈，保存重开后核对原标注名、引线端点和 `balloon_frame_print_checks`。再用越框坐标试改，核对出错后的工程图与工作 PDF 校验和。

以已登记的装配图执行 `cad_change_commit`，核对 `change_report.json` 中该图的 `drawing_pdf_inspection.balloon_frame_print_checks` 与归档 PDF。越框试件应撤回整版，修订历史保持原样。合格试件再用 `cad_export_release(format="pdf")` 检查新 PDF 的逐页量测，核对归档原件和清单的校验和。

在本地装配图试件上将两个序号圆圈移近，确认 PDF 复核给出 `outline_spacing.nearest_pair`。出现重叠时，核对报告是否同时定位两个序号，原生改版是否回滚，以及工作图和 PDF 的校验和是否回到已验证版本。

核对 SolidWorks 装配图 PDF 的 `balloons[].printed_item` 是否与原生序号一致。用隔离的 PDF 测试副本分别替换一个编号和移除一个编号，保留原圆圈。确认重出校验定位错号与空白序号，并比对上一次通过的 PDF 及归档文件校验和。

分别验证分列明细表和「图号 / 名称」合列明细表。在 `bom_print_checks[].content.cells` 核对自上至下的原生行索引、列索引和印刷值。用隔离的 PDF 测试副本替换一个数量和一个图号，定位发生变化的单元格。复核包保留待核 PDF，归档重出拦截确认错值或缺值的副本。

用包含「技术要求」注释块的 SolidWorks 试件核对 `technical_note_print_checks`。保持原生图不变，在已导出的本地 PDF 副本中改一个数值或删除一个编号条款。复核包应保留测试 PDF 并链接到受影响页，交付校验应报告原生注释名、行号、预期值和印刷值。若图框以多段线对象输出，按线段实测是否进入注释区。无法配准的文字随复核包记录为 `unmeasured`。

SolidWorks 原生工程图另存 PDF 返回错误 1、4096 或两者组合时，可用本机 Microsoft Print to PDF 恢复。检查首次出图日志的 `method` 为 `virtual_print`，并核对 `save_as_error`、纸幅及全部视图。含剖视的试件还要核对实际印出的剖面线和孔壁。模拟打印失败时，比较原有 PDF 的校验和。[SolidWorks 保存错误码](https://help.solidworks.com/2024/english/api/swconst/SolidWorks.Interop.swconst~SolidWorks.Interop.swconst.swFileSaveError_e.html?id=2.10.1.368)

用带贯通开槽和两个通孔的 SolidWorks 零件生成 A-A 主视剖面。检查剖切线在俯视图上穿过两个孔中心，并用保存重开的原生变换核对 Z 向上。检查反向剖切后实测视图边界中心与排版位置一致。剖面省去毛坯顶边时，确认完整外形尺寸转到未剖视图，并回读相应的原生关联与尺寸值。 [SolidWorks 剖视方向](https://help.solidworks.com/2024/english/api/swconst/SolidWorks.Interop.swconst~SolidWorks.Interop.swconst.swCreateSectionViewAtOptions_e.html?format=P&value=) · [SolidWorks 视图位置](https://help.solidworks.com/2023/english/api/sldworksapi/SOLIDWORKS.Interop.sldworks~SOLIDWORKS.Interop.sldworks.IView~Position.html)

在已授权的 Windows 节点执行。Creo 需同时启动 CREOSON 和重新编译的 `cadmcp_tk`，并配置起始零件、工程图模板以及 `templates.assembly_bom_table`。每次运行使用一个新的证据输出目录。

SolidWorks 和 Creo 优先执行下方完整验收。Creo 的 `config.pro` 使用 `create_drawing_dims_only yes`，使关联坐标和节距尺寸保存在工程图内。孔位改版会复用原图的坐标基线。节点需重新编译支持 `drw.dim` 参数 `base_from` 和 `pitch`、`drw.delete_ordinate`、`drw.delete_plate_pitch` 及 `asm.occurrences` 的桥接器。 [Creo 图纸尺寸存储](https://support.ptc.com/help/creo_toolkit/protoolkit_pma/r2027/usascii/creo_toolkit/api/dita/817.html)

评估模型生成的规格时，按工单运行 `scripts/author_commercial.py`，再用 `--author-evidence D:\cadmcp\author-evidence` 启动验收。脚本核对工单提示、目标 CAD、每次原始回复和获准规格的 SHA-256，随后核对 CAD 注册及磁盘保存的八份初始规格。验收报告留存初始规格副本及文件 SHA-256，并继续执行原生回读、干涉、改版和 PDF 检查。独立提交的 JSON 使用 `--submission D:\cadmcp\submission.json`。两个参数都省略时使用内置样件。 [机械制图验收工单](COMMERCIAL_BRIEF.md)

使用提交规格时，脚本逐份比对初始、A 版和 B 版规格。A 版允许工单规定的板厚、轴长、装配定位和版本记录变更。B 版从校验过的 A 版恢复，允许右孔 Y 坐标及版本记录更新。安装板图可把 A 版已有的投影视图登记为明确的视图列表，保留原有比例设置。`specifications/A/` 和 `specifications/B/` 保存归档规格副本，报告中的 `released_specifications` 逐份记录本版和前一阶段的 SHA-256。材料、工艺备注或其他孔位的改写即使有匹配的文件校验和也会导致验收失败。

```powershell
uv run python scripts\win\accept_commercial.py --node-config D:\cadmcp\node.yaml --target sw2024 --workspace D:\cadmcp\workspaces --output D:\cadmcp\acceptance\sw-a
uv run python scripts\win\accept_commercial.py --node-config D:\cadmcp\node.yaml --target creo10 --workspace D:\cadmcp\workspaces --output D:\cadmcp\acceptance\creo-a
```

接续 `--cad solidworks` 的模型生成结果时，使用同一个目标 CAD 和新的验收输出目录。

```powershell
uv run python scripts\win\accept_commercial.py --node-config D:\cadmcp\node.yaml --target sw2024 --workspace D:\cadmcp\workspaces --author-evidence D:\cadmcp\author-evidence --output D:\cadmcp\acceptance\sw-model-a
```

脚本通过 MCP stdio 生成安装板、垫块、三段空心轴、装配和四张工程图。发布 A 版前检查板厚和轴长改版后的依赖重建、实体干涉和明细数量。发布后按 MCP 返回的原生文件名逐一核对 SHA-256 及归档包内依赖。SolidWorks 发生引用重绑定的文件，按 `change_report.json` 分别校验工作文件与发布文件。Creo 文件名保留实际保存的迭代号，例如 `plate.prt.10`。证据目录保留 `acceptance.json`、八个 A 版原生文件、装配与轴的 STEP、四张 PDF 和明细 CSV。目标缺失、目标为模拟 CAD 或验收失败时返回非零状态。

评审图幅时同时核对视图位置与大小。改参预检和发布门禁会用 `D004` 指出超出纸边的视图及超出量。启用 `verify_drawing_views` 的 PDF 核验会拒绝预定视图区跨过纸边的图纸，即使页内仍有可见轮廓。

SolidWorks 和 Creo 的 A、B、C 完整验收启用 `cad_change_commit(verify_native_layout=true)`。发布事务从最终归档路径重新打开登记的单页原生图纸，读回纸幅和每个 CAD 视图的轮廓，包含人工添加或移动的视图。实际轮廓越过纸边时撤回整版。`verified_native_drawing_layouts` 列出通过的归档图纸，`native_drawing_layout` 记录实际毫米坐标、纸幅及图纸和引用文件的 SHA-256。Creo 需要支持 `drw.readback(layout_views=...)` 和 `drw.sheet_sizes` 的 Toolkit 桥接器。[SOLIDWORKS 视图轮廓](https://help.solidworks.com/2025/english/api/sldworksapi/SOLIDWORKS.Interop.sldworks~SOLIDWORKS.Interop.sldworks.IView~GetOutline.html) · [Creo 视图轮廓](https://support.ptc.com/help/creo_toolkit/protoolkit_plus/usascii/creo_toolkit/api/dita/794.html)

建图时两种 CAD 都在创建视图前应用规格的 `first_angle` 或 `third_angle`。完整验收读回归档投影法，并对照已归档的绘图规格。实际值和计划分别记录在 `native_drawing_layout.projection` 与 `planned_projection`。Creo 节点须重新编译并部署含 `drw.projection` 的桥接器。可用相反投影法的模板生成两种样件，核对创建后的原生属性，再在工作图中手动改为相反投影法，确认发布撤回。[SOLIDWORKS 图纸属性](https://help.solidworks.com/2024/english/api/sldworksapi/SolidWorks.Interop.sldworks~SolidWorks.Interop.sldworks.ISheet~GetProperties2.html) · [Creo 投影选项](https://support.ptc.com/help/creo/creo_pma/r2027/usascii/detail/detail_options.html)

SolidWorks 和 Creo 的内置安装板样件包括平面度 0.01 mm、平行度 0.02 mm（A）和位置度 Φ0.05 mm（A、B）。完整验收在板厚改版前后、A 版发布和 B 版移孔后，通过 MCP 回读原生框格。报告的 `plate_tolerances` 记录规格、原生框格身份和对应工程图的 SHA-256。提交规格含安装板形位公差时，验收按提交值核对。内置样件使用 SolidWorks 2023 或更新版本。Creo 节点需使用支持单值框格毫米读回的 `drw.annotation_references`。PDF 字形和引线排布列入人工图面复核。

`cad_change_commit(verify_drawing_tolerances=true)` 在最终归档路径重开登记工程图，核对公差类型、毫米值、直径符号和基准顺序，同时检查图纸上的原生基准标记实际可见、字母正确并附着于几何。基准缺失、脱落、重名或回读不符时撤回整版。标准安装板验收在 A、B 两版启用该检查。`verified_tolerance_drawings` 列出通过的图纸。归档的 `drawing_tolerance_verification` 记录图纸、模型、规格的 SHA-256、框格实测值及 `datum_tags`。Creo 使用原生基准标记及默认引线排布，方框位置需在 Windows 图面验收中复核。 [PTC 原生基准标记](https://support.ptc.com/help/creo_toolkit/protoolkit_pma/r12/usascii/creo_toolkit/user_guide/Accessing_Set_Datum_Tags.html) · [SolidWorks 基准标记回读](https://help.solidworks.com/2021/english/api/sldworksapi/SolidWorks.Interop.sldworks~SolidWorks.Interop.sldworks.IDatumTag~GetLabel.html)

带框格或基准证据的图纸在打包、搬移后接收和续版时，各自在安装后的路径重新打开。CAD 核对框格、规格值、基准标记、引线数量和上一步已识别的引线目标。`drawing_tolerance_verifications` 记录原归档与当前副本的 SHA-256，以及经 CAD 比对确认的引线目标数量 `verified_attachment_targets`。从交付包续版时，`restored_drawing_tolerance_verifications` 随续版返回，并写入下一版历史。内容不符或引线改挂时撤回该次副本。标准 Windows 验收要求识别 A、B 两版样件的每个引线目标。SolidWorks 使用当前文件的原生持久引用接口比对，Creo 使用模型项与组件路径。[SolidWorks 持久引用 API](https://help.solidworks.com/2025/english/api/sldworksapi/SolidWorks.Interop.sldworks~SolidWorks.Interop.sldworks.IModelDocExtension~IsSamePersistentID.html)

安装板样件增加底面 Ra 1.6 µm。启用 `verify_drawing_tolerances` 时，发布检查逐处回读可编辑符号的 Ra 字段及附着状态，并把原生内容保存到 `surface_finishes`。打包、接收和续版复核数值和已识别的引线目标。Creo 需要重新编译 Toolkit 桥接器，并在实机核对系统 `surffins` 库中 `standard1` 的加载、图纸字形及引线排布。[PTC 标准粗糙度符号](https://support.ptc.com/help/creo/creo_pma/r12/usascii/detail/About_Surface_Finish_Symbols.html) · [SolidWorks 原生符号文本回读](https://help.solidworks.com/2025/english/api/sldworksapi/SolidWorks.Interop.sldworks~SolidWorks.Interop.sldworks.ISFSymbol~GetText.html?format=P&value=)

SolidWorks 和 Creo 的 A、B 两版验收均核对原生装配图明细，确认明细与干涉检查读取的是同一批已保存模型。发布事务重新读取归档装配图，核对 XLSX 多级页顶层的序号、图号和数量。验收还确认只移动安装孔的 B 版保留 A 版明细序号。归档、交付包和验收目录 `bom/` 内使用同一份工作簿，报告中的 `published_assembly_bom` 记录实际组件文件和校验和。

SolidWorks 发布在暂存的 `.SLDDRW` 中更新 `Revision` 属性和原生修订表，冷读核对原生标注后再把模型引用指向最终归档目录。已存在的随图 PDF 由同一份已修订的图纸重新导出。需要时可用 `templates.revision_table` 指定 `.sldrevtbt`，模板须有可见的版本、说明、日期和批准列。空心轴单独验收在发布前把轴长改为 85 mm 并加入检验注释，以归档原生工程图里的尺寸和注释以及工作图纸 SHA-256 为证据。[SolidWorks 修订表 API](https://help.solidworks.com/2023/English/api/sldworksapi/SOLIDWORKS.Interop.sldworks~SOLIDWORKS.Interop.sldworks.ISheet~InsertRevisionTable2.html)

脚本开始新的变更会话以释放工作区模型，然后调用 `cad_export_release` 从指定发布文件导出 PDF 和 STEP。手工调用时，若发布文件已在 SolidWorks 或 Creo 中打开，先关闭它们，以便导出使用磁盘中的内容。确认 `deliverables` 中每个文件都对应 A 版记录的归档路径和源文件 SHA-256，成品 SHA-256 与证据目录中的实际文件一致。

验收报告的 `step_artifacts` 记录发布及改版 STEP 的相对路径、模型角色和校验和。同一台机器备有 FreeCAD Python 时，可在商业 CAD 验收命令中加 `--step-validator-config` 指定 FreeCAD 节点配置。也可将证据目录整体复制到另一台有 FreeCAD 的机器，运行以下命令。`config/node.freecad.example.yaml` 是 macOS 样例，其他平台需填写能加载当地 FreeCAD 模块的 Python 和模块路径。

SolidWorks 和 Creo 使用 `--step-validator-config` 时，A、B 两版均在发布事务内导出并回导装配和空心轴。实体几何或组件位姿不符时整版撤回。`published_step_exports` 保存 STEP、实际引用的原生文件和规格的 SHA-256，以及几何复核结果。验收目录和交付包使用归档中通过回导的同一份 STEP，移动证据目录后仍可独立复查。该参数覆盖本次验收进程使用的回导配置，原节点和策略配置文件保持原样。

```sh
uv run python -m cadmcp.step_delivery --evidence /path/to/evidence --config config/node.freecad.example.yaml > step-inspection.json
```

回导用 Open CASCADE 检查实体闭合性和数量。校验按工单重建安装板、垫块和空心轴实体，对齐导出坐标系后逐个比较实体占据的体积。这会检出包围盒和净体积相同的错孔、偏心孔或错位组件。报告记录各实体的体积差和对齐变换。没有执行独立回导时，商业验收报告中的 `step_inspection.status` 为 `pending`。 [FreeCAD Part API](https://github.com/FreeCAD/FreeCAD-documentation-docusaurus/blob/Stable/docs/python-scripting/part-scripting.md)

脚本在 `released-native/` 保留归档的文件布局和实际迭代号，并按 CAD 的原生接口绑定需要改写的引用。A 版归档仍在原处时，验收从交付目录逐份冷打开工程图、装配和零件。视图与装配必须解析到交付包中的准确文件，重开的图纸须保留视图数、关联尺寸和已回读的修订记录。`delivered_package` 记录实际读到的引用、改写次数及归档与交付副本各自的 SHA-256。最后复核归档和交付副本，确认冷读期间文件未变。此记录对应本次运行的交付目录。

日常交付时，关闭 CAD 中的归档模型后调用 `cad_pack_release(project="AssemblyReissue", revision="B")`。SolidWorks 和 Creo 会在当前会话的 `out/deliveries/` 下复制已登记的原生文件、规格、PDF 和本版已有的 BOM、STEP。工具在交付目录冷读模型和图纸，核对包内引用、关联尺寸、图纸修订内容和实体尺寸。确认完成后才生成 `delivery_report.json`，其中记录归档及交付文件的 SHA-256 和原生回读数据。引用归档外文件、冷读不符或文件变化时会拒绝交付。

把交付目录连同报告复制到接收工作站的 `policy.read_allow` 目录，关闭 CAD 中的同名文档并选择对应的 SolidWorks 或 Creo 节点。开启变更会话后调用 `cad_receive_delivery(path="D:/received/AssemblyReissue-B")`。接收端验证文件 SHA-256，在当前会话的 `out/received/` 中重绑引用并逐件冷读。接收报告记录收到的文件和当地工作副本的 SHA-256，输入目录保持原样。旧版报告缺少回读信息时，从归档重新制作交付包。Windows 的孔位续版用例会先移走打包目录，再在新会话中接收 B 版并核对图纸、装配、零件和附件。 [SolidWorks 引用重绑接口](https://help.solidworks.com/2018/English/api/sldworksapi/SolidWorks.Interop.sldworks~SolidWorks.Interop.sldworks.ISldWorks~ReplaceReferencedDocument.html)

打包和接收都从重绑后的原生图纸导出临时 PDF，并逐页比较随包 PDF。`delivery_report.json` 的 `drawing_print_verifications` 记录页数、随包 PDF 的 SHA-256，以及当前副本中图纸和各级原生引用的 SHA-256。打印尺寸、视图或其他图面内容变化时，本次生成的交付目录会撤回，原归档和接收输入保持原样。Windows 孔位续版用例在发送和收到的副本上都核对这些记录。

交付包包含经发布核验的 BOM 时，打包和接收会从重绑后的本地副本回读总装和图纸明细，并核对随包 XLSX。`assembly_bom_verifications` 记录当前副本的构型、组件文件、图纸行和校验和。由接收包续改时，平台再用工作区文件执行相同核验，结果保存在 `restored_assembly_bom_verifications` 和下一版的 `restore_delivery` 记录。基准工作簿保存在 `out/base-delivery/bom/`，路径由 `restored_bom_workbooks` 返回。下一版发布时重新生成自己的工作簿。较早的交付包可从原归档重新打包以取得这项核验。

接收后用 `cad_change_begin(project="AssemblyReissue", base_delivery="接收结果的 directory")` 开启续改会话。平台恢复登记规格、原生文件和已验证的图纸 PDF，保留仅通过原生 CAD 续改的模型，并带入已有修订历史。发布下一版时记录接收报告及发送方归档清单的 SHA-256。若当地已有冲突的修订历史或基准归档，发布会被拒绝。较早制作的交付包缺少续改数据时，使用原归档重新打包。孔位实机用例将在没有 A、B 归档的新发布根目录，从收到的 B 版续改并发布 C 版。

从交付包续改时，工作区重绑完成后会冷开图纸并临时复导 PDF。图面变化、复导过程中原生文件发生变化，或 CAD 生成新迭代时，会拒绝开启该会话，原会话和接收目录保留。`restored_drawing_print_verifications` 记录工作区使用的图纸和多级引用，下一版归档报告通过 `history` 中的 `restore_delivery` 保留这次复核记录。

含装配的交付包会在打包、接收和续改时逐个核对原生装配当前构型中的实例位姿和约束状态。SolidWorks 记录引用构型、固定状态及配合特征的类型和压缩状态。Creo 记录活动实例的放置约束类型、属性及 Mate/Align 距离偏置。Creo 节点需重新编译并部署支持 `asm.occurrences(include_constraints=true)` 的 Toolkit 插件。较早制作的总装包需要从原归档重新打包，以取得发送方的装配回读数据。 [SolidWorks 固定组件](https://help.solidworks.com/2024/english/api/sldworksapi/SolidWorks.Interop.sldworks~SolidWorks.Interop.sldworks.IComponent2~IsFixed.html) · [Creo 组件约束回读](https://support.ptc.com/help/creo_toolkit/protoolkit_plus/usascii/creo_toolkit/api/dita/158.html)

SolidWorks 和 Creo 的完整验收分别对 A、B 两版调用 `cad_pack_release`。脚本在验收工作区内移动打包目录，再调用 `cad_receive_delivery`，并核对发送、接收的全部四张图纸、随包 PDF、原生引用和文件校验和。`delivery/` 和 `revision-b/delivery/` 分别保存两版的 `pack.json` 和 `receive.json`。`acceptance.json` 的 `mcp_delivery` 与 `reissue.mcp_delivery` 分别记录两次转移和接收目录。本流程在同一台授权节点上验证目录转移。

完整验收还会把两版归档、发出的包和接收副本连同各自的报告按原始字节保存在 `portable/A/` 和 `portable/B/`。将验收目录整体移到评审机后，可以独立核对其中的原生文件、规格、PDF 和 BOM，复核 B 版确实从这份 A 版接收记录续版，并重新渲染两版图纸检查移孔前后的实际圆孔轮廓。结果输出为 JSON。原生文件重开与可编辑性仍在授权的 Windows CAD 上验收。

`portable/A/restored/` 保留恢复 A 版后、开始 B 版改孔前的原生文件、规格和 PDF。离线复核同时核对实际留存的文件、A 版接收回执以及 B 版 `restore_delivery` 历史所记录的尺寸与 PDF 校验。JSON 的 `critical_dimension_attachments` 会逐项列出总装高度、轴总长和三个轴段长度中已有连续附着证据的尺寸，以及仍缺少证据的尺寸。

批量改参的离线审计需要同目录中的 `project-parameters/`。其中保存拒绝前的工作文件、回滚后的工作文件和成功测量所用的原生装配与组件。评审机会逐文件比对前两份快照，再核对干涉体积、修正后的零干涉、随后独立回读和 A 版归档历史。缺少快照的旧验收结果会标明缺少批次证据。包含受保护批次的 A 版归档必须带有这些证据。

使用 `--author-evidence` 时，`portable/intake/` 同时保存工单、模型提示、各次模型原始回复、获准规格、初始 CAD 登记规格及八份初始原生文件。离线命令会核对获准回复与提交字节一致，逐项比对初始 MCP 构建及登记记录，并将初始规格、A 版许可改动和 B 版移孔对应到实际归档。使用 `--submission` 时，复核从提交文件开始。内置样件标记为 `fixture`，旧格式的模型或提交规格包标记为缺少初始构建证据。

```sh
uv run python -m cadmcp.commercial_evidence --evidence /path/to/acceptance
```

验证独立接收节点时，把完整验收目录复制到另一台运行同版本 CAD 的授权 Windows 节点。在仓库根目录执行以下命令，把 `sw2024` 换成接收节点配置的 SolidWorks 或 Creo 目标 ID。SolidWorks 目标仍需配置 `holes_via: cut`。

```powershell
uv run python -m scripts.win.replay_portable_delivery --evidence C:\cad-qa\incoming\acceptance --node-config C:\cad-qa\receiver.yaml --target sw2024 --output C:\cad-qa\receiver-replay
```

脚本先离线复核 A、B 两版，再在全新的工作区接收 B 并重新核对四张图纸、装配 BOM 和已登记的形位公差。接收节点将右孔从 Y=5 mm 移到 Y=-5 mm，在独立发布目录生成 C 版，再冷开八份原生文件，检查修订表、模型引用、孔位和关联尺寸，并渲染安装板 PDF 检查孔的实际印刷位置。`replay_report.json` 记录收发节点、接收报告校验和、C 版采用的 B 版基准和校验结果。新建的 `--output` 目录保存工作区、`releases/` 下的 C 版归档及 `plate-C.png`。

接收验收同时复制 B 版本地收件和 C 版归档到接收目录的 `portable/`。交给评审机时，保留发送侧的 `acceptance.json`、`portable/` 和 `project-parameters/`，以及接收侧的 `replay_report.json` 及其 `portable/`。评审机可独立核对三版归档、重新渲染 C 版四张 PDF、验证图上孔位，并检查原生回读记录、BOM、公差和 C 版与实际 B 版收件的对应关系。

`portable/B/restored/` 保存 C 版改孔前的恢复快照。离线复核以 B 版收件回执为基准，核对这些文件与 C 版历史中记录的复核输入是否一致。

```sh
uv run python -m cadmcp.commercial_evidence --evidence /path/to/acceptance --replay /path/to/receiver-replay
```

完成原生副本编辑后，脚本以新的 MCP 进程恢复项目。SolidWorks 和 Creo 用已接收的 A 版目录作为 `base_delivery`，检查工作区复导的四张 PDF，并在 B 版归档中核对接收报告及恢复记录。Inventor、NX 和 Solid Edge 用 `base_revision="A"` 从归档恢复。`cad_move_plate_holes` 先预检，再将实际位于 X=25 mm 的安装孔移到 Y=5 mm。SolidWorks 节点需配置 `holes_via: cut`。发布 B 版后回读孔位、安装板图的关联 25 和 30 mm 标注，以及总装与各工程图的包内引用。`revision-b/` 保留八份原生文件、归档报告、两张更新图的 PDF 和装配 STEP。安装板 PDF 须在投影视图区显示可见变化。独立 STEP 回导也会检查 B 版孔位。脚本核对整个过程前后的 A 版原生文件、规格和 PDF 校验和。

SolidWorks 和 Creo 的孔位改版原位再生已有总装和总装图。保存后从磁盘重新打开，核对原生实例与位姿、明细表、序号附着、视图和备注。实际改版时先重开总装测量实体干涉，通过后再更新工程图。新增穿入、既有干涉体积增加、装配定位或出图要求改变都会触发回滚。B 版验收报告在 `reissue.edit.assembly_verification` 中记录改版前后的干涉结果、总装文件及其 SHA-256，以及 CAD 实际加载的各级组件文件及其 SHA-256。单项验收会在 A 版总装图加入检验备注，并导出 B 版 PDF。

用 `cad_edit_existing` 修改导入的 SolidWorks 安装板工作副本时，系统重读实体孔位和工程图关联。两个方向的原生坐标尺寸完整覆盖新孔位时，保存原图并自动复导 PDF。涉及增减坐标标注的原生编辑会回滚。已登记规格的项目用 `cad_move_plate_holes` 续改，同步更新规格、原生模型与图纸。

SolidWorks 的普通通孔板改厚后，系统测量投影轮廓和原生公差框边界。与轮廓相交或间距不足的外置公差框沿轮廓外法向移开，保存并重开后核对框线和实体关联。导入的通孔板工程图用实体质量更新平台标题栏的重量文字。登记板件改厚时，尺寸与比例保持一致的俯视图或仰视图可以继续使用原来的基准位置。

完整流程中的 8 → 12 mm 板厚变更使用 `cad_set_parameters(preserve_native=true)`。原位改版适用于有独立板厚参数的普通通孔矩形板，其装配位姿、工程图图幅、比例和标注要求应保持兼容。回读应确认原板厚尺寸从 8 更新到 12 mm，原总装高度增加 4 mm，两个原生尺寸仍属于原投影视图，其他视图内同值的尺寸保持原样。检查图纸质量栏和两张工作 PDF。Creo 节点需要重新编译并部署包含 `drw.readback` 视图轮廓回读的 Toolkit 插件。参数改动涉及其他几何或需要重新布局时，可用默认重建流程。

已登记的空心阶梯轴可用同一接口验收。以初始轴为例，在 `updates` 设置 `{"SeatLength":23,"BoreDiameter":12}`，加 `dry_run=true` 预检原生控制量和已有装配位姿，随后执行。回读须确认轴首段变为 23 mm、总长变为 85 mm，Φ12 H7 孔贯穿全长。轴装入总装时，`assembly_placement_verifications` 记录已核对的实例、原生组件 ID、实际位姿和保存文件的 SHA-256。平台比较改参前后的原生约束记录，并逐一检查组件位姿是否符合改参后的规格。核对 `drawing_dimension_verifications` 中原轴段标注和视图仍可识别，`drawing_pdfs` 中保留完整纵剖，且登记的规格同步更新。若位姿、约束或尺寸校验失败，检查原模型、装配、图纸、规格和 PDF 是否恢复。

原位改参还会检查保存后视图的名称和纸面轮廓。`drawing_pdf_inspection` 记录每张 PDF 的 SHA-256、对应原生文件校验和，以及逐视图打印检查结果。检查区域使用 CAD 实际保存的位置，可覆盖手工摆放过的视图。模拟回归用仍含标题栏的 PDF 验证主视图缺失会触发回滚。Windows 授权用例还复核改版轴图上的双侧剖面线、贯穿孔壁和孔腔留白。[SolidWorks 视图轮廓接口](https://help.solidworks.com/2022/english/api/sldworksapi/SolidWorks.Interop.sldworks~SolidWorks.Interop.sldworks.IView~GetOutline.html) · [Creo 视图轮廓接口](https://support.ptc.com/help/creo_toolkit/protoolkit_plus/usascii/creo_toolkit/api/dita/794.html)

发布该次改参时，平台在写入修订栏后，从最终归档路径重开原生零件图和总装图。它核对视图轮廓与工作图一致，并按实测位置逐个检查归档 PDF 的视图。`verified_native_print_views` 返回通过校验的视图名称，归档 `change_report.json` 的 `native_print_verification` 记录轮廓及归档 CAD 文件和 PDF 的 SHA-256。若归档 PDF 漏印或视图在发布中移动，整版发布会撤回，可以用同一版号重试。

从该归档的 `base_revision` 或接收后的 `base_delivery` 恢复工作区时，平台会在新路径重新导出 PDF，核对打印页和原生视图位置。`restored_drawing_print_verifications` 返回此次回读与打印校验。打包和接收也会执行同样的核对，交付报告记录接收路径下的校验和。通过恢复的登记图纸在后续发布中自动沿用逐视图校验。

改参前可在 CAD 中另加一条检验备注并保存。Creo 会采用同一图纸的最新已保存迭代。改参后，`drawing_dimension_verifications` 的 `preserved_notes` 记录核对过的原生备注，总装图的 `preserved_bom` 记录复核过的原生明细表和气泡引线所指的实例。Creo 使用 `templates.assembly_bom_table` 启用原生重复区域表。明细表内容、气泡附着或备注发生变化时会撤回改参。使用已配置的 SolidWorks 和 Creo 节点运行 `uv run pytest -q tests/test_commercial_acceptance.py -k native_registered_shaft_preserves_manual_note_and_publishes`，可核对轴和底板实例的位姿，发布可续改规格，并在归档冷读中核对明细表、气泡、检验备注和新孔径。

SolidWorks 和 Creo 的完整验收用 `cad_set_project_parameters` 一次提交轴长和装配定位。平台核对两份登记规格及各自的原生依赖，再从同一检查点重建相关零件、装配和工程图。脚本核对实际建模顺序与预检一致，并检查两张图纸各重建一次。下游再生或出图规则失败时，恢复原生文件、版本迭代、登记规格和工作 PDF。成功调用的 `rollback_to` 记录改参前的检查点。

对已登记直肩阶梯轴，可用 `cad_set_project_parameters(preserve_native=true)` 批量修改轴段或贯穿孔尺寸。先用 `dry_run=true` 读取各轴的原生参数和现有图纸，确认 `native_edits` 与待更新图纸。正式执行时先写入本批所有轴，再各刷新一次共用总装和工程图。实体干涉检查读取两个改参后模型，PDF 和关联尺寸始终通过原位校验。用例使相向布置的两根轴分别加长和缩短 5 mm，保持两轴端面之间的间隙。通过 `require_clear_assemblies=true` 可要求改参后的总装完全无穿入。任一原生文件、图纸或 PDF 校验失败都会撤回整批。使用 `uv run pytest -q tests/test_commercial_acceptance.py -k native_project_preserves_two_registered_shafts` 运行授权实机用例。

同一批原位改参也可将普通通孔矩形板的独立板厚与阶梯轴尺寸一起更新。共用总装图使用两者合并后的总体尺寸，板件相关图纸还保留原孔特征、孔表、尺寸和标注身份。预检结果 `native_dimension_updates` 列出图纸上的目标尺寸，执行后的 `drawing_verification` 记录实测值和图纸及 PDF 的校验和。实机用例将板厚从 8 mm 增到 12 mm 并将轴加长 5 mm，共用总装图的两个方向分别增加 4 mm 和 5 mm。SolidWorks 节点使用 `holes_via: cut`。运行 `uv run pytest -q tests/test_commercial_acceptance.py -k native_project_resizes_registered_plate_and_shaft`。

固定式装配定位可通过 `place.mode: fixed` 建立。同一装配中，依原生坐标系重合配合定位的组件可随固定目标移动。运行 `uv run pytest -q tests/test_commercial_acceptance.py -k native_fixed_assembly_placement` 验收两种装配。预检记录直接移动实例的 ID 和跟随实例的配合目标。保存后冷读约束、实例位姿、实体干涉和总装图 PDF。Creo 节点需重新编译和部署提供 `asm.move_fixed`、`asm.occurrences(include_coordinate_targets=true)` 的 Toolkit 插件。 [SolidWorks 配合实体的引用组件](https://help.solidworks.com/2025/English/api/sldworksapi/SolidWorks.Interop.sldworks~SolidWorks.Interop.sldworks.IMateEntity2~ReferenceComponent.html) · [Creo 装配约束引用](https://support.ptc.com/help/creo_toolkit/protoolkit_pma/r12/usascii/creo_toolkit/api/dita/165.html)

SolidWorks 和 Creo 用 `place.mode: offset_csys` 和组件内显式的 `align` 坐标系建立可编辑偏移配合。运行 `uv run pytest -q tests/test_commercial_acceptance.py -k native_offset_coordinate_station`，验证偏移量从 −8 mm 改为 −10 mm 后，坐标系特征 ID、组件 ID 和配合引用可继续使用。用例检查跟随件和总装图 PDF。SolidWorks 原位编辑适用于单配置装配，并核对驱动草图及其三个定位点。Creo 节点需重新编译提供 `asm.offset_csys` 的 Toolkit 插件。[SolidWorks 插入坐标系 API](https://help.solidworks.com/2022/english/api/sldworksapi/SolidWorks.Interop.sldworks~SolidWorks.Interop.sldworks.IFeatureManager~InsertCoordinateSystem.html) · [Creo 原生偏移坐标系示例](https://support.ptc.com/help/creo_toolkit/protoolkit_plus/usascii/creo_toolkit/api/samples/UgGeneralCsysCreate_c.html)

同一组用例还以 `cad_set_project_parameters(preserve_native=true)` 将安装板厚从 8 mm 改为 6 mm。零件上的 `CS_Seat` 随表达式 `2*Thickness` 从 16 mm 移到 12 mm，原有装配偏移配合带动组件及跟随件各移动 4 mm。预检列出受影响的零件与装配基准，执行后的 `part_datum_verifications` 记录原生 ID、实测坐标系与保存文件的 SHA-256。用例随后核对总装图 30 mm 的关联尺寸和 PDF。SolidWorks 用单配置零件并冷读求解后的坐标系变换。Creo 需部署支持 `datum.csys_readback` 的 Toolkit。[SolidWorks 坐标系变换](https://help.solidworks.com/2023/English/api/sldworksapi/SolidWorks.Interop.sldworks~SolidWorks.Interop.sldworks.ICoordinateSystemFeatureData~Transform.html) · [Creo 坐标系数据](https://support.ptc.com/help/creo_toolkit/protoolkit_pma/r13/korean/creo_toolkit/api/dita/procsysdata_h.html)

批次启用 `require_clear_assemblies=true`。脚本先提交会产生约 720 mm³ 实体穿入的定位偏移 −4 mm，要求原生干涉检查拒绝提交并逐文件核对回滚后的 SHA-256。再以 −6 mm 定位提交同一批次，要求零干涉，并将批次内实测的文件校验和与随后独立回读的结果对照。报告保留 `project_interference_rollback` 和 `project_interference_verification`，对应的工作文件保存在 `project-parameters/`。

成功的批次启用 `verify_drawing_pdfs=true` 和 `verify_drawing_dimensions=true`，从重开的总装图和轴图分别复导 PDF、复核原生布局和关联标注。总装高度须为 18 mm，轴首段须为 22 mm。原生引用、视图或关联尺寸校验失败会回滚整批。两张工作 PDF、对应原生图纸和实测组件保存在 `project-parameters/verified/`。评审时会重新渲染工作 PDF，核对批次尺寸报告与独立冷读结果，并用文件校验和确认 PDF、尺寸和 A 版归档采用同一组工作原生文件。

批次成功后，验收脚本调用 `cad_verify_drawing` 重开两张工作图纸。核对轴图首段 22 mm、总装高 18 mm 均来自原生关联尺寸，同时要求各项复核尺寸使用保存的原生标识，并确认文件校验和与工作 PDF 的原生源文件一致。结果记录在 `project_drawing_native_checks`。Creo 节点应设置 `create_drawing_dims_only=yes`，使总体尺寸 ID 属于图纸。 [SolidWorks 尺寸全名](https://help.solidworks.com/2017/English/api/sldworksapi/SOLIDWORKS.Interop.sldworks~SOLIDWORKS.Interop.sldworks.IDimension~FullName.html) · [Creo 尺寸标识与归属](https://support.ptc.com/help/creo_toolkit/protoolkit_pma/r11.0/usascii/creo_toolkit/user_guide/The_ProDimension_Object.html)

完整验收用 `cad_change_commit(verify_drawing_dimensions=true)` 核对 A、B 版全部登记图纸，接收端续版沿用 B 版的检查要求。写入修订号和重绑引用前冷读工作图纸，随后从最终归档冷读并比较标注身份、视图、实测值和引用关系。即使替换标注的数值相同，也会撤回失败的发布。修正后可用原修订号重试。逐图记录保存在 `change_report.json` 的 `drawing_dimension_verification`，其中 `working` 含工作图纸的测量和原生文件校验和，PDF 复导也核对这份证据。打包、接收和恢复后再次打开原生图纸核对标注，交付报告和恢复结果分别记录 `drawing_dimension_verifications` 和 `restored_drawing_dimension_verifications`。

尺寸记录的 `attachment_targets` 表示 CAD 已完整识别该标注的附着对象。发布、打包、接收和恢复时，已识别的对象一旦丢失或指向其他几何体，就会撤回操作。现场验收应核对总装高度和轴段标注的这些记录。Creo 需重新编译 TOOLKIT 桥接器，才能在尺寸读回中包含附着对象。SolidWorks 会用原生接口比较指向同一对象但编码不同的引用。 [SolidWorks 持久引用](https://help.solidworks.com/2023/english/api/sldworksapi/SolidWorks.interop.sldworks~SolidWorks.interop.sldworks.IModelDocExtension~GetPersistReference3.html) · [Creo 尺寸附着对象](https://support.ptc.com/help/creo_toolkit/protoolkit_pma/r13/chinese_cn/creo_toolkit/Drawing_Dimension_Attachments_and_Dimension_Creation.html)

`acceptance.json` 的 `native_plate_thickness_revision` 记录零件图和总装图的原生文件名、SHA-256、前后视图轮廓及实际更新的关联尺寸。验收脚本再次打开原生图纸核对尺寸身份，并在 `plate-thickness/before/` 和 `plate-thickness/after/` 留存 PDF 与 PNG 预览。脚本比较承载厚度或总高标注的视图区域。两张图的该区域均须出现可见变化，且文件校验和须与取证时一致。

SolidWorks 和 Creo 的 `cad_check_interference` 每次调用都重新测量当前原生总装，并返回实际加载的文件路径。板厚原位改版也会在修改前及重开改版总装后各测量一次。出现新穿入或同一实例组合的干涉体积增加时，改版会回滚，工作 PDF 保留原样。孔位和板厚改版均校验总装测量使用了本次保存的零件和子装配文件，其他加载的文件须与改版前校验和相符。Creo 桥接器需要返回 `asm.interference` 的完整 `component_paths`，以区分子装配内的重复实例。 [SolidWorks 干涉检测](https://help.solidworks.com/2024/english/api/sldworksapi/SolidWorks.Interop.sldworks~SolidWorks.Interop.sldworks.IAssemblyDoc~InterferenceDetectionManager.html) · [Creo 全局实体干涉](https://support.ptc.com/help/creo_toolkit/protoolkit_plus/usascii/creo_toolkit/api/dita/1559.html)

从归档恢复的原生总装可以用 `cad_check_interference(name=...)` 测量，导入的总装可以用 `cad_check_interference(file=...)` 指定工作区文件。调用会从磁盘重新加载已保存模型，并在 `native_sha256` 中返回实测总装和活动引用的校验和。测量中有文件变化、加载了其他版本或存在未保存改动时，调用会停止并返回原因。归档续版验收分别测量恢复后的 A 版与 B 版总装，并留存两次结果。

原生装配的多级 BOM 和汇总 BOM 可用 `cad_export_bom(name=...)` 或 `cad_export_bom(file=...)` 导出。检查 SolidWorks 按实例引用的构型读取属性并跳过压缩及标记为排除的实例，Creo 按当前装配层级跳过非活动组件和骨架。两种 CAD 都应按实际重复实例累计数量，并返回用于导出的各文件 SHA-256。原生模型可用 `CADMCP_BOM_KIND` 填写物料分类，零件接受 `part`、`purchased` 或 `standard`，装配接受 `assembly`。采购清单使用这些分类，缺失时标为待分类。下料明细需用登记规格生成。续版验收保存 A 版的 CSV 与 B 版的 XLSX，并核对 BOM 和干涉检查使用的文件完全一致。

给 `cad_export_bom` 传入 `drawing` 工作区文件路径，可逐项核对指定装配图的顶层原生明细表并沿用图纸序号。检查图号、数量及原生模型对应关系，并在有名称和材料记录的情况下核对显示值。SolidWorks 验收使用单构型顶层表，也检查每行实际关联的实例。Creo 验收使用 `templates.assembly_bom_table` 配置的原生重复区域表。返回的 `drawing_bom_verification` 包含工作图路径、SHA-256 和实测行。Windows 续版用例分别核对 A、B 两版的明细表及序号。 [SolidWorks 明细行组件接口](https://help.solidworks.com/2021/english/api/sldworksapi/SolidWorks.Interop.sldworks~SolidWorks.Interop.sldworks.IBomTableAnnotation~GetComponents2.html)

发布时使用 `cad_change_commit(revision="B", verify_assembly_bom=true)`，可从最终归档路径重新核对装配图并在 `bom/` 内交付 XLSX。装配图须对应归档内的一份原生总装。`published_boms` 返回各图纸的工作簿路径，`change_report.json` 中的 `assembly_bom_verifications` 记录实测行及图纸、装配组件和 XLSX 的 SHA-256。出现数量、图号、关联或已登记属性差异时应撤回整个发布，修正后可重试同一版本号。以 `base_revision` 恢复时核对前版归档的工作簿，新一版重新生成。上述 Windows 续版用例还检查 A、B 两版的归档 XLSX 与工作区实测行一致。

在发布策略中将 `step_validator_config` 指向能在节点上加载 FreeCAD 的配置，再调用 `cad_change_commit(revision="B", step_models=["fixture", "plate"])`。名单填写已登记且与原生文件匹配的模型名。当前支持可由独立内核重建的拉伸件、简单阶梯轴及完全由这些登记零件组成的装配。SolidWorks 或 Creo 从最终归档路径导出 STEP，FreeCAD 回读并核对实体数量、几何与组件相对位姿，允许整体平移及坐标轴正交转换。`published_steps` 按原生文件名返回 `step/` 内的相对路径。`verified_step_exports` 记录输入原生文件、规格和 STEP 的 SHA-256，以及逐个实体的校验结果。回读失败会撤回整版发布。以 `base_revision` 恢复时会校验归档的 STEP 文件。

回导会拒绝实体之外的独立曲面和壳体，允许辅助线。装配中的重复实例按几何和位置公差与回导实体一一对应，STEP 中的实体排列顺序不会影响验收结果。

Windows 上可以参照仓库的 `config/node.freecad.example.yaml` 创建 `D:/cadmcp/node.freecad.yaml`。将 `workers[].python` 指向与 FreeCAD 模块兼容的 Python，将 `module_path` 指向包含 `FreeCAD.pyd` 的目录。`version` 填写 `FreeCAD.Version()` 返回的主、次版本，校验进程只需要加载 `FreeCAD` 和 `Part`，可省略 `gui`。 [FreeCAD Python 嵌入文档](https://github.com/FreeCAD/FreeCAD-documentation/blob/main/wiki/Embedding_FreeCAD.md)

配置 SolidWorks、Creo 授权节点和 FreeCAD 回读后，运行下列用例，检查移动孔位前后的 A、B 两版总装和安装板 STEP，以及 A 版归档是否保持完整。

```powershell
$env:CADMCP_FREECAD_TEST_CONFIG = 'D:\cadmcp\node.freecad.yaml'
uv run pytest -q tests\test_commercial_acceptance.py -k native_registered_hole_move_preserves_assembly_drawing
```

板厚预检用 `cad_set_parameters(dry_run=true, preserve_native=true)` 验证安装板和总装图的原生关联高度各增加 4 mm，并记录当前装配干涉基准，结果保存在 `native_plate_thickness_revision.preflight`。随后用 `cad_set_project_parameters(dry_run=true)` 预检同一批次的第一段轴长 22 mm 和总装高度 18 mm，结果保存在 `project_parameter_preflight`。正式改版后从 CAD 回读实际尺寸、轮廓、干涉和 PDF。将工作副本的主视图移到纸边后，可用原位预检验证视图出界。

另用一份工作副本将原主视图移到图纸边缘附近，留出不足以容纳改版的余量。原位改版应在写入板厚前被拒绝。正常位置下完成改版后，从磁盘重新打开工程图，确认原生轮廓没有新增出界，也没有新增或加剧与其他视图或孔表的重叠。保存后的校验或 PDF 导出失败时，确认原生文件、规格和 PDF 均回滚。 [SolidWorks 视图轮廓 API](https://help.solidworks.com/2025/english/api/sldworksapi/SOLIDWORKS.Interop.sldworks~SOLIDWORKS.Interop.sldworks.IView~GetOutline.html) · [Creo 视图轮廓 API](https://support.ptc.com/help/creo_toolkit/protoolkit_plus/usascii/creo_toolkit/api/dita/794.html)

检查 `cad_move_plate_holes` 和板厚原位改版返回的 `drawing_pdfs`。SolidWorks 和 Creo 会校验每张工作区 PDF 的页数、纸幅、方向和有效图面，并在 `drawing_pdf_inspection` 中记录结果及文件 SHA-256。任一附图的 PDF 导出或校验失败时，整次改版回滚，恢复原生文件、规格和已有 PDF。发布后用 `published_pdfs` 找到从写入修订号后的图纸生成的归档 PDF。对应原生图纸在 `change_report.json` 的 `release_references` 中记录 PDF 路径和 SHA-256。孔表单项验收渲染归档的 A、B 版 PDF 并比较俯视图，确认孔位变化在打印图面上可见。

SolidWorks 和 Creo 发布时在暂存包内从已写入修订号的工程图重新生成 PDF。平台打开并渲染 PDF，要求单页、纸幅及方向与出图计划一致，且有效图面有可打印内容。有效图面的检查区域避开纸边和底部标题栏。`drawing_pdf_inspection` 记录计划纸幅、实测尺寸和图面像素。通过 `cad_export_release` 再导出时使用同一检查。发布校验失败时可修正后重试同一修订号。

对已登记工程图调用 `cad_change_commit(revision="B", verify_drawing_views=true)`，发布会逐个检查计划视图区内是否有足够跨度和覆盖范围的打印线条。少印一个视图也会撤回整版发布。`verified_drawing_views` 列出每张图通过的视图，归档报告中的 `drawing_pdf_inspection` 保存视图位置、计划大小和实测覆盖范围。复导时使用同样的视图区，并与归档 PDF 比较。SolidWorks 和 Creo 的完整 A/B 验收均启用这项检查。

调用 `cad_change_commit(revision="B", verify_drawing_freshness=true)` 可对发布的工程图执行再生复核。CAD 从最终归档路径打开图纸，在内存中再生视图和图页，比较原生尺寸、标注引用、明细表以及逐页 PDF 图面。出图变化、再生失败或归档输入发生变化都会撤回整版，修正后可重试同一修订号。发布结果及归档报告的 `regenerated_drawings` 列出通过的原生图纸文件名。打包或从归档续改时，平台检查清单覆盖每张随图 PDF，并核对 `drawing_regeneration_verification` 中的 PDF 和原生引用 SHA-256。 [SolidWorks 全部图形再生](https://help.solidworks.com/2024/english/api/sldworksapi/SolidWorks.Interop.sldworks~SolidWorks.Interop.sldworks.IModelDocExtension~Rebuild.html) · [Creo 图页再生](https://support.ptc.com/help/creo_toolkit/protoolkit_pma/r2027/usascii/creo_toolkit/api/dita/756.html)

用 `cad_change_begin(sources=[...])` 导入原生工程图后，也可用 `verify_drawing_freshness=true` 归档。平台从工作图纸生成配套 PDF，核对归档路径的复导和再生结果。`native_drawing_pdfs` 返回该图对应的 PDF。原生版次保留图纸中的历史记载，归档版次见 `change_report.json`。SolidWorks 原生装配回读按实际加载文件核对活动实例，按保存路径核对抑制实例。

SolidWorks 和 Creo 的完整 A、B 版验收要求四张工程图逐张通过再生复核。`acceptance.json` 的 `published_drawing_pdfs` 和 `reissue.published_drawing_pdfs` 分别保留两版的再生记录。调用 `cad_export_release` 复导 PDF 时，平台会核对并返回该图的归档再生记录，验收脚本据此核对复导证据。孔位续版的 A、B、C 三版专项用例也启用该项。Creo 需重新编译并部署含 `drw.regenerate` 的 Toolkit 插件。

SolidWorks 和 Creo 的发布结果及 `change_report.json` 会给出 `specs_reusable` 和 `native_only_models`。用 `cad_edit_existing` 改动已登记零件后发布 A 版，再用 `base_revision="A"` 开启新会话。核对改过的零件及受影响的装配和图纸在 `restored_native_models` 中，未受影响的规格仍在 `restored_models` 中。用 `restored_native_models` 给出的相对文件名继续改参，检查关联图纸已刷新并发布 B 版。核对 `native_models`、`native_drawing_pdfs`、原生修订表、标题栏的 B 版版本号，以及报告中的 `archived_pdf_verification`。重开 B 版并验算 A 版原生文件、规格和 PDF 的 SHA-256。发布前可用 `cad_build_*` 登记包含改动的完整规格并重建对应模型。零件或装配在 CAD 中另行保存且字节发生变化时，也通过原生文件续改。

```powershell
$env:CADMCP_SOLIDWORKS_TEST_CONFIG = 'D:\cadmcp\node.yaml'
$env:CADMCP_CREO_TEST_CONFIG = 'D:\cadmcp\node.yaml'
uv run pytest -q tests\test_commercial_acceptance.py -k 'native_registered_hole_move or native_registered_plate_thickness_rejects_assembly_interference'
```

用下面的单项测试验收从归档继续原生改参。SolidWorks 节点使用 `holes_via: cut`，Creo 节点使用含原生出图回读的 Toolkit 插件。两种 CAD 分别把有两个通孔的 8 mm 板改到 12 mm 后发布 A 版，再从 A 版续改到 16 mm 并发布 B 版。测试从归档只读打开零件、总装和工程图，检查实体厚度、通孔贯穿、图纸关联尺寸、修订表、包内引用和复导 PDF。零件图和装配图都须在主视图区域呈现改版。测试保留原生文件、PDF、PNG 预览和 `native-archive-evidence.json`。请为 `--basetemp` 使用新的空目录。

```powershell
uv run pytest -q tests\test_commercial_acceptance.py -k native_archive_continuation --basetemp D:\cadmcp\evidence\native-archive-001
```

板厚干涉单项验收将垫块放在 8 mm 板的上表面。两者起初只接触。板厚改为 12 mm 时，原生 CAD 应量到约 1440 mm³ 的穿入并拒绝改版。测试比较改版前后的工作文件校验和，确认回滚后板厚为 8 mm 且干涉数为零。

孔位干涉单项验收让 Φ5 定位销穿过 8 mm 板上的 Φ7 通孔。孔心移开 10 mm 后，原生 CAD 应量到约 157.08 mm³ 的穿入并回滚。测试核对工作区中的原生文件、规格和既有 PDF 校验和，并复测原装配的干涉数为零。`dry_run` 核对规格和编辑条件，实体干涉在实际再生后的装配中测量。

`accept_commercial.py` 逐张渲染四张发布 PDF，以及原生改版后的安装板、总装和空心轴 PDF。脚本核对页数、纸幅和方向，并按出图计划的位置与大小检查每个投影视图是否有可打印线条。每张改版 PDF 至少有一个规划视图区出现可见变化，单独改标题栏或 PDF 元数据无法通过。`pdf-previews/release/` 与 `pdf-previews/native-edit/` 分别保留两阶段的 PNG。报告记录实际纸幅、逐视图检测结果、预览 SHA-256 和用于改版比较的发布预览 SHA-256。用 CAD 原生回读检查尺寸是否更新，再用预览和原始 PDF 复核引线附着、剖面线、尺寸重叠、文字截断和打印比例。渲染依赖随默认 `uv run` 环境安装。

SolidWorks 和 Creo 的安装板 A、B 版 PDF 还会核对俯视或仰视中的圆孔轮廓。按图纸比例，以保持原位的左孔校准纸面位置，再检查右孔在 A 版的 (25, 0) 和 B 版的 (25, 5) 位置。右孔只改标注、仍留在旧位置或迁移后残留旧轮廓均会导致验收失败。证据写入 B 版安装板 PDF 的 `pdf_inspection.hole_contours`，包括纸面校准偏移、按比例计算的孔径和每个象限的轮廓采样数。

SolidWorks 和 Creo 的空心轴 PDF 会按纸面比例检查纵剖。脚本定位两端面，并逐段核对外轮廓、两侧孔壁及剖面线。孔腔中间允许原生轴线，两侧留白区域出现剖面线或填色会导致验收失败。A 版与原生改版的 `pdf_inspection.longitudinal_section` 保存定位结果、孔壁覆盖率、剖面线检测数及孔腔用墨比例。两种 CAD 的空心轴实机专项也对归档和改版 PDF 执行该检查。

总装图可能用阵列中较外侧的实例引出序号，明细表仍按图号合计全部实例。Creo、NX 和 Solid Edge 的验收报告用 `assembly_balloon_instances` 记录规划选择，冷读和原生编辑后都核对实际引线的实例关联。查看 PDF 时确认引线能从所指实例直接引到序号，避开相邻件的投影。

在 Creo 中保存 `.tbl` 明细表模板，设置一个 Flat、No Duplicates 的重复区域，并将它指定为 BOM 球标区域。表原点在左下角，数据行向上展开。按顺序定义「序号、代号、名称、数量、材料、模型」六列，重复行分别用 `&rpt.index`、`&asm.mbr.PART_NO`、`&asm.mbr.TITLE`、`&rpt.qty`、`&asm.mbr.MATERIAL` 和 `&asm.mbr.name`。球标使用简单样式，显示 `rpt.index`。把保存的文件路径填到 `templates.assembly_bom_table`。检查总装 CAD 中的球标随明细表行关联，以及 PDF 中的球标位置。原生序号由 Creo 的重复区域分配。 [重复区域与原生球标](https://support.ptc.com/help/creo/creo_pma/r2027/usascii/detail/To_Show_BOM_Balloons_in_an_Assembly_View.html) · [球标区域设置](https://support.ptc.com/help/creo/creo_pma/r2027/usascii/detail/To_Set_a_BOM_Balloon_Region_in_a_Table.html)

`evidence_collected` 表示自动化步骤完成。脚本先释放工作区里的模型，再从发布目录只读打开工程图与装配。`cad_open_existing(native_readback=true)` 返回 CAD 实际加载的引用、原生视图数和特征名，并以 mm 和项目坐标返回实体包围盒。验收要求引用全部解析到发布目录中的指定文件和迭代，板厚变更前后量测为 8 mm 和 12 mm，装配总高为 18 mm。脚本还检查发布图纸上的关联线性尺寸、安装板孔位坐标和 `2×Φ7 通` 标注，并确认圆边实际直径为 7 mm。Creo 节点须重新编译并启动支持 `drw.annotations` 的 TOOLKIT 进程。图形界面复核覆盖原生特征可编辑性、投影、尺寸和孔引线的附着位置、明细表及打印表现。

关键出图操作报错时，CAD 会保留已生成的工作图。使用 `cad_validate` 查看 `D024` 中的视图、标注引用和 CAD 错误，并按 `regen.oplog` 核对对应操作。默认发布门禁会阻止这类图纸归档。Creo 还会检查再生后是否能按名称回读要求的模型视图。

形位公差单项验收为安装板生成平面度 0.01 mm、平行度 0.02 mm（A）和位置度 Φ0.05 mm（A、B）。从磁盘重开 A 版归档、原位修改板厚后的图纸和右孔沿 Y 移动 5 mm 后的图纸，核对框格值、直径符号、基准顺序、显示和面公差引线。Creo 测试还比对各阶段的原生框格 ID。请重新编译含 `drw.gtol_readback` 的桥接器，使用已配置起始零件和工程图模板的 Creo 节点。SolidWorks 专项使用 2023 或更新版本。实机图形界面复核位置度框格与孔标注的排布和 PDF 字形。

SolidWorks 和 Creo 在普通原生改版、板厚改版、安装板移孔及图纸发布时比较可见原生框格的内容及可识别的引线目标。移孔在保存前和重开已保存工程图后各复核一次，覆盖坐标尺寸和孔表。安装板验收要求 `drawing_verification` 中的 `tolerance_frames_verified_after_save` 为 3。报告同时核对移孔后图纸的 SHA-256。框格缺失、公差值、基准顺序或已识别的引线目标改变时，改版回滚并保留原图和 PDF。Creo 节点需使用支持在 `drw.annotation_references` 中回读框格的 Toolkit。 [Creo 注释与形位公差](https://support.ptc.com/help/creo_toolkit/protoolkit_pma/r13/usascii/creo_toolkit/user_guide/Cross_referencing_Gtols_and_Drawing_Annotations.html) · [SolidWorks 原生公差接口](https://help.solidworks.com/2023/English/api/sldworksapi/ReleaseNotes-sldworksapi.html)

```powershell
uv run pytest -q tests\test_commercial_acceptance.py -k gtol_survives_publication --basetemp D:\cadmcp\evidence\native-gtol-001
```

SolidWorks 安装板俯视图更新后按计划选取基准和孔圆，调用原生坐标尺寸接口分别建立横向和纵向标注。操作日志记录每组的基准、选取点、标注引用及 CAD 回读值。实机复核横向 0、15、65 mm 与纵向 0、25 mm，确认两组零位同源，并检查引线指向孔中心。

SolidWorks 对顶面和底面的普通圆形通孔建立完整约束。同组圆孔保持等径，`Hole1Diameter` 驱动整组孔径。新生成的简单矩形安装板使用板外固定定位点，让 `Hole1U`、`Hole1V` 等草图尺寸分别驱动每个孔的两个坐标。绝对坐标可为负或零。原生回读通过实体圆柱壁和孔口圆边量测孔的中心、直径及贯穿范围，并用实体极值量测板的包围盒。原生编辑再生后先检查实际孔壁和板体积，再保存。[SolidWorks 实体极值 API](https://help.solidworks.com/2025/english/api/sldworksapi/SolidWorks.Interop.sldworks~SolidWorks.Interop.sldworks.IBody2~GetExtremePoint.html)

验收根据回读孔心定位左孔对应的驱动尺寸，适用于规格中两孔的任意排列顺序。将左孔的绝对 X 从 −25 mm 移到 −20 mm，同时将 `Hole1Diameter` 从 7 mm 改为 8 mm。80 mm 宽的新版样件定位点 X=−45 mm，对应草图距离由 20 mm 改为 25 mm。脚本也识别使用模型原点定位的早期文件。关闭后重开模型，核对左孔 X=−20 mm、右孔 X=25 mm、两孔直径均为 8 mm 且贯穿新板厚。重开工程图后，核对原有坐标尺寸从 15 mm 更新为 20 mm，同一条直径尺寸显示 `2×Φ8 通`。[SolidWorks 特征面 API](https://help.solidworks.com/2024/English/api/sldworksapi/SOLIDWORKS.Interop.sldworks~SOLIDWORKS.Interop.sldworks.IFeature~GetFaces.html)

Creo 实机验收通过 `set_variable` 把归档副本的 `CADMCP_DIA_MOUNT` 从 7 改为 8 mm，同时按左孔实际孔心选择坐标控制量，将其 X 从 −25 mm 改为 −20 mm。右孔保持 X=25 mm，两孔贯穿新的 16 mm 板厚。保存前校验原生切除特征 ID、草图尺寸、完整孔壁面积和实体体积。重开图纸后，左孔原坐标尺寸从 15 mm 更新到 20 mm，尺寸 ID 保持原值，孔径引线保留 `&CADMCP_DIA_MOUNT:att_mdl` 引用并显示 `2×Φ8 mm 通`。实机需重新编译支持 `position_datums` 的 Creo TOOLKIT 桥接器。 [PTC 草图与模型尺寸映射](https://support.ptc.com/help/creo_toolkit/protoolkit_pma/r2027/usascii/creo_toolkit/api/dita/3729.html)

新生成的简单矩形安装板使用板边作为草图定位基准。`cad_inspect_existing` 显示 `CADMCP_HOLEX_<孔组>_<序号>` 和 `CADMCP_HOLEY_<孔组>_<序号>`，数值为零件坐标系中的毫米坐标。可能导致孔破边、相切或重叠的更新会在写入 Creo 尺寸前被拒绝。直接用 `cad_edit_existing` 拆分共享坐标或破坏等距孔排时，图纸刷新和 PDF 导出会拦截旧标注。已登记规格的矩形板用 `cad_move_plate_holes` 在原 Creo 图中更新关联定位，保留有效尺寸和原生备注，并保存新迭代。缺少原生孔表或节距登记信息的旧图需按规格重新出图。

在授权 Creo 节点运行下面的单项验收。A 版安装板图包含一条原生检验备注。B 版增加 30 mm 关联标注，保留 25 mm 标注及原孔径引线，并核对 A 版校验和。检查发布的 B 版 PDF 上两条 Y 坐标尺寸是否共用相同基准、尺寸界线是否分别指向两个孔。

等距三孔变体在 A 版用原生前后缀显示 `2×25(=50)`，其中 50 mm 由首末孔圆心测得。B 版把中孔移到 (−5, 5) mm，换为关联孔位坐标。C 版把中孔移回后再次回读 50 mm 跨度、节距和检验备注。核对 PDF 的单位、文字和尺寸界线。 [Creo 图纸尺寸附着读取](https://support.ptc.com/help/creo_toolkit/protoolkit_pma/r13/french/creo_toolkit/api/dita/851.html)

孔表变体使用第一页单一正投影视图中的圆形通孔表。将第二个孔移到 (−30, 12) mm 后，B 版保留 A2，表内坐标由 (65, 25) 更新为 (10, 37) mm。节点需重编支持 `drw.plate_hole_table` 的 TOOLKIT 桥接器。打开 B 版原生图纸和 PDF，核对可编辑的 X/Y 单元格、孔表位置、A2 引线与圆孔的连接，以及 `X0 Y0` 的位置。用 B 版继续会话时检查孔号仍对应原孔。 [PTC 原生表格单元格](https://support.ptc.com/help/creo_toolkit/protoolkit_pma/r12/chinese_cn/creo_toolkit/user_guide/Reading_MBD_or_DrawingTables.html)

```powershell
$env:CADMCP_CREO_TEST_CONFIG = 'D:\cadmcp\node.yaml'
uv run pytest -q tests\test_commercial_acceptance.py -k native_creo_plate_reissue
```

自动化还会把归档安装板、垫块、装配及零件图和装配图复制到证据目录的 `native-edit/`。垫块位于安装板下方，安装板增厚时装配总高会随之变化。脚本先确认 CAD 加载副本中的引用，再修改 SolidWorks 的 `Thickness` 全局变量或 Creo 的 `THICKNESS` 参数，将板厚从 12 mm 改至 16 mm，随后刷新装配和两张工程图。Creo 验收会核对该参数驱动的拉伸深度和 `MP_Top` 偏移尺寸。

脚本清理会话中的副本后从磁盘先打开装配图，再回读装配与零件图。验收要求引用指向副本中实际保存的文件及 Creo 迭代，装配总高由 18 mm 更新至 22 mm，原零件图厚度尺寸和装配图总高尺寸保留原有名称和所属视图，其余关键尺寸及孔注释的内容和引线附着仍通过检查。脚本还将 CAD 回读的实体体积与两孔贯穿当前板厚的体积核对，可发现孔深停在旧板厚的情况。报告记录修改、重新生成和回读证据，并重新核对归档文件的 SHA-256。Creo 图形界面复核时，检查总高的两条尺寸界线分别附着于安装板和垫块的外缘。

Creo 发布时先释放暂存文件所对应的工作区模型，再逐个打开暂存区内的最新原生迭代。检查 `release_references` 中的物理文件名，例如 `plate.prt.10`。若 Creo 加载了包内模型的其他目录副本或历史迭代，发布会返回对应的文件路径。装配和图纸所需的 Creo 文件可放在同一交付目录，或使用节点能够验证的搜索路径。实机验收还需用 `cad_open_existing` 回读具体迭代，并比较发布前后的尺寸、特征和文件校验和。

测试关联改版时，保持生成的零件、装配和工程图同时打开，并另开一份独立文档。改板厚后，平台会先按反向依赖顺序释放待替换的工作区文档，再重建并更新引用。检查独立文档仍在会话里，源零件、装配和工程图使用新版几何。若重建中断，`cad_change_status` 的 `needs_rebuild` 标记仍待重建的文件，导出和发布会检查该状态。

Creo 的统一验收在 `native-edit/` 中修改 A 版空心轴副本。脚本按实际迭代回读实体、全剖图、轴向尺寸链、孔径及引线，确认总长从 84 mm 更新到 87 mm，内孔从 Φ10H7 更新到 Φ12H7，上偏差变为 +0.018 mm。轴和图纸各保存新迭代，原有轴向尺寸和直径标注保留身份。孔径增至 Φ19 时，径向壁厚检查会阻止写入新迭代。报告核对 A 版原生文件、改版原生文件及对应 STEP 和 PDF 的 SHA-256。

Creo 直肩空心轴也可以单独通过 MCP 验收。编译仓库中的 TOOLKIT 程序，启动 CREOSON，并配置公制起始件和公制图纸模板。在授权节点运行以下测试。

```powershell
$env:CADMCP_CREO_TEST_CONFIG = 'D:\cadmcp\node.yaml'
uv run pytest -q tests\test_commercial_acceptance.py -k test_native_creo_shaft
```

用例按规格生成三段轴和关联纵向全剖图。首段长度改到 22 mm 后发布 A 版，总长为 84 mm，通孔为 Φ10H7。随后通过 `cad_edit_existing` 修改工作区中的 `CADMCP_SHAFT_L1`、`CADMCP_SHAFT_D2` 和 `CADMCP_BORE_D1`。改好后从磁盘重新打开零件与工程图，核对总长更新到 87 mm，第二段外径为 Φ34，Φ12H7 通孔的上偏差为 +0.018 mm，且孔径引线仍附着于原生圆边。孔径改到 Φ19 时，低于 1 mm 的径向壁厚会阻止保存新迭代。用例另外导出 A 版 STEP 和 PDF，并复核归档文件的 SHA-256。

用例在发布前加入一条原生检验注释并保存工作图纸。发布只在暂存图纸上填写 `CADMCP_REVISION` 和平台管理的修订表。`published_files` 给出归档后实际保存的 `.drw` 迭代号。冷打开该迭代核对修订表文本、原有注释、孔引线 ID 和归档零件路径。比对工作图纸和归档图纸各自的 SHA-256。此用例需要重新编译支持 `model.modified` 和 `drw.delete_table` 的 Creo TOOLKIT 进程。 [PTC 图纸表格接口](https://support.ptc.com/help/creo_toolkit/protoolkit_pma/r12/usascii/creo_toolkit/user_guide/Creating_Drawing_Tables.html)

图形界面复核纵向剖切是否通过孔轴线、孔腔是否留白、实体两侧剖面线是否连续，以及各轴向尺寸和外径/孔径引线的可读性。外径与孔径使用标称值关联模型参数的 Creo 引线注释，轴向尺寸关联端部或轴肩圆边。当前自动验收覆盖未断开的直肩模型及单一同轴通孔。[PTC 原生剖视接口](https://support.ptc.com/help/creo_toolkit/protoolkit_plus/usascii/creo_toolkit/api/dita/928.html)

### Autodesk Inventor

在有许可证的 Windows 节点配置 `inventor2026`。工作进程使用系统注册的 Inventor COM 版本，`cadmcp doctor` 应返回 `inventor2026`。节点使用公制 IPT、IAM 和 IDW 模板，可在 `templates.part`、`templates.assembly` 和 `templates.drawing` 中指定文件。

```powershell
uv run python scripts\win\accept_commercial.py --node-config D:\cadmcp\node.yaml --target inventor2026 --workspace D:\cadmcp\workspaces --output D:\cadmcp\acceptance\inventor-a
```

脚本生成矩形安装板、垫块、原生约束装配、三段空心轴及四张 IDW。板厚改为 12 mm 后，把 `Seat` 设为 −4 mm 以验证实体相交 720 mm³，再恢复至 −6 mm 以确认干涉为零。轴第一段从 20 mm 改到 22 mm 后发布 A 版。脚本冷读并核对实体体积、实例引用与定位、明细表、引线序号、轴线和 Φ10H7 全长纵剖。输出归档校验后的原生文件、四张 PDF 及轴和装配 STEP。

Inventor 在暂存的 IDW 上写入修订号及原生更改记录表。发布前后核对原有视图、关联标注和实际加载的模型路径。`change_report.json` 记录归档 IDW 的修订号及工作、归档文件的 SHA-256。轴类单独验收在发布前原生修改第一段长度，并手工添加检验注释。重新打开归档 IDW 核对原尺寸和手工注释，检查工作图纸的 SHA-256。[Inventor 原生表格接口](https://help.autodesk.com/cloudhelp/2026/ENU/Inventor-API/files/CustomTables_Add.htm)

脚本随后在归档副本中把 `CADMCP_Thickness` 改为 16 mm、`CADMCP_Dia_Mount` 改为 8 mm、`Seat` 改为 −7 mm。安装板的每个圆通孔在 IPT 中有可编辑的 `CADMCP_HoleX_<孔组>_<序号>` 和 `CADMCP_HoleY_<孔组>_<序号>`，单位为 mm。脚本将左孔 X 从 −25 mm 改为 −20 mm，回读圆柱壁的中心、直径和贯穿范围，并确认原有 IDW 坐标尺寸从 15 mm 更新为 20 mm。重新打开 IDW 时也会核对厚度、孔径、装配总高从 18 mm 更新至 23 mm，以及原明细表和引线序号。另将轴总长从 84 mm 改到 87 mm，孔从 Φ10H7 改为 Φ12H7，上偏差从 +0.015 mm 更新为 +0.018 mm。`native-edit/` 保留改版安装板、总装和轴的 PDF，以及轴的 STEP。最后复核归档 SHA-256。人工复核孔注释、剖面线、孔腔留白、尺寸引线、明细表布局及 PDF 打印效果。[Inventor 草图坐标尺寸接口](https://help.autodesk.com/cloudhelp/2027/ENU/Inventor-API/files/DimensionConstraints_AddTwoPointDistance.htm)

轴类建模、装配改版和图纸发布可以在同一授权节点单独验收。

```powershell
$env:CADMCP_INVENTOR_TEST_CONFIG = 'D:\cadmcp\node.yaml'
uv run pytest -q tests\test_inventor.py -k test_native_inventor_shaft
```

建模用例生成三段直肩空心轴，以原生圆草图、拉伸和通孔控制各段几何。第一段通过规格从 22 mm 改到 24 mm，再通过 MCP 原生改参改到 27 mm，第二段外径改到 Φ34，通孔改到 Φ12。磁盘回读核对圆柱面、通孔贯穿深度和体积。孔径增至 Φ23 时，最小径向壁厚低于 1 mm，修改被拒绝。样轴装入底座后再伸长 3 mm，装配总高从 71 mm 更新到 74 mm，并导出零件和装配 STEP。[Inventor 工作平面偏置](https://help.autodesk.com/cloudhelp/2026/ENU/Inventor-API/files/WorkPlanes_AddByPlaneAndOffset.htm) · [Inventor 原生通孔](https://help.autodesk.com/cloudhelp/2026/ENU/Inventor-API/files/HoleFeatures_AddDrilledByThroughAllExtent.htm)

出图用例核对关联 `.idw`、孔轴线剖切、剖面线、两条通孔壁、参考尺寸和配合偏差，并导出 A 版及工作文件的 PDF。在 Inventor 图形界面中检查剖视区域的边界、关联轴线和尺寸两端的几何引用。当前轴类图按全长绘制，尺寸链要求轴肩可见。[Inventor 原位剖切](https://help.autodesk.com/cloudhelp/2024/ENU/Inventor-API/files/BreakOutOperations_Add.htm) · [Inventor 配合偏差](https://help.autodesk.com/cloudhelp/2026/ENU/Inventor-API/files/Tolerance_SetToDeviation.htm)

#### Inventor 钣金支架与展开

在 Inventor 2025 或更新版本运行。默认使用 Inventor 安装中的公制钣金模板，也可在节点配置的 `templates.sheet_metal` 指定空白的钣金子类型 IPT。

```powershell
$env:CADMCP_INVENTOR_TEST_CONFIG = 'D:\cadmcp\node.yaml'
uv run pytest -q tests\test_inventor_sheet_metal.py -k test_native_inventor_sheet_metal
```

用例生成一个 120 × 80 mm 的矩形钣金支架，包含两个相对的 90° 上翻边及两个底板通孔。把前翻边从 35 mm 改到 37 mm 后发布 A 版。回读确认折弯实体、关联 IDW 展开视图和两条折弯注释，再从归档导出 PDF 和 DXF。校验会比对 IPT、IDW 和 DXF 中的封闭外轮廓、孔心、孔径、折弯线端点和方向。DXF 使用 `CUT_OUTER`、`CUT_INNER`、`BEND_UP` 和 `BEND_DOWN` 层标识下料轮廓和折弯方向。[Autodesk 原生展开视图](https://help.autodesk.com/cloudhelp/2026/ENU/Inventor-API/files/DrawingViews_AddBaseView2_Sample.htm) · [DXF 层选项](https://help.autodesk.com/cloudhelp/2026/ENU/Inventor-API/files/DataIO_WriteDataToFile.htm)

发布后对工作文件执行原生改参，将前翻边增至 42 mm，孔径从 6 mm 改至 7 mm。重新打开 IDW，核对两条折弯注释仍指向原折弯线，展开高度及两个折弯基线尺寸增加 5 mm。再次导出 PDF 和 DXF，并核对 A 版原生文件 SHA-256。图形复核时查看 DXF 的下料轮廓、孔心与折弯方向，以及 PDF 中折弯注释和尺寸界线的附着位置。

在 42 mm 的原生改版保存后打检查点，将前翻边继续增至 44 mm，再回滚。检查点应按原字节恢复 IPT 和 IDW。冷打开应测得 42 mm 的前翻边，原工程图尺寸和折弯注释继续关联同一工作区零件。

### Siemens NX

在 `workers` 中启用 NX 项，填写对应发行系列及 `run_journal.exe` 的绝对路径。在该版本的 NX Tools Command Prompt 运行下列命令，让批处理进程使用本机的 NX 安装和许可配置。可选配置 `step_settings` 指向 AP242 转换器设置文件。

```cmd
uv run cadmcp doctor --node-config D:\cadmcp\node.yaml
uv run python scripts\win\accept_commercial.py --node-config D:\cadmcp\node.yaml --target nx2312 --workspace D:\cadmcp\workspaces --output D:\cadmcp\acceptance\nx-a
```

脚本通过 MCP stdio 生成一块安装板、两个同图号的垫块实例、一个带 Φ10H7 同轴通孔的三段轴和四张图纸。把板厚从 8 mm 改至 12 mm，验证安装板与两个垫块均相交，再调回贴合位置，确认无实体干涉。把轴的第一段从 20 mm 改到 22 mm，确认纵剖随规格重建。发布后回读组件位姿、固定与刚性组约束、孔位和孔深、关联标注、明细表与引线实例，并复核全长纵剖的两侧孔壁、中心线及 Φ10H7 偏差。输出目录包含 `acceptance.json`、装配及空心轴 STEP、四张 PDF、明细 CSV 和 `released-native/` 中通过 SHA-256 校验的八个发布 `.prt` 文件。

脚本另在 `native-edit/` 中重开归档副本，将板厚从 12 mm 改到 16 mm、两孔直径从 7 mm 改到 8 mm，并将左孔中心从 X=−25 mm 移到 X=−20 mm。重开零件核对孔位、孔径、贯穿深度和原生孔特征。重新读取装配与图纸，核对装配总高从 18 mm 增至 22 mm，原左孔坐标标注保持相同 NX 标识并从 15 mm 更新至 20 mm，右孔坐标仍为 65 mm。明细和序号应指向原实例。空心轴副本改为总长 87 mm、内孔 Φ12H7，回读确认图上的原总长和孔径标注随动，上偏差更新为 +0.018 mm。`native-edit/` 留存改版的零件图 PDF、装配图 PDF、空心轴 PDF 和 STEP，报告记录文件与源模型的校验和，并复核所有 A 版归档。`evidence_collected` 表示自动步骤通过。在 NX 和 PDF 查看器中复核孔位、原生交互、剖面线、孔腔留白和尺寸箭头位置。

可用以下命令单独运行 NX 适配器实机测试。出图测试使用垫块与安装板之间留缝的样件，另有一个嵌套装配测试。

```cmd
set "CADMCP_NX_TEST_CONFIG=D:\cadmcp\node.yaml"
uv run pytest -q tests\test_nx.py -k native_nx
```

零件用例从规格生成安装板 `.prt`，使用独立 NX 进程回读孔中心、孔径和外形。板厚由 8 mm 修改至 12 mm 后发布，重开归档并导出 STEP。工作副本继续将 `CADMCP_Thickness` 改至 16 mm，`CADMCP_Dia_Mount` 改至 8 mm，复核孔壁贯穿新板厚以及归档文件校验和。

阶梯轴用例生成沿 +Z 的三段实心轴和独立工程图。核对圆柱特征、实体外圆、体积，以及图上各段的关联长度、直径、总长和中心线。规格改参把第一段从 20 mm 改到 22 mm，再发布 A 版。重开图纸确认总长 84 mm、中段为 Φ36k6，上下偏差为 +0.018 mm 和 +0.002 mm，并导出 PDF 和 STEP。

原生编辑用例在工作副本中把 `CADMCP_ShaftL1` 改到 25 mm、`CADMCP_ShaftD2` 改到 28 mm。通过 MCP 刷新后，两个轴肩应位于 Z=25 mm 和 Z=63 mm，图上总长及中心线应更新至 87 mm，中段关联直径应更新至 Φ28k6，上下偏差应重算为 +0.015 mm 和 +0.002 mm。核对发布文件校验和，并在 NX 中检查直径的原生公差设置和 PDF 图面的公差带代号、上下偏差、附着位置、括号参考尺寸及中心线线型。

空心轴用例生成三段轴及全长纵剖图。先把第一段从 20 mm 改到 22 mm，再发布 A 版及 STEP、PDF。发布图纸应显示总长 84 mm、Φ10H7（上偏差 +0.015 mm、下偏差 0）和两侧沿全长的内壁。在工作副本中把 `CADMCP_ShaftL1` 改到 25 mm、`CADMCP_BoreD1` 改到 12 mm。重开模型确认 `ThroughBore` 为可编辑孔特征，内壁同轴且贯穿 Z=0–87 mm。工程图的总长、中心线及关联内孔尺寸应随之更新，Φ12H7 的上偏差应重算为 +0.018 mm。用例核对发布文件校验和。打开导出的 PDF，检查两侧实体区域均有剖面线、孔腔留白、剖切边延伸至两端、关联标注箭头指向内孔两壁，以及工程图中未显示剖切辅助轮廓。可将 STEP 回导测量孔中心、直径及贯穿范围。

`fit_deviations=false` 时只标公差带代号，开启数值标注时使用共享 GB/T 1800.2 表格涵盖的公差带与尺寸范围。细长实心轴断开用例从总长 384 mm 的模型去除 Z=56–324 mm 的中间图面，核对两个保留视图片段、8 mm 图上间隙和标注实长。规格改参将总长增至 394 mm 并把第二条断开位置移动到 Z=334 mm，再发布及导出 PDF。对工作副本做原生改参将尾段增至 29 mm 后，总长应更新至 399 mm。若改模后旧断开跨越轴肩，系统应拦截刷新和 PDF 导出。在 NX 中核对断开线与中心线。细长空心轴用 `broken_view=false` 画全长纵剖。如果原生编辑后的轴超出已有剖切边界，通过规格重建工程图。

装配用例生成安装板与垫块的子装配，再将子装配旋转 90° 安装到总装。用例分别检查有间隙、实体相交和贴合三种状态。发布后重开原生文件，复核固定及刚性组约束的成员、组件位姿和实际引用。移动整套归档后再次打开并核对所有引用来自新目录。随后修改工作副本里的板厚，确认两级装配外形随零件更新，并核对发布文件校验和。

出图用例生成安装板零件图和装配总图，分别保存在与模型同目录的独立 `.prt`。装配总图包含一块安装板、同图号的两个垫块、一级明细表和各图号的引线序号。用例核对实际明细表件数、图号、材料，以及序号的引线是否关联到正确的组件实例。改板厚后两张图随规格重建，发布文件可导出 PDF。将归档复制到另一目录后重开，复核图纸的模型引用、明细和序号。再对工作副本做原生改参，核对关联尺寸、明细及序号，板厚应由 12 mm 更新至 16 mm，孔标注应由 2 × Φ7 通更新至 2 × Φ8 通，原左孔坐标标注应从 15 mm 更新至 20 mm，装配总高应由 20 mm 更新至 24 mm。

通过 `cad_inspect_existing` 查看已有安装孔的 `CADMCP_HoleX_<孔组>_<序号>` 和 `CADMCP_HoleY_<孔组>_<序号>`，坐标为零件坐标系中的毫米值。原生改版会拒绝破边、相切或相交的孔。`cad_move_plate_holes` 在单页矩形板原生图上更新关联孔坐标，共用坐标分开时补标注，并保留现有视图、检验备注和更改记录。早期图纸需要先具备受控的关联孔坐标标注。用 `cad_edit_existing` 单独移动零件上的孔时，刷新或导出会拦截缺少新坐标的旧图。

修订发布用例在 NX 中为已有装配图添加原生检验注释，随后发布 A 版。发布在暂存图纸上填写原标题栏的版本行，并更新平台管理的可编辑 NX 表格。旧版图纸中由平台生成的更改记录注释会迁移到该表格。重新打开归档，核对检验注释身份、关联尺寸、明细表、序号和四列修订内容，复核工作图纸及配套 PDF 的 SHA-256，并打开归档 PDF 检查修订表文字及位置。可用 `uv run pytest -q tests\test_nx.py -k native_nx_revision_preserves_manual_note` 单独运行此用例。

在 NX 中打开装配总图，检查明细表是否可编辑，序号引线是否指向正确的可见轮廓。查看导出的 PDF，核对第一角视图位置、尺寸界线、孔注释、中文技术要求、发布记录、明细表布局及序号可读性。当前实现要求明细表行对应装配中的直接成员，序号标注在主正投影视图。序号编号来自出图计划，改号后需按规格重建图纸以同步明细表和序号。

当前 NX 交付包把模型、装配和图纸的 `.prt` 放在同一目录。NX 工作器只从该目录加载引用。手动打开移走的归档时，在 NX 装配加载选项中使用归档目录。装配偏移通过 `cad_set_parameters` 重建规格和刚性组。

### Siemens Solid Edge

启用 `workers` 中的 `solidedge` 项，`version` 填实际 `Application.Version` 的首段。可在 PowerShell 中通过 `(New-Object -ComObject SolidEdge.Application).Version` 查看构建号。`part_template` 可指向空白且保留 XY 和 XZ 原点基准面的 `.par` 文件，`draft_template` 可指定带公制制图样式的空白 `.dft`，`assembly_template` 可指定空白 `.asm`。留空采用 Solid Edge 对应的默认模板。

```powershell
uv run cadmcp doctor --node-config D:\cadmcp\node.yaml
uv run python scripts\win\accept_commercial.py --node-config D:\cadmcp\node.yaml --target solidedge --workspace D:\cadmcp\workspaces --output D:\cadmcp\acceptance\edge-a
```

统一验收脚本通过 MCP 生成安装板、两个同图号的垫块实例、空心阶梯轴和四张原生图纸。装配先检测两处实体穿入，再恢复贴合位置确认无穿入。发布 A 版后，脚本在工作文件中通过 MCP 把板厚改至 16 mm、孔径改至 8 mm、左孔 X 从 −25 mm 改至 −20 mm，空心轴改至全长 87 mm 和 Φ12H7。回读核对两个圆柱孔壁的实际位置与贯穿范围，并确认原有左孔坐标尺寸从 15 mm 更新至 20 mm。脚本还核对装配总高由 18 mm 更新至 22 mm，B-B 剖视、原有关联尺寸、明细表和气泡引线保留，轴孔上偏差改为 +0.018 mm。

`cad_inspect_existing` 列出圆通孔的 `CADMCP_HoleX_<孔组>_<序号>` 与 `CADMCP_HoleY_<孔组>_<序号>`。这些 MCP 控制量以 mm 表示模型坐标，关联有序孔特征已有的草图点。`cad_edit_existing` 修改这些点后重算实体，冷读确认孔壁与新孔位一致再替换工作文件。孔破边或相交时拒绝编辑。`cad_move_plate_holes` 在已有逐孔关联的 DFT 上更新坐标尺寸，保留视图、手工备注和更改记录。新生成或完成改版的图纸会记录共用坐标关联的全部孔。经 `cad_edit_existing` 单独移动孔后，刷新或导出会拒绝已失效的共用坐标。早期只保存标称数值的 DFT 可从登记规格重新出图以获得逐孔关联。[Siemens 孔心编辑接口](https://support.industrysoftware.automation.siemens.com/trainings/se/106/api/SolidEdgePart~Hole2d~SetCenterPoint.html)

证据目录保存 `acceptance.json`、A 版原生文件、明细 CSV、四张 PDF 和两份 STEP。`native-edit/` 保存改版后的三张 PDF 和两份 STEP。报告记录 A 版和修改后的原生文件校验和。自动步骤通过后，在 Solid Edge 和 PDF 查看器中复核原生特征编辑、剖切方向、剖面线、孔腔留白、尺寸引线和打印布局。

单独运行适配器实机用例时，使用以下命令。

```powershell
$env:CADMCP_SOLIDEDGE_TEST_CONFIG = 'D:\cadmcp\node.yaml'
uv run pytest -q tests\test_solidedge.py -k native_solidedge
```

用例生成带两个圆通孔的偏心矩形板。先用规格改参把板厚从 8 mm 改至 12 mm，再用 MCP 原生编辑接口把拉伸深度改至 16 mm、整组孔径改至 8 mm、左孔从 (−25, 5) 移至 (0, −6) mm。每次冷打开后都核对 80 × 50 mm 轮廓、两个孔中心、实体体积和贯穿深度。可在 Solid Edge 中确认 Pathfinder 的有序拉伸和孔特征可编辑，并回导 STEP 核对孔位及内径。

轴套用例生成三段直肩外形与 Φ12 同轴通孔，确认 Pathfinder 中可编辑的有序完整回转及其轴向轮廓。第一段长度通过规格由 22 mm 改为 25 mm。随后通过 MCP 把 `CADMCP_ShaftL1` 改为 29 mm、`CADMCP_ShaftD2` 改为 28 mm、`CADMCP_BoreD1` 改为 13 mm。冷读应保留三段轮廓控制并测得 Φ28 × 59 mm 的连续外圆及 Φ13 × 59 mm 通孔，查看实际圆柱面轴线与体积。旋转安装的上层装配应同步刷新，STEP 可回导核对全长、内外径及通孔。[原生回转](https://support.industrysoftware.automation.siemens.com/trainings/se/106/api/SolidEdgePart~Models~AddRevolvedProtrusion.html) · [回转轮廓编辑](https://support.industrysoftware.automation.siemens.com/trainings/se/106/api/SolidEdgePart~RevolvedProtrusion~Profile.html)

轴套出图用例以 Φ9H7 通孔生成关联 `.dft`，检查轴线水平、剖切面过轴线、两条孔壁贯穿全长，以及关联的轴段长度、外径、内径和括号参考尺寸。A 版全长为 55 mm，内径上偏差为 +0.015 mm。搬移发布包后重新打开图纸。编辑工作副本使全长变为 59 mm、内径变为 Φ12 时，确认图纸完整纵剖保留，H7 上偏差更新为 +0.018 mm。偏差用尺寸文字后缀显示。打开工作副本和 A 版 PDF 检查剖面线、尺寸引出点及文字位置。当前轴类图按全长绘制，轴段链式尺寸要求可见轴肩。[剖切轮廓](https://support.industrysoftware.automation.siemens.com/trainings/se/107/api/SolidEdgeDraft~BrokenOutSectionProfile.html) · [原生关联尺寸](https://support.industrysoftware.automation.siemens.com/trainings/se/106/api/SolidEdgeFrameworkSupport~Dimensions~AddDistanceBetweenObjects.html)

关联出图用例生成主视、俯视和轴测图。自动检查板厚、两组孔坐标尺寸及 `2×Φ7 通` 的关联性，规格改参更新到 12 mm 后发布 A 版并导出 PDF。发布时先在搬移的目录回读 `.dft`，确认图纸实际打开包内 `.par`。工作副本改为 16 mm 及 `2×Φ8 通`，左孔沿 X 移动 5 mm，原坐标尺寸应从 11 mm 更新至 16 mm。用例复核图纸引用和 A 版归档。实机打开 PDF，复核第一角投影、坐标零位、尺寸与圆孔引线的附着位置、标题栏和打印比例。

修订发布用例在 A4 装配图内先加检验注释和一个自定义表格，再发布 A 版。程序更新暂存图纸的原标题栏和可编辑修订表，冷读核对四列修订值、表格位置、图纸引用、明细表和气泡。程序也核对工作图纸、规格及配套 PDF 的 SHA-256。随包已有配套 PDF 时，从归档图纸重新导出。可用 `uv run pytest -q tests\test_solidedge.py -k native_solidedge_revision_preserves_manual_note` 单独运行该用例。实机打开发布的 `.dft` 和 PDF，核对竖向 A4 的修订表在标题栏下方，文字清晰且未被截断。[Solid Edge 原生表格接口](https://support.industrysoftware.automation.siemens.com/trainings/se/107/api/SolidEdgeDraft~Table_members.html)

装配用例生成安装板和两块同图号垫块的子装配。总装将子装配绕 Z 轴旋转 90° 并放置于 (40, 10, 3) mm，再插入一个独立实例。核对子装配阵列节距 25 mm、两级装配的实例变换和已求解的固定约束。偏移从 −6 mm 改到 −8 mm 时，总装高度由 14 mm 变为 16 mm。发布后重新打开原包和搬移副本，确认两级装配的实际文件引用。导出的总装 STEP 可回导核对实体位置。编辑工作副本中的安装板厚度至 16 mm 后，两级装配应刷新，总装高度应变为 24 mm。最后核对 A 版校验和。

装配出图用例按默认规格为两级装配分别生成关联 `.dft`。冷读应验证总装主视、俯视、左视与轴测视图，三个总体尺寸为 62 × 80 × 14 mm，随后高度更新为 16 mm、24 mm。明细表应保持顶层层级，总装包含一个子装配和一个垫块，子装配包含一块安装板和两个同图号垫块。确认两个同图号垫块在明细表中合并成一行，气泡指向其中的指定实例。总装中指向子装配的气泡应显示子装配序号，其引线附着在子装配内的实际投影边。检查可编辑的原生明细表、气泡序号和尺寸界线两端的几何引用，并打开工作副本与 A 版 PDF 核对表格和引线布局。在搬移的发布包内打开图纸时，总装及其下各级模型应从包内加载。原生 API 参考见 [装配视图](https://support.industrysoftware.automation.siemens.com/trainings/se/106/api/SolidEdgeDraft~DrawingViews~AddAssemblyView.html)、[明细表](https://support.industrysoftware.automation.siemens.com/trainings/se/107/api/SolidEdgeDraft~PartsLists~Add.html) 和 [气泡引线](https://support.industrysoftware.automation.siemens.com/trainings/se/107/api/SolidEdgeFrameworkSupport~Balloon~GetTerminator.html)。

装配全剖用例设置 `sections` 为 `[{"kind":"full","view":"front","at":["SectionY"],"label":"B"}]`，将总装 `SectionY` 从 8 mm 改为 10 mm。冷打开 `.dft` 时核对俯视图上的 B 剖切线和派生的 B-B 主视剖图，确认各剖面区域的原生边界和交替剖面线角度，以及总体尺寸关联到未剖投影视图。发布 A 版并搬移包后再回读。工作副本中的安装板增厚时，总高应从 14 mm 变为 22 mm，剖切线位置应保持在 Y = 10 mm。以 Solid Edge 和 PDF 分别目视核对剖切方向、剖面线和标签。[原生剖视创建](https://support.industrysoftware.automation.siemens.com/trainings/se/107/api/SolidEdgeDraft~CuttingPlane~CreateView.html) · [剖切线位置回读](https://support.industrysoftware.automation.siemens.com/trainings/se/107/api/SolidEdgeDraft~CuttingPlane~GetFoldLineWithViewDirection.html)

实体干涉用例把 3 × 3 mm 定位块插入旋转子装配的 Φ7 通孔，并将另一块定位块放到板的上表面。`cad_check_interference` 应检查四个实体实例，确认穿入数为 0。移动外侧探块进入板材后应只报告 `probe` 与 `seat/plate`。原生编辑把板厚从 8 mm 增至 10 mm 后，原先只贴面的 `contact` 应成为第二处穿入。每次测量核对 `.par` 和 `.asm` 文件内容保持原样。CAD 返回的疑似接触或低于判定公差的交集进入 `unconfirmed_interferences`，目录标准件的包络占位进入 `placeholder_instances`。测量从磁盘打开当前模型，Solid Edge 中已打开的同包模型需先关闭。[实体干涉 API](https://support.industrysoftware.automation.siemens.com/trainings/se/107/api/SolidEdgeAssembly~AssemblyDocument~CheckInterference.html) · [嵌套实例路径 API](https://support.industrysoftware.automation.siemens.com/trainings/se/106/api/SolidEdgeFramework~Reference~GetOccurrencesInPath.html)

### CATIA V5

在节点配置中启用 `catia-v5`。用 PowerShell 查看系统注册的 CATIA V5 版本。`version` 填 `Release` 的数字，例如 `"34"`。

```powershell
$catia = New-Object -ComObject CATIA.Application
$catia.SystemConfiguration | Select-Object Version, Release, ServicePack
$env:CADMCP_CATIA_TEST_CONFIG = 'D:\cadmcp\node.yaml'
uv run cadmcp doctor --node-config $env:CADMCP_CATIA_TEST_CONFIG
uv run pytest -q tests\test_catia.py -k licensed
```

测试生成 80 × 50 × 8 mm 安装板，使用规格把板厚改为 12 mm，左孔 X 坐标改为 −20 mm。发布 A 版后，从归档冷打开 `.CATPart` 核对孔位和体积。通过 `cad_change_begin(sources=[A版零件])` 建立工作副本，再用 `cad_inspect_existing` 查看可改尺寸。`cad_edit_existing` 用 `set_dimension` 把 `CADMCP_Plate.Thickness` 改为 16 mm，把 `CADMCP_Hole_0001.X` 改为 −11 mm，把 `CADMCP_Hole_0001.Diameter` 改为 8.5 mm。保存并重开后复测孔位、孔径和实体体积，再发布 B 版。A 版 STEP 回导体积须与 A 版零件相符，原归档须保持逐字节一致。将 `--basetemp` 指向一个新的空目录，可保留实机样件给 CATIA 图窗复核。

制图用例生成 A4 第一角 `.CATDrawing` 审阅图，检查主视图、派生正投影和轴测图的模型链接，并渲染 PDF 核对纸幅和逐视图印刷内容。图纸从 Sketcher、Pad 和 Part Design Hole 取得总体尺寸、孔径和板边到孔中心的距离。冷打开后核对长、宽、厚为 80、50、8 mm，两处孔径为 7 和 9 mm。俯视图的左、右孔 X 距离应为 15、57 mm，Y 距离应为 30、17 mm。目视检查通孔引线所指的圆，以及孔位标注的两条尺寸界线是否落在板边基准和对应孔中心。[CATIA 原生尺寸生成](https://catiadesign.org/_doc/V5Automation/generated/interfaces/DraftingInterfaces/interface_DrawingSheet_26492.htm) · [CATIA 以板边约束孔位](https://catia-v5-help.anarkia333data.center/online/cfyugprt_C2/cfyugprthole2.htm) · [CATIA 尺寸界线接口](https://catiadesign.org/_doc/V5Automation/generated/interfaces/DraftingInterfaces/interface_DrawingDimExtLine_33307.htm)

在主视图写入原生检验备注。通过 `cad_edit_existing` 在一次操作中将 `CADMCP_Profile.Length` 和 `CADMCP_Profile.Width` 改为 96 mm 和 32 mm，将 Pad 厚度改为 16 mm，并将左孔移动到 (45, 0) mm，改为 8.5 mm。重开零件后核对左下板角仍为 (−40, −25) mm。重开原图后核对总体尺寸变为 96、32、16 mm，移动孔的 X 和 Y 基准距离变为 85 mm 和 25 mm。右孔、原备注及模型引用保留。若缺少生成尺寸，在 CATIA 的 `Tools → Options → Mechanical Design → Drafting → Generation` 核对 `Sketcher constraints` 和 `3D constraints` 的尺寸生成筛选设置。 [CATIA 草图约束类型](https://catiadesign.org/_doc/V5Automation/generated/interfaces/MecModInterfaces/enum_CatConstraintType_27587.htm) · [CATIA Drafting 生成设置](https://catiahelp.azurewebsites.net/English/GdrUserMap/gdr-t-DimensionGeneration-GeneratedDimensionsFilter.htm)

图纸和零件须放在同一工作目录。冷读和导出前关闭这两个文件，并在 CATIA 的 `Tools → Options → General → General` 保持默认启用的 `Load referenced documents`，让 CATIA 从磁盘解析原生引用。在 `Tools → Options → General → Document` 启用 `Folder of the pointing document` 与 `Folder of the link`，把包含图纸的目录排在链接目录之前，使刷新和发布副本优先读取同目录模型。[CATIA 图纸引用加载](https://catia-v5-help.anarkia333data.center/online/draug_C2/draugbt0102.htm) · [CATIA 引用搜索顺序](https://catia-v5-help.anarkia333data.center/online/bascugen_C2/bascudocument0000.htm)

矩形板图发布用例检查 `X0 Y0` 引线是否指向俯视图左下板角。通过 `cad_change_commit(revision="A")` 后，核对归档 `.CATDrawing` 同包引用、版本标题和原生可编辑修订表，以及随附 PDF。将归档目录搬到另一位置，保留原工作目录，重新打开并核对引用仍在搬移目录。发布前的工作图应逐字节保持原样。通过 `base_revision` 继续改版时，工作副本成功刷新后显示审阅状态，B 版记录保留 A 版历史。CATIA 文件的原生作者版本目前读为未知，按节点已有的 `allow_upgrade_save` 策略决定能否从归档继续写入。[CATIA 引线接口](https://catiadesign.org/_doc/V5Automation/generated/interfaces/DraftingInterfaces/interface_DrawingLeaders_29071.htm) · [CATIA 原生编辑表格](https://catiadesign.org/_doc/V5Automation/online/CAAScdDriUseCases/CAADriDrawingTable.htm)

装配用例生成含旋转子装配阵列的 `.CATProduct`，核对三个实体实例的引用、空间固定约束和位姿。修改子装配中的零件厚度后，原位更新子装配和顶层装配。发布后另复制整个归档目录，确认 CATIA 在工作包仍存在的情况下也使用搬移后的组件。归档 STEP 回导后测量体积，并检查所有归档原生文件保持逐字节一致。测试节点的 `Tools → Options → General → Document` 中将 `Folder of the pointing document` 设在 `Folder of the link` 之前，并启用两者。发布暂存包须能冷打开并解析到包内组件。[CATIA 引用搜索顺序](https://catia-v5-help.anarkia333data.center/online/bascugen_C2/bascudocument0000.htm) · [CATIA 装配位姿接口](https://catiadesign.org/_doc/V5Automation/generated/interfaces/InfInterfaces/interface_Position_14902.htm)

干涉用例需要 DMU Space Analysis 许可。通过 `cad_check_interference` 检查两个孔座和两个试探块。第一个试探块位于第二个孔座的通孔内，另一个试探块与第一个孔座的上表面接触。初次结果应只有接触。将第一个试探块沿 X 移动 10 mm 进入板材后，应报告 `probe` 与 `seat#2/drilled` 的穿入，并保持接触记录。该检查在内存中的独立分析装配运行，核对原始 CATPart 和 CATProduct 保持逐字节一致。`method=catia_dmu_clash` 和 `precision=tessellated` 表明结果使用 CATIA 的当前 3D 三角化精度。CATIA 标为穿入但深度为零的冲突列入 `unconfirmed_interferences`。[CATIA DMU Clash 接口](https://catiadesign.org/_doc/V5Automation/online/CAAScdDmuUseCases/CAASpaClashFiltering.htm) · [CATIA 三角化精度说明](https://catia-v5-help.anarkia333data.center/online/spaug_C2/spaugcu0000.htm)

装配审阅图用例生成 A3 第一角 `.CATDrawing` 与 PDF。冷打开图纸，核对主视图、派生投影及轴测图均指向工作目录内的装配。表头位于原生 `DrawingTable` 底部，直接组件中子装配 `FS-1` 数量为 2，垫板 `BS-1` 数量为 1。主视图两个可编辑的圆圈序号应与各自表格行一致，`FS-1` 的引线应指向前方可见的 `seat#1` 实例。修改表格内容再通过 `cad_edit_existing` 改零件厚度，应逐级刷新装配及审阅图，保留手工编辑的单元格和序号位置，并随可见边移动引线落点。通过 `cad_set_parameters` 将阵列数量从 2 改为 3 后，复核明细表数量和对应序号。测试渲染 PDF 并核对视图和表格线。实机目视复核视图、表格位置、引线、汉字和数量。 [CATIA 原生表格示例](https://catiadesign.org/_doc/V5Automation/online/CAAScdDriUseCases/CAADriDrawingTableSource.htm) · [CATIA 原生文字参数接口](https://catiadesign.org/_doc/V5Automation/generated/interfaces/DraftingInterfaces/interface_DrawingText_25520.htm)

审阅图有 `REVIEW ONLY` 标记。孔径可唯一对应到同组通孔时，生成带数量的原生直径尺寸。共享孔位尺寸会回读整组的板边距离，圆周均布孔还会检查中心位置。若共享尺寸失配，刷新保留上一版图纸并阻止 PDF 导出。旧版草图圆孔及无板边约束的 Hole 可继续改版，按规格重建可创建板边定位约束。规则 `D005` 报告缺少的标注，包括仰视图镜像 X 基准的距离及装配总体尺寸。遮挡或缺少可用引线路径时，装配图的 `D012` 报告对应序号。装配图目前限于审阅。CATIA V5 装配保留规格计算出的刚性位姿，使用空间固定约束，尺寸改动时通过规格重建定位。精确 B-rep 干涉检测和原生材料赋值仍待实现。[CATIA 固定约束接口](https://catiadesign.org/_doc/V5Automation/generated/interfaces/MecModInterfaces/enum_CatConstraintRefType_32851.htm)

## 2. SolidWorks 探针（最关键，约 5–10 分钟）


1. 关闭所有 SolidWorks 窗口（脚本会自己启动 SolidWorks 2024）。
2. 运行：

```powershell
uv run python scripts\win\probe_sw.py --version 2024 --node-config D:\cadmcp\node.yaml
```

脚本分 4 步，每步打印 ✅/❌：

| 步骤 | 验证什么 | 失败时说明 |
|------|---------|-----------|
| 1 | 用 `SldWorks.Application.32` 连到 SW 2024 并核对版本号 | COM 注册问题 |
| 2 | 从注册表加载 SW 常量类型库 | pywin32 / 类型库问题 |
| 3 | 新建零件，读取基准面名称、模型视图名称（中文版名字不同） | 模板/语言问题 |
| 4 | **端到端**：按 spec 建底板和气缸安装板 → 规则检查 → 自动出工程图并导出 PDF | 看下方说明 |

3. 第 4 步是重点。不管成功失败，都到 `D:\cadmcp\workspaces\c-<时间>\work\` 里查看：
   - `*.oplog.json`：每个 CAD 操作的执行记录（哪一步、耗时、错误）
   - `*.SLDPRT`：打开检查特征树（应有 SK_Base / Base / Fix / Post 等命名特征）、孔位、质量
   - `*.SLDDRW` / `*.PDF`：工程图

4. **人工核对清单**（请拍照或截图）：

| # | 检查项 | 期望 |
|---|-------|------|
| 1 | 底板外形 300×200×15，四角 R5 | 正确 |
| 2 | 4×沉孔（M8 内六角）距边 20；2×M8 螺纹孔孔距 160 | 孔位正确、沉孔方向朝上表面 |
| 3 | 质量：SW「评估-质量属性」 vs 报告中的估算 6.996 kg | 偏差 < 3%（材料映射正确时） |
| 4 | 工程图视图方向 | 板面视图（俯视）显示 300×200 板面；主视图显示厚度 |
| 5 | 自动坐标尺寸 | 孔位从左下角起标注，数值与模型一致 |
| 6 | 孔标注注释 | 有"4×Φ9 通 ⌴Φ15↧9""2×M8-6H 通"等文字 |
| 7 | 技术要求 / 标题栏 | 文字齐全；标题栏是否显示图号、材料（取决于模板是否链接属性） |

> 标准件/外购件（型材、气缸、螺钉）若 `library_root` 下没有对应的 `.SLDPRT`，平台会自动生成**包络块占位零件**并给出 A002 警告，
> 装配仍能建出来；把带 CS_ 基准的真实模型放入 `library_root` 后重建即可替换。

> 已知会降级为"警告"的步骤（不影响主体几何）：草图尺寸参数化链接、装饰螺纹线、倒角、命名基准面/轴、非坐标视图的总体尺寸。
> 这些需要根据本次实测结果补齐。

## 3. 用公司真实零件做对照（强烈建议）

挑 1–2 块**已经出过图的真实板件**（10 个孔以内），让平台重画一遍，与工程师原图对比：

```powershell
# 在 Claude Code 中（第 5 步配置好后）直接描述零件，或把原图尺寸告诉它
```

记录：尺寸是否全对、图面是否可直接用于加工、工程师还需要改哪些地方、改图用了多少分钟。
**这一步的结论决定"替代画图"能否成立。**

### 3b. 修改一个现有零件（约 10 分钟）

复制一个**不重要的**旧零件及其工程图到 `D:\designs\test\`（确保在 policy 的 `read_allow` 中），在 Claude Code 中说：
"打开 D:\designs\test 里的 XX 零件，把板厚改成 12，更新图纸"。平台会：
`cad_change_begin(sources=[目录])` → `cad_inspect_existing` → `cad_edit_existing` → `cad_change_commit`。

在 SolidWorks 和 Creo 中各改一组尺寸、变量和属性。核对 `saved_edit_verification` 中每项请求值、重开文件的实际值和原生文件 SHA-256。SolidWorks 应重开原来编辑的配置，并核对联动属性的原始表达式。Creo 应读到新 `.prt.N` 迭代。注入保存后仍读取旧值的故障，确认修改回滚、依赖图纸保持原样。 [SolidWorks OpenDoc6 接口](https://help.solidworks.com/2025/english/api/sldworksapi/SolidWorks.Interop.sldworks~SolidWorks.Interop.sldworks.ISldWorks~OpenDoc6.html) · [SolidWorks 属性读回接口](https://help.solidworks.com/2018/english/api/sldworksapi/solidworks.interop.sldworks~solidworks.interop.sldworks.icustompropertymanager~get6.html)

连续对同一模型修改两个不同控制值，检查前一次结果仍出现在发布清单的 `verified_native_edits`。再先改总装的驱动尺寸，随后改它引用的零件，加测装配刷新误改原控制值时的回滚。发布前手工覆盖已验证的工作文件，或在 Creo 中保存更新的迭代，确认发布被拒绝。恢复工作文件后发布，核对记录中的 `work_sha256` 和归档文件 SHA-256。用 `base_revision` 续版，再测一次文件被覆盖时的拦截。

用两个分别引用不同子目录同名零件的装配验证导入。检查 `bound_references` 的计数，再通过 `cad_open_existing(native_readback=true)` 逐个核对实际加载的工作副本。SolidWorks 会按文件名复用已打开的模型，每次核对后先关闭该装配及其零件。另选一份未导入的库件核对外部引用，回写前后分别比对未修改文件的校验和。

在 `policy.read_allow` 内准备一个外部库子装配和它引用的零件。本项目的图纸和总装保留对库文件原路径的引用。发布后，检查 `change_report.json` 的 `external_native_references` 与 `external_native_sha256` 中是否同时记录子装配和零件。关闭 CAD 会话中的库文件，从归档重导出图纸并以 `base_revision` 恢复。再替换同路径的库零件，核对重导出、恢复和回写均因 SHA-256 不符而停止。另测一次在出图后、发布前替换库件，确认无法发布此前生成的 PDF。

在外部子装配仍引用原零件时开始改版。在装配干涉复核与出图之间修改共享零件内容。Creo 另测一次在相同阶段切换到另一搜索目录下同名、内容相同的零件。改版应回滚，工作区原生文件和原 PDF 的 SHA-256 应保持原值。恢复库文件或搜索路径后重试，检查 `pdf_external_sha256` 同时记录实际使用的外部子装配和零件。

记录：inspect 读到的尺寸名是否完整（中文版特征名如"凸台-拉伸1"）、改后质量是否变化、工程图是否自动更新、
有无悬空尺寸。需要回写时先在 policy 加 `writeback_allow`，再 `cad_change_writeback(confirm=true)`；
装配和工程图中的绝对引用会先在暂存副本重绑定并核对，原文件会先备份到发布目录 `_writeback_backup`。
再试一次"只复制单个零件"：另一个文件夹里放一个引用该零件的装配，确认 inspect 的 `used_by_outside` 能找到它、
修改后它被更新，回写后在 SW 中打开原位置的装配，**检查它引用的是原位置的新零件而不是工作区路径**
（`ReplaceReferencedDocument` 重定向是否生效）。
共用件被很多文件引用时（上限默认 10000），每个引用文件都要在 SW 中打开、重建、保存一次：
请记录单个文件的刷新耗时（见 `*.refresh.oplog.json` 中的 ms），用于估算大批量修改的时间。发回 `*.inspect.oplog.json`、`*.edit.oplog.json`、`*.refresh.oplog.json`。

#### SolidWorks 和 Creo 的通孔标注验收

在毫米工程图中用普通文字 `Φ7 通` 加引线，指向直径 7 mm 的圆通孔边。Creo 节点需加载 `drw.annotations` 返回 `note_details` 和 `drawing_units` 的 Toolkit。通过 `cad_edit_existing` 把孔径改到 8 mm，保留标注文字和引线。确认返回的 `E011` 同时报出标称 7 mm 和圆边实测 8 mm，`edits_ok` 为 `false`，工程图和既有 PDF 的校验和保持原值，`cad_change_commit` 返回发布门禁错误。

回滚后重试一项不改变孔径的模型尺寸修改。SolidWorks 和 Creo 会在依赖链通过检查后从已保存的各张图纸导出 PDF，路径列在 `refreshed[].exports`。模拟其中一张图纸的 PDF 导出中断，确认模型、图纸和已有 PDF 一起恢复到修改前的检查点。

#### SolidWorks 和 Creo 的已有装配干涉验收

导入已有零件、装配和工程图。在装配内令试块刚好贴住板面，再用 `cad_edit_existing` 增加板厚。实测应出现正体积干涉，编辑被拒绝，原生文件和已有 PDF 的 SHA-256 保持原值。用仍有间隙的尺寸重试，应先通过所有受影响装配的实体检查，再更新图纸和 PDF。`assembly_verification` 应记录改版前后的装配文件及实际加载的组件、SHA-256 和干涉体积。对装配自身的驱动尺寸重试同一场景，并检查上级装配。若 Creo 未配置 Toolkit，则检查返回的 `E020` 提示。

#### 矩形通孔板改版与重出图

在 `cad_get_capabilities` 返回 `revise_plate_holes=partial` 的商业 CAD 节点上运行。验收件为 80 × 50 × 8 mm 的居中安装板，`Mount` 孔组含两个直径 7 mm 的通孔，中心分别为 (−25, 0) 和 (25, 0) mm。

1. 在新会话中生成板、关联装配及各自的工程图。发布 A 版，并记录已归档原生文件的 SHA-256。
2. 为同一项目调用 `cad_change_begin(base_revision="A")` 开启 B 版会话。核对恢复的模型列表及工作区引用，再用 `cad_move_plate_holes` 提交 `moves=[{"group":"Mount","index":2,"y":5}]`。先用 `dry_run=true` 检查预计重建的文件，再执行改版。
3. 保存并关闭模型后用 `cad_open_existing(native_readback=true)` 回读。检查原生孔特征仍可编辑，孔中心分别为 (−25, 0) 和 (25, 5) mm，孔径仍为 7 mm。确认图纸从板边标注的 Y 坐标为 25 和 30 mm，均关联原生几何。装配引用和装配图引用应指向当前文件。
4. 发布 B 版。保存原生回读记录、B 版工程图 PDF 和安装板 STEP，核对 A 版文件校验和及 B 版报告中的 `base_revision`。再预检一个将孔移出板边的坐标，确认工具拒绝提交。

SolidWorks 节点用 `holes_via: cut`。受控的单页坐标标注图沿用原生坐标基准，补齐或合并坐标尺寸。测试从带加粗检验备注及原生更改表的 A 版续改，把第二个孔移到 (−5, 5) mm，核对视图、备注、更改表及冷读的关联尺寸，再导出 B 版 PDF 和 STEP。验收覆盖已登记和未登记坐标组的 A 版。未登记的单页逐孔坐标图需先从原生视图、板边基准、孔边关联和标注值确认唯一匹配，遇到缺失或歧义会停止改版。

同一组验收也覆盖单页、单视图定位的普通通孔表。原生可编辑通用表只更新 X/Y 单元格，图上孔号沿用原孔的标识。第二个孔移到 (−30, 12) mm 后，孔号 A2 保持不变，冷读孔表应返回 (10, 37) mm。从归档 B 版再开会话时，登记的工程图方案也应保留这一对应关系。未登记的孔表需先匹配表头、孔号、表格坐标和图上孔号位置。检测到母件孔位、孔径或板边坐标基准已经变化时，平台会阻止刷新或导出旧表。

等距三孔排在同一张图纸上拆分和恢复节距标注。A 版的孔距为 25 mm，两端跨度为 50 mm。把中孔移到 (−5, 5) mm 后，B 版删除 `2×25` 节距尺寸，并补齐关联坐标。从 B 版续改把中孔移回后，回读可编辑的 50 mm 首末孔尺寸和 `2×25` 注记。两种变更均保留原视图和检验备注。

A2 图纸上的等距 16 孔排在第二个孔移到 (−130, 8) mm 后，由节距和坐标尺寸切换成可编辑孔表。核对原视图、检验备注、原孔径尺寸和更改表，确认原图仅移除了被替代的定位尺寸。保存后重开，核对 A2 孔的表格坐标为 (50, 33) mm，孔表位于原图可用区域。从归档 B 版再开会话时，回读孔表位置和 16 个孔号。原图没有足够空间时会回滚改版。

```powershell
$env:CADMCP_SOLIDWORKS_TEST_CONFIG = 'D:\cadmcp\node.yaml'
uv run pytest -q tests/test_commercial_acceptance.py -k solidworks_registered_plate_reissue
```

NX 的授权实机测试从含检验备注的 A 版原图续改，核对原备注的原生 ID、位置和文本，再读取 25 mm 和 30 mm 的关联标注并导出 B 版 PDF。

```powershell
$env:CADMCP_NX_TEST_CONFIG = 'D:\cadmcp\node.yaml'
uv run pytest -q tests/test_nx.py -k native_nx_plate_hole_revision_preserves_manual_note
```

Solid Edge 的授权实机测试核对 A 版原图的检验备注、视图和更改记录，在同一工作图中补出 30 mm 关联坐标，经冷读确认后发布 B 版 PDF。

```powershell
$env:CADMCP_SOLIDEDGE_TEST_CONFIG = 'D:\cadmcp\node.yaml'
uv run pytest -q tests/test_solidedge.py -k native_solidedge_plate_revision_preserves_manual_note
```

Inventor 的授权实机测试从 A 版单页 IDW 续改，核对原坐标基准、视图位置、检验备注和更改表，随后读取 25 mm 和 30 mm 的关联标注并导出 B 版 PDF。新生成或完成改版的 IDW 会记录共用坐标关联的全部孔。用 `cad_edit_existing` 单独移动孔导致共用坐标失效时，图纸刷新和 PDF 导出会被拦截。[Inventor 原生坐标基准](https://help.autodesk.com/cloudhelp/2026/ENU/Inventor-API/files/OriginIndicator.htm)

```powershell
$env:CADMCP_INVENTOR_TEST_CONFIG = 'D:\cadmcp\node.yaml'
uv run pytest -q tests/test_inventor.py -k native_inventor_plate_revision_preserves_manual_note
```

## 4. Creo 探针（约 5 分钟）

1. 启动 Creo 10，启动 CREOSON（CreosonSetup → Start，默认端口 9056）。
2. 准备一个真实零件文件（脚本会复制到临时目录，不改原文件）：

```powershell
uv run python scripts\win\probe_creo.py --version 10.0 --model D:\designs\sample\plate.prt
```

验证：连接、打开、参数读写、尺寸列表、再生、质量属性、保存、导出 STEP。报告：`probe_report_creo.json`。

> Creo 从零建模依赖"起始件 + UDF 库"或 TOOLKIT 授权（见 DESIGN.md §8.2）。本次只验证 CREOSON 基础能力。
> 请同时确认：**公司是否有 Creo TOOLKIT（Object TOOLKIT C++）授权**。

## 5. 接入 Claude Code / Codex

**Claude Code**：在 `D:\cad-mcp` 目录启动 `claude`，项目里的 `.mcp.json` 会自动提示启用 `cad` 服务器。需要先设置环境变量：

```powershell
setx CADMCP_NODE_CONFIG D:\cadmcp\node.yaml
```

**Codex**：把 `config\codex.example.toml` 的内容追加到 `%USERPROFILE%\.codex\config.toml`，然后 `codex mcp list` 确认。

测试提示词（两个客户端各跑一次）：

```
用 cad MCP，目标选 sw2024。设计一块电机安装板，材料 AL6061-T6，外形 250×150，厚 12，四角 R5。
中心 Φ50H7 止口通孔；止口周围 4×M5 螺纹孔（深10，螺纹深8）均布在 Φ70 圆上，起始角45°；
四角 4×M6 内六角沉孔，孔中心距边 15。图号 MP-001，名称 电机安装板，表面处理 阳极氧化黑，设计人 张工。
完成后检查规则、出图，并提交版本 A。
```

（该提示词已在 Mac 模拟环境由 Claude Code 一次跑通。）

## 6. 需要发回的文件

1. `probe_report_sw.json`、`probe_report_creo.json`
2. `D:\cadmcp\workspaces\c-*\work\` 下的 `*.oplog.json`、`*.PDF`、第 2 步中的截图
3. 第 3 步的对照记录、3b 的修改记录与 oplog
4. SolidWorks 语言版本（中文/英文）、SP 号；Creo 维护版本号（如 10.0.2.0）
5. 公司 GB 图框模板文件（`.drwdot`）、材料库名称——用于下一轮把图纸做成公司标准样式

### 共用件按目录区分（policy.dependents_rules）
在 policy 中把一个测试项目目录设为 `frozen`、另一个设为 `report`，修改它们共同引用的零件：
应返回 E017 拒绝；改用 `save_as` 后原件和两个项目文件均不变（核对文件修改时间）。

### 装配图原生明细表与序号（D011 / D012）
出气缸工位装配图（`examples/cylinder_station.py`），核对：
1. 明细表是 SW 原生 BOM 表，表头在下、序号自下而上；“代号/名称/材料”列来自零件属性 PartNo/Description/Material。
2. 明细表行顺序与平台方案一致（`*_DRW.oplog.json` 中 bom_table 的 rows）；如顺序不对，记录 MoveRow 是否生效、
   SW 是否自动重编序号，以及 `swTableHeader_Bottom` / `swTableItemInsertPosition_Before` 常量名是否存在。
3. 序号关联原生明细表。首选视图无法选中指定实例的几何时，检查同页其他视图中的可见边，按原序号创建圆圈引线。遮挡用例要重开图纸核对序号、引线所属实例和 PDF 中的位置。oplog 的 `bom_balloons` 记录实际放置的序号，`alternate` 记录重新定位的视图和原生引线坐标。全部视图缺少可用几何或空间时，操作报告无法放置的实例。
4. 出图结果 rules 中没有 D011/D012；有的话把 oplog 和 PDF 一起发回。

### 悬空标注定位

用 `cad_open_existing(path, native_readback=true)` 只读打开 SolidWorks 工程图。悬空记录的 `dangling_annotations` 包含图页、视图、原生标注名、可见性及纸面毫米坐标。对照 PDF 检查尺寸、引线和裁切。SolidWorks 没有提供有效坐标时，`anchor_on_page` 为 `null`。多页用例复核其他图页的标注后，应回到最初打开的图页。

对含可见且锚点落页内的悬空标注的登记图调用 `cad_verify_drawing`，应收到 `CHECKS_NOT_PASSED` 和可定位的标注明细。隐藏、锚点在页外及锚点未知的记录仍随复核结果返回。

### 焊接件：原生焊缝符号与切割清单（D013 / D014）
建 `examples/weld_base.py` 并出图，核对：
1. 零件特征树“切割清单”下每个文件夹有属性 Description / LENGTH / MATERIAL（oplog 中 cut_list_properties 的 folders 数；
   若报 rows matched 不足，记录切割清单文件夹的类型名与实体名）。
2. 工程图焊缝符号是 SW 原生焊接符号：周围焊有小圆、双面焊两侧都有三角形、尾部 135。
   oplog 中 weld_symbol 返回 native=false 时记录 fallback 原因。常见原因是符号代码不对：在 SW 里手工插一个角焊缝符号，
   用宏读 `WeldSymbol.GetText(True, …)` 得到代码，写到节点配置 `templates.weld_fillet_symbol`。
3. 切割清单表表头在下，长度/数量与预览一致；rules 中没有 D013/D014。

### 剖视图（D015 / D016）
建 `examples/motor_plate.py` 并出图（默认 sections=auto → 主视图阶梯剖 A-A），核对：
1. 俯视图上的剖切折线位置与预览 SVG 一致（oplog 中 section_cut 的 points 为图纸坐标 mm）。
   如果线画到了别处，记录：激活视图后 SketchManager.CreateLine 用的是图纸坐标还是视图坐标。
2. A-A 剖视图位于原主视图位置、投射方向正确（从前向后看）；方向反了记录下来（需加 ChangeDirection 选项）。
3. 阶梯剖转折处没有分界线；沉孔、螺纹孔、盲孔、型腔都剖到；剖面线为 45°。
4. 再试 `sections: [{"kind": "half", "through": ["Pilot"]}]`：SW 能否用 L 形线生成半剖；不行记录报错。

### 局部剖、孔表、引出标注位置（D016 / D017）
1. 局部剖：tests/test_section.py 里的 BAR（压条，单个 M8 螺纹孔）出图，主视图应在螺纹孔处局部剖开。
   核对 oplog 中 broken_out_section：轮廓是否画在视图里（图纸坐标），CreateBreakOutSection 的深度（m）是否剖到孔中心；
   如果 SW 要求轮廓为样条，记录报错（届时改用 CreateSpline2）。
2. 孔表：tests/test_hole_table.py 的 GRID（21 个孔）出图，俯视图应只有孔号（A1…C4）和 X0 Y0 原点，
   右侧技术要求上方有 4 列孔表。核对：表格是否生成、单元格文字是否写入（`_set_cell` 用 PROPERTYPUT 写 Text(row, col)），
   回读不一致会报 D017。表格位置/列宽不对请截图。
3. 引出标注：孔标注、4×R 圆角、型腔标注的文字位置应与预览 SVG 一致（leader_note 的 text_pos）；
   引线目前没有关联到模型边线（P1），记录 SW 中引线的实际样子。

### 精度符号原生化（D019）
用 tests/test_core.py 的 PLATE_PRECISION（基准 A/B、平面度、平行度、位置度、粗糙度）和 SHAFT 出图。

1. SolidWorks 2023 及以上使用 `IGtolFrame` 写入 ISO 公差框格，并回读类型、公差值、直径公差带和基准顺序。SolidWorks 2016 至 2021 使用旧格式框格接口。SolidWorks 2022 将对应公差写为注释并报 D019。回读不符会移除失败框格并报 D024，阻止发布。 [SolidWorks 2023 API 发行说明](https://help.solidworks.com/2023/English/api/sldworksapi/ReleaseNotes-sldworksapi.html) · [框格 XML 字段](https://help.solidworks.com/2024/English/api/sldworksapiprogguide/Overview/Gtol_Frame_XML_Schema.htm)
2. 基准：三角形是否贴在边线上、方框字母是否为 A/B（InsertDatumTag2 + SetLabel）。
   如果没贴上边线（选边 SelectByID2("", "EDGE", x, y) 落空），记录 datum_tag 返回的 attached。
3. 框格：符号是否正确（平面度 ⏥、位置度 ⌖ 等）、位置度前是否有 Φ、基准字母顺序；
   孔的位置度框格应在孔标注文字下方。
4. 表面结构符号：是否为"去除材料"√，值显示为 Ra 3.2；非顶面的符号是否带引线。

下面的实机用例从 A 版归档重新打开原生工程图，并在板厚续改后复核三个框格及其引线状态。

```powershell
uv run pytest -q tests\test_commercial_acceptance.py -k native_solidworks_gtol_survives_publication_and_thickness_edit
```

### 原生修订表与引线附着（D020）

给图纸规格加两到三条 `revisions` 后出图，检查 `revision_table` 的运行日志与回读行数。SolidWorks 用 `ISheet.InsertRevisionTable2` 创建原生修订表，按模板的可见列写入版号、说明、日期和批准人。表的位置使用已完成图纸的视图、备注和图框实测范围。模板无有效列或页面无法容纳修订表时，运行日志记录原因，出图在保存前停止。[SolidWorks 修订表 API](https://help.solidworks.com/2021/English/api/sldworksapi/SolidWorks.Interop.sldworks~SolidWorks.Interop.sldworks.ISheet~InsertRevisionTable2.html)

再从已归档版本继续改参。只读重开工作图，核对已有历史在原生修订表中。直接归档并重开交付图，核对同一张表增加新版本行，并确认图中只有一份修订历史。

1. 修订表回读行数不等于规格时检查 D020。核对页上修订表和备注、视图、标题栏的位置。
2. 引出标注引线：孔标注/圆角/型腔标注应带指向边线的引线，oplog 中 leader_note 返回 `attached`，
   `leaders_attached` 为附着成功数。假设：视图激活后 `SelectByID2("", "EDGE", ax, ay, 0, False, 0, None, 0)`
   用图纸坐标（anchor，m）能选中边线，选中后 InsertNote 自动带引线并附着。若 attached 总是 False，
   说明 EDGE 选择需要视图内坐标或改用 SelectByRay；若文字位置被 SW 吸附偏移，记录偏差。

## 原生轴类尺寸 / 非坐标视图总体尺寸（op_shaft_dimension / op_overall_dimension）

规划层（`detailing.shaft_dim_sheet` / `overall_dim_sheet`）给每个尺寸写 `Dim.extra`：`sheet_pts`（两个被标注点，图纸 mm）、
`sheet_pos`（尺寸线/文字放置点，图纸 mm）、`orient`（h/v）。执行器激活视图 → 在 `sheet_pts` 处两次 `Extension.SelectByID2("", "EDGE", x, y, 0, append, 0, None, 0)`
→ `AddDimension2(x, y, 0)` 放到 `sheet_pos`。失败抛 OpFailed（NON_CRITICAL），成功的 ref 记入 `readback["dim_refs"]`
（不转给 rendered，避免 D005 改按 ref 全量核对；尺寸数量仍由 `dim_count` 回读核对）。

实机核对：
1. 出一张 SHAFT 图，看主视图：各轴段长度链、总长、键槽长/定位、各段直径是否都已标注，位置与 SVG 预览一致；查看 oplog 中 shaft_dimension / overall_dimension 的失败原因。
2. 线性尺寸选边点：轴肩/端面取偏离轴线 0.85r 处的竖直线；键槽端部取轴线高度的圆弧端点。若选不中，检查视图缩放/旋转后图纸坐标是否仍与规划一致（`SelectByID2` 的 x、y 是图纸坐标，单位 m）。
3. API 假设（需确认）：
   - 两条平行边线选中后 `AddDimension2(x, y, 0)` 直接生成两线间距离尺寸（水平/竖直由两线方向决定），返回 IDisplayDimension；不行就改 AddHorizontalDimension2 / AddVerticalDimension2（同为 3 参）。
   - 直径尺寸是"上下两条轮廓线间距"，用 `IDisplayDimension.SetText(swDimensionTextAll, "<MOD-DIAM><DIM>k6")` 覆盖为 Φ+值+公差带（`swDimensionTextAll` 缺失时默认 0；`<MOD-DIAM>`/`<DIM>` 标记需确认）。
     公差带只是文字，未写入 IDimensionTolerance（拟合公差类型枚举写不准）；失败记入 `readback["dim_text_failed"]`，尺寸仍保留。
   - 轴类视图的边线是否能被 `SelectByID2(..., "EDGE", ...)` 按图纸坐标选中，取决于该视图当前精度；选不中时 oplog 会写明坐标。
4. 非坐标视图的总体尺寸（零件/装配的各视图）取左右（或上下）轮廓线的中点；L 形等非矩形轮廓可能选不中，属预期的软失败。

## 轴类移出断面图 / 断面图与展开图尺寸（op_section_view）

规划层新增（CAD 无关，坐标与 SVG 预览一致）：`_shaft_section_dim_sheet`（断面图槽宽、d−t；`extra["section"]` = 断面标签，
`extra["arc_end"] = ("max", None)` 表示第 1 点在圆周上、应量到圆的远端）、`flat_dim_sheet`（展开图总宽/总高，选边点避开折弯线；
折弯说明 `sheet_pos`），以及轴类倒角/挡圈槽引出标注的 `extra["label"]`。

执行器：
- `op_section_view(label, parent, z, center, points)`：主视图上沿 `points` 画竖直剖切线（上下伸出外形 5 mm）→ `Select4` →
  `CreateSectionViewAt5(x, y, 0, "A", opts, None, 0)` → `RemoveAlignment()` → `Position = 规划位置`；登记为 `views["section:A-A"]`。
- 断面图尺寸走 `op_shaft_dimension`（view = `section:A-A`）：槽宽文字覆盖 `<DIM>N9`；d−t 用 `SetArcEndCondition(1, Max)`。
- 展开图总宽/总高走 `op_overall_dimension`（view = `flat_pattern`）；折弯说明 `op_leader_note` 无引线、放到 `text_pos`。

实机核对（TODO(实机核对)）：
1. `swCreateSectionViewAtOptions_e` 中"只显示切面"的成员名：执行器按 `swCreateSectionView_DisplayOnlySurfaceCut` /
   `_DisplaySurfaceCut` / `_PartialSection` 依次查找，查不到用 0（会生成完整剖视而不是断面），oplog 的 `surface_cut_option` 记录实际值。
2. `IView.RemoveAlignment()` 是否存在、设置 `IView.Position` 能否把断面图移到主视图正下方（`moved` 为 false 时断面图仍在默认位置）。
3. 断面图朝向：规划与 SVG 假定键槽朝上（沿轴线从左向右看）。SW 实际断面方向取决于剖切线画线方向与键槽角度；
   若键槽不在上方，尺寸选边点会落空——请截图回传，按实际方向在 compile 中翻转剖切线或给断面加旋转。
4. `IDisplayDimension.SetArcEndCondition(Index, Condition)` 与 `swArcEndCondition_e`（缺省按 Center=1/Min=2/Max=3）；失败记入 `readback["dim_arc_failed"]`。
5. 展开图视图的 u/v 方向是否与规划 `flat_box` 一致（SW 展开图可能旋转 90°）；不一致时总宽/总高选边会失败（软失败）。

## 装饰螺纹 / 命名参考 / 边选择（sw-cosmetic-refs）

以下 API 用法在假 COM 上验证了调用流程与实参个数，未经实机验证，需逐项核对（失败均为 NON_CRITICAL，不影响几何）：

1. **装饰螺纹**：做一个带 `tapped` 孔的零件（`holes_via=cut`），看 oplog 中 `cosmetic_thread` 是否 ok，`readback["cosmetic_threads"]` 应等于孔数；特征树出现 `<孔名>_CT1…`；工程图中螺纹线自动显示。
   - 在孔口圆边选边后，用 7 个参数调用 `InsertCosmeticThread3(Standard, StandardType, Size, Diameter, EndType, Depth, Note)`。自定义标注保留规格公差带。[SolidWorks API 说明](https://help.solidworks.com/2022/English/api/sldworksapi/SOLIDWORKS.Interop.sldworks~SOLIDWORKS.Interop.sldworks.IFeatureManager~InsertCosmeticThread3.html)。
   - 常量 `swCosmeticThreadBlind/ThroughAll/Internal/External` 为猜测名，取不到时用默认 0/1/0/1，需核对。
   - 轴类外螺纹：IR 目前没有螺纹字段，`op_cosmetic_thread(external=True)` 已支持但 compile 未生成。
2. **边选择**：含 `fillet`/`chamfer`（`outer_vertical`/`top_outer`/`bottom_outer`）的 extrude 零件。假设 `GetBodies2(swSolidBody, False)`、`Body2.GetBodyBox()`（xmin,ymin,zmin,xmax,ymax,zmax）、`Face2.Normal`/`GetBox()`/`GetLoops()`、`Loop2.IsOuter()/GetEdges()`、`Edge.GetStartVertex().GetPoint()`、`Edge.Select4(Append, Data)` 均可用；基体沿 +Z 拉伸（顶面 = Z 最大平面）。核对 `readback["selected_edges"]` 的边数（矩形板 outer_vertical=4）。
3. **圆角/倒角**（原为占位，现依赖上面的选边）：假设 `FeatureFillet3(195, R, R, 0×9)`（12 个实参，待核对）和 `InsertFeatureChamfer(4, swChamferEqualDistance, d, 0, d, 0, 0, 0)`（8 个实参，待核对）；核对圆角半径/倒角值与 spec 一致。
4. **命名基准**：`MP_*`（面）→ 默认基准面偏移 `InsertRefPlane(Distance=8, 偏移, 0,0,0,0)`，偏移为 0 时用重合约束 2；负偏移（如底面 Z<0）假设传负距离即反向，需核对位置。`AX_*` → 先对孔壁圆柱面 `SelectByRay` 后 `InsertAxis2(True)`，失败退回两个辅助偏移面求交（辅助面命名 `<名>_aux1/2`）；`PT_*` → 三个辅助偏移面 + `InsertReferencePoint(swRefPointIntersection(默认4), 0, 0, 1)`，失败退回 3D 草图点。核对特征树里名称与 spec 一致，且装配里能被配合引用。

## Creo 修改现有模型（edit.py：inspect / apply_edits / references / refresh）

代码在 `src/cadmcp/adapters/creo/edit.py`，测试在 `tests/test_creo_edit.py`（假 creopyson，函数与参数名已对照 creopyson 0.7.8 源码）。
真实 Creo 行为未验证，请在 Creo 10 + CREOSON 上按下列步骤核对，并把不一致的返回字段发回。

### 步骤
1. 用 `cad_change_begin(sources=[含 .prt/.asm/.drw 的目录])`，对一个零件调用 `cad_inspect_existing`：
   - `dimensions`：名称（d1、d2…）与数值是否对；单位是 inch 的模型值应已换成 mm；角度尺寸 unit 为 deg。
   - `features`：名称/类型/状态；压缩特征 `suppressed=true`。
   - `variables`/`properties`：DOUBLE/INTEGER 参数进 variables，STRING 参数进 properties。
   - `equations`：来自 `file_relations_get`，应是 "d2 = d1*2" 这类行；关系式驱动的尺寸再被改会报 E003。
   - `mass_kg`：对照 Creo 里的质量属性（核对质量单位换算）。
2. `cad_edit_existing` 改一个尺寸 + 压缩一个特征：Creo 中应看到尺寸变化；工作区文件应更新。
3. 故意制造再生失败（如把孔径改到超出板厚）：应返回 `regen.status=errors`，磁盘文件不变，会话中该模型已被 erase。
4. 对装配调 `cad_inspect_existing`：`components` 应是直接子件；`used_by` 应列出引用该零件的 .asm/.drw。
5. 用含两个以上迭代的零件、引用该零件的装配、同时引用零件和装配的工程图执行修改。
   在 `file` 和 `refreshed[].file` 中检查实际保存的迭代号，例如 `.prt.9` → `.prt.10`、`.asm.3` → `.asm.4`、`.drw.5` → `.drw.6`。
   核对 `refreshed` 依次返回装配和工程图，关闭后重新打开最新迭代，确认图纸显示新尺寸，并比对源目录文件的校验和。
6. 回滚到 `rollback_to` 后核对旧迭代仍可打开，新迭代已从工作区移除。再次执行修改，确认可重新保存并检查同样的依赖链。

### 需要实机确认的 creopyson / CREOSON 假设
- `dimension_list_detail` 返回 `name/value/dim_type/dwg_dim`；`dim_type == "angular"` 视为角度（deg）。
  CREOSON 不返回"是否从动"：按名称 `rdN` 判定为参考（从动）尺寸。若公司模板把尺寸改了名，这个判断会失效。
- 尺寸与特征无直接对应：`dimensions[].feature` 恒为 None，`features[].parents` 恒为 []（E004 连带压缩警告因此不会触发）。
- `feature_list` 返回字段按 `name / feat_id|feature_id / feat_type|type / status` 容错读取；状态含 SUPPRESSED、INACTIVE 等视为已压缩。
  调用时带了 `inc_unnamed=True`（否则无名特征不列出）。
- `file_get_length_units` / `file_get_mass_units` 返回的单位字符串（如 "inch"、"mm"、"lbm"、"tonne"）能否被识别；
  不能识别时按 mm / kg 处理并在 `warnings` 中提示。mmNs 单位制的质量单位是 tonne，务必核对 `mass_kg`。
- `file_massprops()["mass"]` 的单位是模型质量单位（而非固定 kg）。
- `bom_get_paths(top_level=True)` 返回 `{"children": {"file":…, "children":[{"file", "seq_path", "status"}]}}`，
  直接子件在根节点的 children 里；若实际结构是平铺列表，`_children` 也兼容。instance 取 `seq_path`。
- `drawing_list_models(drawing=…)` 返回工程图引用的模型文件名。
- `file_save` 在 Creo 里会生成新迭代文件（如 `part.prt.2`）。核对 `file_get_fileinfo` 对内存中模型返回的 `revision` 和目录，确认它们和 MCP 报告的保存路径一致。
- 再生失败是否以异常抛出（本实现假定抛异常；若只返回状态，需改为读取 `file_open_errors`/特征状态）。
- 失败时用 `file_erase(file_=…)` 把未保存的修改清出会话，磁盘文件保持原样。

### 当前不支持（如实返回）
- `replace_component`：creopyson 没有替换组件函数，抛 `CAPABILITY_UNSUPPORTED`（能力表 `replace_component=none`）。
  需要 CREOSON 扩展命令（J-Link 替换组件）。
- `retarget`：Creo 装配/工程图按模型名 + 搜索路径引用，不在文件内存路径，直接返回 0（不是错误）。
- 支持 `drw.annotation_references` 的 Toolkit 回读悬空尺寸和备注附着，`cad_edit_existing` 对照改版前后的标注清单。旧节点的刷新结果用 `annotation_references_checked=false` 标记覆盖范围。受管尺寸、孔表和孔标注也通过现有的 Toolkit 接口回读校验。
- 包围盒 `bbox_mm` 为 None；`set_material` 要求材料已在 Creo 材料库（`file_set_cur_material`）。

### 现有多页工程图改版（SolidWorks 和 Creo）

分别准备引用工作区零件的两页原生工程图，例如 A3 横向和 A4 纵向各一页。用 `cad_edit_existing` 修改零件的驱动尺寸，检查 `refreshed[].pdf_inspection`。应报告两页，逐页纸幅与方向符合原图，均已成功渲染且含可见内容，`sha256` 与配套 PDF 一致。在 CAD 与 PDF 中人工核对每页视图均引用已保存的零件并反映这次变更。

准备一张引用嵌套装配的图纸，再准备一个同名库零件。Creo 另保留改版前的零件迭代。成功出图后，`loaded_native_references` 应记录图纸、子装配和改版模型的实际路径。让 CAD 在导出测试中加载同名库件或旧 Creo 迭代，确认图纸改版回滚，旧 PDF 的 SHA-256 保持原值。保留原生文件的板厚改版和孔位改版也应返回这一检查结果。

SolidWorks 读取图幅时应恢复原来选中的图纸页。另在非当前页制造一个悬空标注，刷新应返回 `E010`。部署含 `drw.sheet_sizes` 的 Creo Toolkit 后，`native_sheet_layout_verified` 应为 `true`。CREOSON 可单独核对页数，此时 `native_page_count_verified` 为 `true`，`native_sheet_layout_verified` 为 `false`。 [SolidWorks 图纸尺寸 API](https://help.solidworks.com/2025/english/api/sldworksapi/SOLIDWORKS.Interop.sldworks~SOLIDWORKS.Interop.sldworks.ISheet~GetSize.html) · [Creo 图纸尺寸 API](https://support.ptc.com/help/creo_toolkit/protoolkit_plus/usascii/creo_toolkit/api/dita/775.html) · [Creopyson API](https://creopyson.readthedocs.io/en/latest/creopyson.html)

在测试导出替身中注入少页、空白页或纸幅错误的 PDF，确认事务回滚，原生文件和此前已有的配套 PDF 均恢复。

在 Creo 第二页对特征添加原生从动尺寸和带模型附着的普通备注。另保留一个独立的图面文字。部署含 `drw.annotation_references` 的 Toolkit，通过 `cad_edit_existing` 压缩被引用的特征。结果应返回 `E010` 及受影响项的页码和原生 ID，且该图纸与已有 PDF 的 SHA-256 保持原值。回滚并只修改不破坏引用的尺寸，确认 `annotation_references_checked` 和 `annotation_references_compared` 均为 `true`，原生尺寸更新且 PDF 可发布。 [Creo 从动尺寸再生 API](https://support.ptc.com/help/creo_toolkit/protoolkit_pma/r13/usascii/creo_toolkit/api/dita/625.html) · [Creo 标注附着 API](https://support.ptc.com/help/creo_toolkit/protoolkit_pma/r2027/usascii/creo_toolkit/api/dita/944.html) · [Creo 选择有效性 API](https://support.ptc.com/help/creo_toolkit/protoolkit_pma/r12/usascii/creo_toolkit/api/dita/3775.html)

在 SolidWorks 和 Creo 的第二页各准备一个关联尺寸和带引线的备注。把其中一个附着从当前边改接到相邻边，保留标注名称和附着数量。改版期间的检查应返回 `E010` 和 `reference_retargeted`，并标明页码和标注 ID。若改接发生在保存时，重开检查应使改版回滚并保留原 PDF。再验证正常的尺寸更新，`annotation_targets_verified_after_save` 会报告比对成功的附着数量，`annotation_targets_unverified` 会报告缺少可比较几何标识的附着。Creo 需要重新编译并部署当前 Toolkit 才能读取几何标识。 [SolidWorks 持久引用](https://help.solidworks.com/2026/english/api/sldworksapiprogguide/Overview/Persistent_Reference_IDs.htm) · [Creo 尺寸附着 API](https://support.ptc.com/help/creo_toolkit/protoolkit_pma/r13/usascii/creo_toolkit/user_guide/Drawing_Dimension_Attachments_and_Dimension_Creation.html)

执行 `cad_change_commit`，对照 `native_drawing_pdfs` 和 `change_report.json` 中图纸的配套 PDF 路径、SHA-256 与逐页检查。发布前修改工作 PDF、原生图纸或图纸引用的工作区模型，确认发布被拒绝。保持原文件时发布成功，再用 `cad_export_release` 和 `cad_change_begin(base_revision=…)` 分别验证重新导出及归档恢复。

发布时会先从最终归档路径重新打开原生图纸，再逐页比较重新导出的 PDF 与配套 PDF。核对 `archived_pdf_verification` 里的页数、原生图纸及 PDF 的 SHA-256 和 `rendered_pages_match=true`。注入纸幅正确但尺寸文字不同的 PDF，确认发布失败、工作区保留、同一修订号可重试。发布清单在逐页比较和文件复核成功后才写入。商业验收脚本会核对 SolidWorks 和 Creo 的 A、B 版证据。

重新导出时，`pdf_comparison` 应返回归档 PDF 的 SHA-256、页数和 `rendered_pages_match=true`。比较使用相同渲染参数逐页核对打印图面，PDF 元数据可以变化。在测试导出替身中改第二页的尺寸文字，或调换两张同纸幅的页面。应拒绝导出并保留此前校验通过的输出。商业验收脚本也会记录并核对 SolidWorks 和 Creo 的 A、B 版重导出证据。

在可写的测试源目录中使用 Creo 原生迭代文件和同名 PDF，将它们一并作为 `sources` 导入。发布后预览 `cad_change_writeback`，核对新迭代的文件名与目标路径。源目录新增了更高的迭代时，确认整批回写被拦截。测试 PDF 无法替换时，确认本批已写入的迭代被撤销。源目录里的原 PDF 若已随源文件导入，则回写并备份。新生成的配套 PDF 随归档交付。

## Creo 出图（CREOSON / creopyson，partial）

实现在 `src/cadmcp/adapters/creo/drawing.py`；节点配置（`config/node.windows.example.yaml` 的 creo 目标）可加：
`templates: {drawing_A3: "a3_gb.drw", drawing_A4: …}`（各图幅 Creo 图纸模板，含参数化标题栏）、
`sheet_unit_scale: 1.0`（模板图纸单位 mm；英寸模板填 0.03937）、`view_map: {iso: "TRIMETRIC"}`（规划视图 → 模型命名视图）。
函数名与参数名已对照 creopyson 0.7.8 源码核对（`tests/creopyson_0.7.8_sigs.json`，`tests/test_creopyson_sigs.py` 保证假模块不偏离）；实机仍需核对的是返回值形态、坐标/单位与朝向，以及 `cadmcp` 扩展命令（J-Link 侧需另行实现）。

### creopyson API 假设（先 `help(creopyson.Client.<name>)` 核对函数名和参数名）
- `drawing_create(template, model, drawing, scale, display, activate, new_window)`：返回图纸名；`scale` 是数值（1:2 → 0.5）。
- `drawing_create_gen_view(model_view, point, drawing, view, sheet, model, scale, ...)`、
  `drawing_create_proj_view(parent_view, point, drawing, view, sheet, ...)`：`point` 为 `{"x","y","z"}`。
- `drawing_regenerate(drawing)`、`drawing_list_views(drawing)`（假设返回视图名字符串列表；若返回 dict 列表，执行器取 `view` 键）。
- `parameter_set(name, value, file_, type_="STRING")`、`file_open(file_, dirname, display, activate)`、`file_save(file_)`、
  `interface_export_pdf(file_, dirname, filename)`（与既有 `export()` 同一调用；PDF 导出选项可能需 `pdf_export_*` 配置项）。
- 扩展命令走 `Client._creoson_post({"command": "cadmcp", "function": <name>, "data": {...}})`（私有方法，版本间可能改名）。

### 坐标/朝向假设
1. 一般视图的 `point` 是以图纸左下角为原点的绝对位置。投影视图只传沿投影方向相对主视图的单轴位移。核对视图位置和 `sheet_unit_scale`。
2. 模型有命名视图 FRONT/TOP/LEFT/RIGHT/BOTTOM/BACK/TRIMETRIC，且 FRONT 与规划主视图（从 -Y 看、Z 向上）一致；
   `cadmcp_start.prt` 需按此定向，否则用 `view_map` 覆盖或在起始件里重定义视图。
3. 俯/左视图用投影视图（`proj_view`），投影方向由相对主视图的位置和图纸的 `projection_type` 决定。部署新版 Toolkit 后，平台在创建视图前设置并读取规格指定的投影法。纯 CREOSON 路径仍需使用投影法匹配的模板。
4. 轴测图（iso）以 0.5×主比例创建；视图显示样式（隐藏线/消隐）未设置，沿用模板 `drawing_view_display` 默认，请核对虚线是否符合预期。

### 能力边界与企业扩展（缺失时 oplog/regen.warnings 有明确警告，不静默）
creopyson 无法创建尺寸、注释、表格、剖视图、公差符号，计划里规划为 CREOSON 扩展命令（需 J-Link 实现，约定同 `compile.py`）：
`cadmcp_show_dims`（显示模型尺寸并回读）、`cadmcp_note`（技术要求/其余粗糙度/更改记录）、`cadmcp_table`（BOM/孔表/切割清单）、
`cadmcp_section_view`（剖视/局部剖/移出断面）、`cadmcp_flat_pattern_view`、`cadmcp_gdt`（基准/形位公差/粗糙度/焊缝）、`cadmcp_balloons`。
未部署扩展时：图纸只有视图 + 标题栏参数 + PDF，`regen.status = warnings`，warnings 逐条列出缺哪些内容。
扩展就绪后在此补每个命令的 data 字段验收（字段见 `compile_drawing` 的 args）。

### 实机核对步骤
1. 配好 `templates` 后出 `tests/test_core.py` 的 PLATE_PRECISION 零件图：确认 drawing 创建、视图数 = 方案、比例/位置正确、PDF 生成。
2. 标题栏：在 `.drw` 模板中预设图纸字符串参数 `CADMCP_PART_NO`、`CADMCP_TITLE`、`CADMCP_MATERIAL`、`CADMCP_SCALE`、
   `CADMCP_MASS`、`CADMCP_DRAWN_BY`、`CADMCP_CHECKED_BY`、`CADMCP_DATE` 和 `CADMCP_REVISION`。用 `&CADMCP_PART_NO:d`、
   `&CADMCP_REVISION:d` 等引用，并核对发布时修改签名和版本号只更新图纸参数。
3. 打开 `<name>.oplog.json`：逐条看 ok/error；`creoson.*` 关键步骤失败会中止并报 NATIVE_ERROR，把 oplog 发回。
4. 保存路径：本实现 `creo_cd(out_dir)` 后保存；确认 .drw 落在 out_dir（Creo 可能生成 `.drw.N` 版本号文件）。
5. `rendered.views` 只含 `drawing_list_views` 回读到的视图名；尺寸/注释数量未回读（无 API），D005 因此不会触发。

## Creo TOOLKIT（cadmcp_tk：从零建模 + 出图细节）

编译、运行与核对顺序见 `creo_toolkit/README.md`，协议见 `docs/CREO_TOOLKIT.md`。creo 目标配置加
`toolkit: {host: 127.0.0.1, port: 9057}` 后：
- `build_part`：`compile_part_tk` → `tk.model.new_part` → 参数 → `tk.feat.*` / `tk.datum.*` → 再生 → 特征状态 → 保存；
  oplog 中每步的 args 就是发给 cadmcp_tk 的原始请求，可直接用 `ToolkitClient().call(cmd, **args)` 单步重放。
- `build_drawing`：视图仍由 CREOSON 建（被剖视替代的视图也先建成投影视图），细节逐项 `tk.drw.*`；
  坐标全部来自规划层（与 SVG 预览一致），对照 `<name>.svg` 检查位置。

### 验收
1. PLATE_PRECISION：零件建出 Base + Pin 孔；工程图有总体尺寸、6 个坐标尺寸、孔标注、基准 A/B、3 个公差框格、2 个粗糙度、技术要求。
2. SHAFT：旋转体 + 2 个键槽 + 挡圈槽；主视图直径尺寸带 Φ 和公差带。
3. GRID（`tests/test_hole_table.py`）：孔表位置与 SVG 一致，孔号注释在孔旁。
4. 坐标映射：在 Creo 中查看 TOP 面草绘的矩形是否与 IR 的 X/Y 一致、FRONT 命名视图是否从 −Y 看（Z 向上）。

## SW 装配：偏移/旋转/阵列坐标系配合 + regenerate（sw-asm-mates）

`compile_assembly` 对每个带 `place` 的实例比较两个世界位姿：组件 align 坐标系 W（= 实例位姿 × align 坐标系）与目标坐标系 T。
- W = T（无 offset/rotate）：组件坐标系与目标坐标系直接做坐标系重合配合（AddMate5 swMateCOORDINATE）。
- W ≠ T（有 offset/rotate，或阵列副本）：先在装配中用 `CreateCoordinateSystemUsingNumericalValues` 按 W 建参考坐标系
  `MC_<实例>`（`#` 换成 `_`），再与组件坐标系重合。旋转角由 `euler_xyz` 分解，约定 R = Rz·Ry·Rx（固定轴 X→Y→Z）。
- 不采用"坐标系重合 + 距离/角度配合"：坐标系配合已约束 6 个自由度，再加会过定义；拆成 3 距离 + 3 角度有翻转歧义。
  代价：`MC_*` 是装配级数值坐标系，目标组件移动后不随动（全部位姿由 spec 重算重建，影响有限）。
- 任一步失败仍退回"按位姿固定"（oplog `result.mate = fixed_at_transform` 与 `reason`）。

`SolidWorksAdapter.regenerate(path)`：OpenDoc6 → ForceRebuild3(False) → 遍历特征 GetErrorCode2，
返回 `{status: ok|warnings|errors, errors: ["特征: error 码"], warnings: [...], oplog}`；oplog 为 `<名>.regen.oplog.json`。

### 实机核对
1. 出 `examples/cylinder_station.py` 装配：两个螺钉（offset [12,12,0] + 阵列步距 [-24,0,0]）的 oplog 应为 `mate=coordinate, via=MC_screw_1/2`，
   且螺钉头落在安装板 CS_Cyl 偏移 (±12, 12) 处、配合树中无过定义/错误。
2. TODO(实机核对)：装配环境下 `IFeatureManager.CreateCoordinateSystemUsingNumericalValues` 是否可用（SW 2021+）；
   若返回 None，记录版本，改用"装配中插入参考点 + 坐标系（原点=点，X/Y 轴=草图线）"方案。
3. TODO(实机核对)：数值坐标系的 X/Y/Z 旋转顺序是否为固定轴 X→Y→Z。验证：在 spec 中给某组件 `rotate: [90, 0, 90]`，
   比较 SW 中 MC_ 坐标系三轴方向与平台预测（`euler_xyz` 的逆 `rotate_xyz`）；不一致时调整 `op_mate_coordinate` 中的分解顺序。
4. TODO(实机核对)：装配级特征 `Feature.Select2(True, 1)` 能否与 `SelectByID2(..., "COORDSYS", ..., mark=1)` 组合成坐标系配合的两个选择。
5. regenerate：对一个故意引用丢失的零件调用，确认 errors 列出特征名与错误码。

### Creo TOOLKIT 装配（asm.*）
1. 先建 `examples/cylinder_station.py` 的两块板，再建 ASSEMBLY：库件无 `<library_root>/<编码>.prt` 时平台先经 TOOLKIT 建包络占位件。
2. 核对元件位置与 SVG/模拟结果一致（坐标映射 `(x, z, −y)` + `Q·T·Qᵀ`）；oplog 中 `asm.add_component` 的 `placement` 应为 `csys`（有 place 无偏移）或 `fixed`。
3. 人为让两件重叠，`asm.interference` 回读 `{components, volume_mm3}` 应出现在 build 结果的 interferences 中。

## SW 草图完全定义 / 边线法兰（dimension_profile / sheet_metal_edge_flange）

规划在 CAD 无关层：`src/cadmcp/sketch_plan.py`（外形草图的关系 + 驱动尺寸，自由度恰好为 0）、
`ir/resolve.py` 的 `bends[].edge_point / expect_z`（翻边选边点与翻边后 Z 向范围）。


在临时直角矩形试件中分别使用原点中心、单轴偏置中心和双轴偏置中心。通过 `set_variable` 将 86 × 58 mm 改为 94 × 66 mm。保存重开后，检查四边极值、中心坐标和完全定义状态。

### 待实机核对
1. `SketchAddConstraints` 的关系 ID：`sgCOINCIDENT`、`sgVERTICALPOINTS2D`（两点竖直对齐 = 同 x）、`sgHORIZONTALPOINTS2D`、`sgHORIZONTAL2D`、`sgVERTICAL2D`。
2. 草图原点选择：`SelectByID2("Point1@Origin", "EXTSKETCHPOINT", …)`；中文界面名称可能不同（代码已退回按坐标选）。
3. `AddDimension2(x, y, 0)`：两点尺寸按放置位置决定水平/竖直（规划把 dx 放在两点上方、dy 放在右侧）；确认无"修改尺寸"弹窗（已临时关 `swInputDimValOnCreate`）。
4. 回读：oplog 中 `dimension_profile.result.status` 应为 `fully`；否则为 `raw:<值>`，对照 `swConstrainedStatus_e`。
   方程式 `"D1@SK_Base" = "W"` 是否被接受（尺寸名来自 `IDimension.Name`）。
5. `InsertSheetMetalEdgeFlange2` 14 个实参顺序与含义（FlangeEdges, SketchFeats, Options, Angle(rad), Radius(m), BendPosition,
   Length(m), ReliefType, ReliefRatio, ReliefWidth, ReliefDepth, ReliefTearType, CustomBendAllowance, ByRef Errors），
   `SketchFeats` 传 `[None]` 是否可行；`swFlangePositionTypeMaterialInside`、`swInsertEdgeFlangeUseDefaultRelief` 常量名。
6. 翻边方向：向上翻选顶面（z=t）边、向下翻选底面（z=0）边。`check_body_extent` 会比较实体 Z 范围与规划；
   报"不符"时看是方向反了还是长度类型不是"外部虚拟交点"（需经 `GetDefinition()` 的 IEdgeFlangeFeatureData 设置）。

矩形板上的一道直角折弯或两条相对边的平行直角折弯，可用开口截面生成原生基体法兰。执行器按原生实体的精确极值校验成形外廓。双折弯试件的前边上翻 30 mm，后边下翻 25 mm，成形后 Z 范围为 −23 至 30 mm。

### SolidWorks 钣金展开 DXF

在授权 SolidWorks 上使用公制零件模板和所需的 DXF 图层映射。零件 DXF 由单实体原生钣金模型展开，输出轮廓和折弯线，并合并共面边界。节点的 DXF 映射决定折弯线图层。若车间按折弯方向分层，在系统的 DXF 映射中配置上翻、下翻两类折弯线，并在导出的实际文件中复核。[SolidWorks DXF 图层映射](https://help.solidworks.com/2024/english/SolidWorks/sldworks/c_Exporting_to_DXF_or_DWG_Files.htm)


这部分没有专用自动用例，按下面步骤用 MCP 工具在实机上手工验收。节点配置用 `CADMCP_SOLIDWORKS_TEST_CONFIG` 指向测试机的 `node.yaml`，DXF 映射先用默认值。

先做平板折一道直角弯的试件：底板带两个通孔。出工程图并发布一版，记录图纸指向的模型、展开图比例和各项展开数据。用 `cad_set_parameters` 加宽底板后重建、再发一版。两版 DXF 的外轮廓和孔应在 0 层，折弯线在对应方向的折弯层上，端点坐标应与展开图相符。

再做三边带斜折边的浅盘试件（例如一端 30°、两侧 60°），成形和展开两个配置由一个零件文件承载。去锐圆角在展开状态下应处于压缩状态。改底板尺寸、板厚和端孔规格后，另存到单独的工作目录，再重开两张图核对：

- 成形图：板厚、底板尺寸、折边外长（由两条轮廓边的虚拟交点确定）、折弯角度、孔位和孔径都随模型更新。
- 展开图：各项尺寸仍挂在原几何上。由存档模型导出 DXF，核对孔心、孔径和每条折弯线端点。
- 回读 `flat_bend_dimensions`，每条定位尺寸要匹配到自己的折弯线。冷打开时若拿不到折弯线附件类型，按草图线接口识别，并用引用点在视图上的投影做比对。
- 斜折边上的圆孔在投影视图中呈椭圆，孔距尺寸改用 `projected_hole_centers_mm` 核对引用点与投影孔心。距离相等但端点偏离孔心应判失败。
- 用 `verify_drawing_tolerances` 确认两张图的「其余」粗糙度没有变成带引线或挂到实体上的局部符号。局部粗糙度按各自表面单独验收。

轴测图上用 `face_notes` 放两条自编的局部要求，例如底面“此面为贴合面，避免划伤”、折边内面“折边内面去刺后手摸无挂手”。引线落点随参数计算。重开归档图后回读文字、引线是否为折线且可见、所指面的朝向和端点坐标。

用带不规范公差说明的虚构示例板原图测试 `tolerance_reference` 时，原图中的 GB/T 1804-K 留在证据里。未指定尺寸公差等级的试件应标「未注尺寸公差待审定」，保留有效的 GB/T 1184-H，且 D026 应让 `drawings_no_error` 未通过。另用含两套技术要求的原生图测试学习提取，确认页外备选文字没有进入未注公差记录。



在两版归档零件中读取 `SK_Base`，应均为完全定义。原规格的实体外廓应为 86 × 58 × 14 mm。用本机标准材料库计算的质量与示例图标题栏的 171.6 g 核对。保留示例原图和零件副本的校验和。

## Creo 轴类移出断面（drw.removed_section）
TOOLKIT 路径：CREOSON 以 `view_map.section`（默认 `TOP`，即沿 IR Z 轴线观察）建一般视图 `V_SEC_A`… →
`drw.removed_section{view, label, z, parent}`：偏移剖截面（平面 IR z = 剖切位置）→ 2D 剖视（箭头在主视图）→
`ProDrawingView2DSectionAreaSet` 只显示切面。断面尺寸（槽宽 N9、d−t）发到 `V_SEC_*`，文字覆盖。
1. 出 SHAFT（tests/test_core.py）图：两个断面位置在键槽正下方、只显示切面、键槽朝上（若朝下：改 `view_map.section` 为 BOTTOM 或在起始件定义命名视图）。
2. 剖截面为空 → `cmd_drw_removed_section` 的 flip / SIDE_2 取反；`section_only=false` → 查 `ProDrawingView2DSectionAreaSet` 返回码。
3. d−t 尺寸：Creo 对圆边默认附着圆心，文字覆盖显示正确数值，但尺寸界线需实机确认是否到圆的远端。


## 孔中心符号 / 剖视图孔壁粗糙度 / 折弯线定位（本轮新增，TODO(实机核对)）
- `op_center_marks`：每个正投影视图调 `IView.AutoInsertCenterMarks2(types=5, connection=0, …, UseDocumentDefaults=True)`。
  核对：`swAutoInsertCenterMarkTypes_e` 是否为位掩码（孔 1 / 圆角 2 / 槽 4）；外形 R 圆角不应出现中心符号；
  剖视图（全剖/阶梯剖）中被剖孔的轴线是否由 SW 自动生成，若没有，记下 oplog 并截图。
  分布圆（细点画线圆）目前只在预览中画；SW 原生需要 `connection` 取"圆形连接线"对应的枚举值，请在 API 帮助里查
  `swCenterMarkConnectionLine_e` 后告诉我们。
- 孔壁粗糙度：大孔被剖开时 `surface_finish` 的 `sheet_at` 落在剖视图孔壁上，检查符号是否附着到孔壁边线、方向朝孔内。
- 钣金展开图：`overall_dimension` 的 `flat_bend0/1` 一端选外轮廓边、一端选折弯线，检查能否选中折弯线（草图线）。
- Creo `drw.show_axes`：每个正投影视图应显示孔/圆柱的基准轴（中心线）。核对 `ProSolidAxisVisit` 与
  `ProAnnotationShow`（PRO_AXIS 模型项）在 Creo 7/9/10 的可用性；应答 `failed > 0` 时把 oplog 发回。
- SW 配合公差：轴段直径 / 键槽宽应显示代号 + 叠写偏差（SW 自带 ISO 286 表）。核对 `swTolFITWITHTOL`
  取值（缺省 9）与 `IDimensionTolerance.SetFitValues(孔, 轴)`；数值应与预览一致（如 Φ20k6 +0.015/+0.002）。
  失败时 readback 有 `dim_fit_failed`，图上退回文字后缀。Creo 端 `drw.dim` 的 `tol` 参数走原生正负公差（ProDimensionToltypeSet + ProDimensionToleranceSet，
  会话里打开 tol_display）；应答 `tol_set: false` 时核对下偏差符号约定与签名。
- 齿轮（tests/test_gear.py 的 GR1）：SW/Creo 零件应有 40 个渐开线齿（折线草图约 680 段，核对建模耗时与质量 ≈0.70 kg）。
  出图：端面视图（SW *Front / Creo 沿 IR Z）+ 过键槽的全剖主视图（轴线水平；Creo 用 RIGHT 命名视图，核对朝向）+
  右上角参数表（SW `op_table` 的 swBOMConfigurationAnchor_TopLeft 取值缺省 1）。原生图上齿形按实际几何显示（非规定画法），
  分度线 / Φd 不生成（warn）。
- 齿轮轴（tests/test_gear.py 的 GS）：Front Plane 上齿廓折线 + 外圆，`keyway_cut` 起始偏移 40、深 36 切出 20 个齿槽；
  核对 FeatureCut4 对嵌套轮廓只切两轮廓之间的区域。Creo 同理（TOP 偏移 40 拉伸切除）。
- 矩形花键轴（tests/test_spline.py，6×23×26×6，工作长度 45）：与齿轮轴同一套操作（截面折线 + 外圆，`keyway_cut`
  起始偏移 85、深 45）。出图核对：直径尺寸文字改写为 `⊓6×23f7×26a11×6d10`（SW/Creo 字体能否显示 ⊓，显示不了改用
  ISOCP 符号或去掉符号）；原生图上花键段按实际几何显示键齿边线（非 GB/T 4459.3 规定画法的小径细实线），小径细实线与
  终止线不生成；右上角花键参数表（复用齿轮参数表 `gear_table`）。
- 内花键套（tests/test_spline.py 的 HUB1，孔 Φ23 + 6×23×26×6）：Front Plane 画花键孔截面折线，`keyway_cut` 起始 0、
  深 60 贯通（Creo TK：TOP 面拉伸切除）。出图核对：主视图全剖按实际几何会把键齿也打剖面线（GB/T 4459.3 键齿不剖，
  需手工或后处理）；端视图显示齿形；标记引线挂在左视图小径圆弧上。

## 细长轴断开画法（break_view，TODO(实机核对)）

样例：`tests/test_broken_view.py` 的 LS（652 mm 长轴，第 3 段 520 mm 光轴）。规划 A3 1:1，断开区间 z 82–542，图上间隙 8 mm。

SW：
- `IView.InsertBreak3(orientation, pos1, pos2, style, 1, False)`（失败时退到 InsertBreak2 / InsertBreak），然后选中视图 `IDrawingDoc.BreakView()`。
- 核对：`swBreakLineVertical`、`swBreakLine_Curve` 常量取值（常量库缺失时用 1、2）；pos1/pos2 是相对视图原点的**模型** m 还是图纸 m
  （当前传模型 z × 0.001，轴左端 = 模型原点）；断裂线间隙 `swDetailingBreakLineGap` 设为 8 mm 是否生效。
- 断开后视图中心是否回到规划位置（`IView.Position`）；尺寸、剖切线、精度符号的选边点是否落在断开后的几何上。
- 520 尺寸应注实长（SW 断开视图默认如此）。

Creo：Toolkit 没有创建断开视图的函数（只有 `ProDrawingViewBrokenVisibleAreaGet/Set`），Creo 目标自动 `broken_view: false` 画全长。
如需支持，可核对 `ProDrawingViewBrokenVisibleAreaSet` 能否把一般视图改成断开视图（PTC 文章 CS412079）。

## 轴端中心孔标注（GB/T 4459.5）

样例：`tests/test_center_holes.py`。SW 走 `leader_note`（引线箭头在端面轴线处），Creo 走 `tk.drw.note` + `leader_to`。
核对：引线是否附着到端面（轴线与端面交点不是边线，可能附着失败而成为自由注释）；预览里的保留符号 "<" 原生端没有画，
保留要求只体现在技术要求里。

## 待核实的标准数值（不需要 Windows，需要标准原文）

| 表 | 位置 | 状态 |
|---|---|---|
| GB/T 145 中心孔 A 型 D、B 型 D2 | `standards.CENTER_HOLES` | 已对照 IS 2473:1975（等同 ISO 866）核实 |
| GB/T 145 中心孔 l1 | 同上 | 未核实（出图不用） |
| GB/T 275 轴颈圆柱度（0 级轴承） | `precision._BEARING_CYL` | 已两源核对（mechtool、三泰轴承摘录 GB/T 275-93），无误；三泰 180–250 段写 12.0 疑为笔误 |
| GB/T 275 轴肩端面圆跳动（0 级轴承） | `precision._BEARING_SHOULDER` | 已两源核对，无误 |
| GB/T 1184 垂直度 7/8 级 | `precision._PERP` | 已按表 B3 两源核对（嘉立创 FA 手册、GB 1184-80 同表），原值偏严两级已改 |
| GB/T 1184 对称度 8 级（键槽，主参数键宽） | `precision._SYM8` | 已按表 B4 两源核对（mechtool、嘉立创 FA 手册），原值偏大一档已改 |
| GB/T 1184 圆跳动 6/7 级 | `precision._RUNOUT` | 已按表 B4 两源核对，无误 |
| 齿坯跳动公差 | `gear._BLANK_RUNOUT` | 未核实 |
| 按轴端直径推荐中心孔 d | `standards._CH_BY_DIA` | 经验值，非标准表 |

## SolidWorks 阶梯轴原生改版

在授权节点运行轴类发布和改版用例。

```powershell
$env:CADMCP_SOLIDWORKS_TEST_CONFIG = 'D:\cadmcp\node.yaml'
uv run pytest -q tests\test_commercial_acceptance.py -k test_native_solidworks_shaft
```

用例生成三段直肩轴及 Φ10H7 同轴通孔。实机中打开 `SK_Shaft`，检查草图完全定义，`ShaftL1` 等尺寸驱动轴段长度，`ShaftR1` 等尺寸驱动轴段半径。`Hole1Diameter@SK_BORE1` 驱动孔径，`BORE1` 使用贯穿全部的切除条件。通过 `cad_open_existing(native_readback=true)` 可读取完整尺寸名、实际圆柱面及贯穿深度。装配基准 `MP_End1` 与末端实体面重合，读回也会核对其位置。用例先通过规格将第一段由 20 mm 改成 22 mm 并发布 A 版，随后对工作文件将第一段改到 25 mm、孔径改到 12 mm。验收检查工作图上原有孔径与总长标注随动，核对 A 版 PDF、STEP 和原生文件校验和。图形界面需复核轴线、剖面线、孔腔留白、尺寸引线和配合偏差。[SolidWorks 草图约束 API](https://help.solidworks.com/2025/English/api/sldworksapi/SOLIDWORKS.Interop.sldworks~SOLIDWORKS.Interop.sldworks.IModelDoc2~SketchAddConstraints.html) · [SolidWorks 实体读取 API](https://help.solidworks.com/2024/english/api/sldworksapi/solidworks.interop.sldworks~solidworks.interop.sldworks.ipartdoc~getbodies2.html) · [SolidWorks 基准面 API](https://help.solidworks.com/2025/English/api/sldworksapi/SOLIDWORKS.Interop.sldworks~SOLIDWORKS.Interop.sldworks.IRefPlane~Transform.html)

统一验收脚本在 `native-edit/` 中编辑归档副本，核对原有总长从 84 mm 更新至 87 mm、Φ10H7 更新为 Φ12H7，上偏差从 +0.015 mm 更新为 +0.018 mm。偏差按共享 GB/T 表格重算，显示在关联尺寸的文字后缀。回读检查纵剖贯穿全长、两侧实体有剖面线、孔腔空白及原生中心线。若最大外径有变，刷新会更新原有剖视深度。模型超出原剖切轮廓时需要按规格重建图纸。[SolidWorks 剖切深度 API](https://help.solidworks.com/2020/English/api/sldworksapi/SOLIDWORKS.Interop.sldworks~SOLIDWORKS.Interop.sldworks.IBrokenOutSectionFeatureData~Depth.html) · [SolidWorks 投影与剖面线回读 API](https://help.solidworks.com/2025/English/api/sldworksapi/SOLIDWORKS.Interop.sldworks~SOLIDWORKS.Interop.sldworks.IView~GetPolylines7.html)

## 套类/空心轴（实机核对）

样例：`tests/test_shaft_bores.py` 的 SL（法兰轴套，Φ30H7 通孔 + Φ36×8 沉孔）。
- 建模：SW 的普通直肩单通孔轴套使用贯穿全部。复杂轴套及盲孔在 Front Plane 画圆，用起始偏移和深度切除。Creo 从 TOP 偏移 z0 拉伸切除。核对盲孔方向（side=end 时 z0 = L − 深度，向 +Z 切）。
- 出图：主视图原位全剖。SW = 视图外框矩形 + `CreateBreakOutSection(深度 = 外圆半径)`；核对深度是否正好剖到轴线、剖面线是否只在材料上。
  Creo = `drw.section kind=local`，边界 = 视图外框，`cut_points` 取轴线两点；核对剖截面是否过轴线且垂直于视线。
- 尺寸：剖视中端面/轴肩选边点取在孔壁与外圆之间，盲孔孔底取孔径内的点；核对能否选中。

## 轴端螺孔（end_holes，TODO(实机核对)）

样例：`tests/test_end_holes.py`。SW：底孔 FeatureCut4（Φ = d − P，平底）+ 孔口圆边 `InsertCosmeticThread3`（Internal、Metric Tap）；
核对孔口边选点 (tap/2, 0, z端) 能否选中、主视图隐藏线（swHIDDEN_GREYED）是否显示螺孔虚线。
Creo：拉伸切除 + `feat.cosmetic_thread hole_feature=EHn`；核对装饰螺纹能否加在拉伸切除的孔面上（原用于孔特征）。

### 套类内键槽（bores[].keyway）
- 模型里键槽在 **−Y**：按 SW 轴类主视图 `*Right` 转 180° 时 −Y 朝上推算，左视图用 `*Back` 转 180°（从左端看、−Y 朝上）。
  实机核对两个视图里键槽是否都朝上、左视图是否真是从 z=0 端看；不对就改 `SW_SHAFT_VIEW` 与左视图映射（compile.py 一处）。
- Creo 左视图是主视图的投影视图，随主视图朝向（仍依赖 FRONT 命名视图定向为轴线水平）。
- 轮毂槽深 t2 表（`standards.HUB_T2`）按 GB/T 1095 常用值录入，未对照原文。

## 砂轮越程槽 + 局部放大图（TODO(实机核对)）

样例：`tests/test_grinding_undercut.py`（GR1：两处越程槽 → 放大图 I、II，5:1）。
- SW：`detail_view` = 主视图里 `CreateCircleByRadius` → `CreateDetailViewAt4`（12 个参数；Style/Showtype 枚举取 0；
  锯齿轮廓）。核对放大图位置、比例 5:1、标签 I；放大图里槽宽/槽深两个尺寸能否按选边点生成（视图名 `detail:I`）。
- Creo：`tk.drw.detail_view` → `ProDrawingViewDetailCreate`（签名、边界样条坐标系待核对）+ `ProDrawingViewScaleSet`；
  新视图用别名 V_DET_I 登记在 TOOLKIT 会话里，后续 `drw.dim` 按别名找。CREOSON 扩展路径不建放大图（发 warn）。
- 越程槽表 `standards.GRINDING_UNDERCUT`（GB/T 6403.5 磨外圆 b1/h/r）按手册常用值录入，未对照原文；槽底圆角 r 未建模
  （模型和图上都是直角槽底）。

## 热处理粗点画线（TODO(实机核对)）
样例：`tests/test_heat_treatment.py`。SW `view_line`：视图草图直线 → `SetLineStyle("CENTER")` + `SetLineWidth(swLW_THICK)`，
核对线型名与线宽枚举；Creo `tk.drw.line`：`ProDtlentityCreate`，线型 CTRLFONT、线宽 0.5。
热处理硬度经验值（`materials.HEAT_TREATMENT`）未对照手册。

### 空心轴外键槽
- 空心轴的键槽固定建在 −Y（angle 270：Top Plane 草图、翻转切除），按 SW 轴类主视图 −Y 朝上推算，主视图原位全剖时
  剖切面过键槽。实机核对：主视图上方是否出现键槽缺口；移出断面 A-A 中键槽是否朝上、内孔是否显示。

## 法兰均布孔（flange_holes，TODO(实机核对)）
样例：`tests/test_flange_holes.py`（EC1 轴承端盖）。第一个孔在模型 −Y（按 SW 轴类主视图 −Y 朝上），原位全剖时剖切面过该孔；
**孔数为奇数时原生剖视只切到上方一个孔**，下方不会像预览（GB 规定画法：旋转到剖切平面）那样出现孔——需手工补画或接受。
左视图（`*Back` 转 180°）核对孔的分布方位与预览一致（+X 朝右）。

## 轴肩圆角（shoulder_fillet）
SW：`select_edges_at` 按模型点 (r, 0, z) 选轴肩根部圆边（SelectByID2 EDGE，追加选择）→ FeatureFillet3；核对选中边数 = 轴肩数。
Creo：`feat.round` edges 同样给点坐标。

## 轴肩端面几何公差（shoulder:<i>，TODO(实机核对)）
- `auto_precision` 的齿轮轴样例：轴承位两侧的定位轴肩各有一个对 A-B 的端面圆跳动框格。
- SW：`gtol` 的 `at` 落在主视图轴肩端面竖线中点，`_select_edge_at` 应选中端面轮廓边，框格引线指向它；核对引线是否
  附着在端面（而不是相邻圆柱面的轮廓线）。Creo：`tk.drw.gtol` 同一点附着。
- SVG 预览的折线引线（小端一侧水平箭头）在原生图里是直引线，位置差异属预期。

## 轴径向横孔（cross_holes，TODO(实机核对)）
- `tests/test_cross_holes.py` 的 XS 样例：通孔 Φ6H7 = Right Plane 上两个草图各切一半（`XH1` 向 +X、`XH1_B` 向 −X，
  起始偏移 0）；盲螺孔 M6 = 草图面偏移到孔底（R − 底孔深）向 +X 切出。核对 SW 主视图（*Right）上两个孔是圆、
  盲孔开口朝向观察者；`XH2_THR` 装饰螺纹选边点 (√(R²−r²), r, z) 是否落在孔口交线上。
- Creo：通孔草绘面 RIGHT 偏移 R+1、反向切 2R+2；盲孔草绘面在孔底向 +X 切。核对 Creo 主视图方向与 SW 一致（+X 朝观察者）。
- 定位尺寸第二点选孔圆顶点：SW AddDimension 应量到圆心。

## 键槽对称度（keyway:<name>，TODO(实机核对)）
- 齿轮轴 auto_precision 样例：断面图 D-D 左侧 ⌯ 0.015 C。SW `gtol` 的 view = `section:D-D`，`at` 在槽宽尺寸线左端
  （槽侧壁延长线上，模型边线不一定在那里）——核对 `_select_edge_at` 是否选中槽侧壁；选不中时框格无引线附着，
  需改为附着到槽宽尺寸（SW：选中尺寸后 InsertGtol）。Creo `tk.drw.gtol` 同。

### 竖直横孔局部剖（direction: vertical）
- `tests/test_cross_holes.py` 的 XV 样例：SW 每孔一个 `broken_out_section`（孔周矩形、深度 = 轴半径），核对局部剖
  边界是否画成波浪线（SW 样条边界）、剖面线是否只在剖到的实体上；Top Plane 上的孔从 −Y（主视图上方）钻入。
- Creo：同一视图上多处 `tk.drw.section kind=local` 能否共存（TODO）。
- 竖直横孔定位尺寸：规划坐标 `sheet_pts` 量到孔轴线（预览一致），原生选边用 `pick_pts`（左孔壁线上一点，SW/Creo 都优先读它）。
  核对选孔壁后原生尺寸值是否为“到孔轴线”（如 7.5）；若量成到孔壁（5），需改为选孔轴线或改文字覆盖。

### 型腔底面粗糙度（roughness target `pocket:<名>`）
- 主视图全剖中，符号应立在型腔底面线上（型腔内、靠左 1/4）；核对 SW/Creo 能否在剖视图的底面边上挂符号。

### 装配图配合尺寸（tests/test_fit_dims.py 销座组件）
- SW：`overall_dimension` 选销 Φ20 两条轮廓边，前缀 Φ、后缀 H7/k6，核对显示为 Φ20H7/k6。
- Creo：`tk.drw.dim` 文字覆盖 Φ20H7/k6，核对选边点落在销的轮廓上（装配视图中两零件边重合时可能选到孔边，同样正确）。

### 装配图主视图全剖（tests/test_fit_dims.py 销座组件、轴承组件）
- SW：`section_cut` 的 `exclude_components`（Section Scope 排除零部件）API 待核对；相邻零件剖面线方向是否自动错开。
- Creo：`tk.drw.section` 装配剖面 + 排除零部件待实现/核对。

## 带凸台的板（boss，TODO(实机核对)）
- 样例：`tests/test_plate_review.py::test_boss_auto_surface`（Φ30 凸台 + 板面型腔 + 四角螺孔 + 凸台顶螺孔）、
  `test_sw_boss_sketch_on_own_base`（两个凸台）。
- SW：每个凸台的 `sketch_on_face` 射线从凸台自身中心、凸台底面（板面）上方 0.5 mm 打下；两个凸台都应立在板面上，
  第二个不落在第一个凸台顶上。板面上的型腔/螺孔从板面（z = 板厚）起切，凸台上的螺孔从凸台顶起切。
- Creo：型腔/孔的草绘面 = TOP 偏移 `at`（解析层自动取所在表面：板面或凸台顶）；凸台 = TOP 偏移 z0 向上拉伸。
- 工程图：主视图（或剖视）外形为板 + 凸台，剖视中凸台与板之间无分界线；俯视图有凸台轮廓；
  引出标注“Φ30 高10”指在凸台轮廓上；凸台圆心进坐标尺寸。

## 侧面孔与右视图（TODO(实机核对)）
- 样例：`tests/test_plate_review.py::SIDE_HOLES`（顶面通孔 + 前面 2×M6 盲螺孔 + 右侧面 M8 盲螺孔）。
- 侧面特征只在右侧面时，左视图换成右视图（第一角画法放在主视图左侧）：SW `*Right`（旋转 90°）、Creo `RIGHT` 投影视图，
  核对视图方向（+Y 朝右）与位置。
- 主视图局部剖剖出右侧面螺孔整段孔深；前面螺孔两个实例都在主视图上可见（不被剖切移去）。

## 轴类短轴段直径偏差写全（TODO(实机核对)）
- 直径极限偏差一律写全（不再在放不下时只注公差带代号）；文字放不进该段时向上伸出轮廓，规划层 `extra["over_at"]`
  给出文字下端高度（越过上方尺寸行），`sheet_pos` 同步。核对 SW/Creo 直径尺寸文字是否放在该位置、尺寸线是否随之延长，
  上下偏差是否叠写（GB/T 4458.5）。样例：`tests/test_fuzz_layout.py::test_short_step_keeps_deviations`。
- 向下伸出的同样处理：文字移到下方尺寸行之下（`over_at` 仍为文字下端），被延长直径线穿过的长度尺寸数字
  在本尺寸界线之间偏开（`text_x`）。
- 键槽断面图（小比例）d−t 尺寸放不进尺寸线之间时，预览把数字向**下**伸出（上方是槽宽尺寸及公差带）。
  核对 SW/Creo 断面图里该尺寸数字是否同样不压槽宽标注；压到时把数字拖到尺寸线下方延长处。
- 轴右端贴图框的短定位尺寸（如键槽到端面 3.5）：数字写在左侧界线外（`text_x`），相邻长度尺寸的数字在自己界线之间左移
  留出 ≥ 3 mm（避免读成“183.5”）。核对 SW/Creo 里两个数字的位置是否按 `text_x` 放置、没有出图框。

## 轴段长度链开口环（参考尺寸，TODO(实机核对)）
- 段长全注 + 总长会成封闭尺寸链（GB/T 4458.4）：规划层把最不重要的一段注成参考尺寸，`extra["reference"] = True`，文字 `(L)`。
- SolidWorks：`IDisplayDimension.ShowParenthesis = True`（失败记 readback `dim_paren_failed`）。核对显示为带括号的数值。
- Creo：尺寸文字写 `(@D)`（保留实测值加括号）。核对 `ProDimensionTextWstringsSet` 接受 `@D` 且显示为 `(40)` 形式。
- 样例：`tests/test_plate_review.py::test_shaft_open_ring_reference_dim`。
- 横孔引线标注（`xh:`）：上方穿字或出框时可改为**向下**引出——箭头在孔圆周右下/左下 45°，水平线在主视图最低一道尺寸之下 8 mm。
  规划层改写 `label.anchor`（箭头点）；核对 SW/Creo 引线注释的箭头是否落在孔圆周、文字位置是否按 `text_at`。
- 尺寸文字位置（`extra["text_x"]`）：规划层避让挪过的数字、写不进两界线之间的短尺寸数字（写到界线外哪一侧）
  现在都在规划层定好。SW `AddDimension2` 与 Creo TOOLKIT 的放置点 x 取 `text_x`、y 取 `sheet_pos` 的尺寸线行
  （`detailing.dim_text_pos`）。核对：短尺寸（如键槽到轴肩 3.5）数字是否与预览同侧、尺寸线是否延长到数字下；
  SW 若把文字拉回两箭头之间，记下版本与现象。Creo 扩展路径（`ext.cadmcp_show_dims`）收到的 `extra` 含 `text_x`，扩展须同样使用。
- 轴/套主视图直径尺寸放置点：`sheet_pos` 的 x 现在就是规划层选定的直径线位置（`shaft_dia_z` / `bore_dia_place`，
  已避开键槽、横孔、轴肩），原先是 x + 6，会让原生直径线右移 6 mm、可能压到键槽。核对：SW/Creo 直径尺寸线与预览同一位置；
  文字在线左侧（GB 竖直尺寸文字在线左、字头朝左）。预览文字写在线右侧的段（`shaft_dia_place` 返回 right，左侧有键槽/轴肩线）
  原生图暂未翻转，记下哪些段文字压线。
- 空心轴/套内孔直径（`bore<k>_dia`）孔里写不下时：文字整段写到外轮廓之外（`over_at` = 文字下端，向上时为外轮廓上方 1 mm，
  必要时再抬过上方尺寸行），`sheet_pos` 同步为文字中点；尺寸线穿过孔壁剖面延长到文字。核对 SW/Creo 文字是否在零件外、
  尺寸线是否随之延长。
- 挡圈槽挤不下时的局部放大图（`detailing.circlip_crowded`）：定位尺寸（轴段起点 → 槽左壁）在主视图写不进两界线之间时，
  该槽改画局部放大图（2–2.5:1 为主），主视图只留“挡圈槽 Φd2×m（GB/T 894-d）”引出；放大图内注槽宽 `G*_w`、槽深 `G*_h`、
  定位 `G*_pos`（外圆上方，选边点 `pick_pts` 为轴段端面与槽左壁）。槽宽写不进时箭头在外、数字移到槽深尺寸另一侧（`arrows_out`）。
  核对：SW `CreateDetailViewAt4` 的圆是否包住轴段端面、三个尺寸能否在放大图里选到边；Creo `tk.drw.detail_view` 同理。
  样例：`tests/test_fuzz_layout.py::test_crowded_circlip_goes_to_detail_view`。
- 内孔 Ra 标在孔径尺寸线上（GB/T 131）：孔小、孔径文字伸出外轮廓上方时，Ra 符号转 90°（与竖写尺寸文字同向）、
  尖端落在尺寸线上、接在文字末端之后 3 mm（`extra["on_dim"]`、`rot` = 90，`sheet_at` = 尖端）。
  SW：`surface_finish` 带 `angle` = 90、`at` = None、无引线，插入后设 `ISFSymbol.Angle`（弧度）——核对旋转方向与基点（尖端）是否与预览一致。
  Creo：`tk.drw.surface_finish` 的 `at` 为 null、`angle` = 90 → `ProDtlsyminstdataAngleSet`——核对角度单位（度/弧度）与旋转基点。
  原生尺寸线不会自动延长到符号尖端（预览补了 2 mm 短线），记下实际观感。
  样例：`tests/test_fuzz_layout.py::test_bore_ra_on_dim_line`。
  轴段同样处理：短轴段上方/下方都放不下 Ra、直径文字向上伸出时，Ra 接在轴段直径文字之后（`on_dim` = `step<i>_dia`），
  样例 `test_shaft_ra_on_dia_line_when_no_room`。
- 轴承位等轴段基准（`datum` target `step:<i>`）：基准为轴线，三角形与该段直径尺寸线对齐挂在轮廓下方（GB/T 1182 中心要素），
  `sheet_at` 的 x = 直径线 x。核对 SW/Creo 基准符号是否在直径尺寸线下端箭头处、原生是否识别为轴线基准（SW 附在尺寸上更好，记下现象）。
- 轴键槽移出断面的剖切位置：`ViewPlan.cut_z`（模型 z，键槽平直段内）；该段有基准且剖切符号会碰到基准方框时挪离键槽中点。
  SW `section_view` 的 `z`、Creo `tk.drw` 剖面 `z`（`shaft_section_z`）都读它（断面图互相推开后不再在剖切位置正下方）。
  核对：原生剖切线位置与预览一致、断面形状正确。
- 上方低一道尺寸行（孔深、横孔定位、放不下的短尺寸）在轮廓上方 10 mm（`TRACK_DY`）；`sheet_pos` 的 y 即该行，原生尺寸按它放。
- 齿轮轴齿面粗糙度（`ra:flank:<名>`，GB/T 4459.2 注在分度线延长线上）：右邻轴段比分度圆粗时改标在齿段左端外，
  符号可沿延长线外移避开上方竖线；延长线由规划层给出 `extra["ext_pts"]`（图纸坐标），SW `view_line`（CENTER、细）、
  Creo `tk.drw.line` 画出。核对：原生延长线与分度线对齐、Ra 尖端落在延长线上。
- 齿轮轴主视图齿轮段的分度线（细点画线）、齿根线（细实线）：非模型几何，原先原生图上没有；现在规划层给出 `plan.lines`
  （图纸坐标，穿过直径文字处断开，GB/T 4458.4），SW `view_line`（CENTER / SOLID、细）、Creo `tk.drw.line`（CTRLFONT / SOLIDFONT）画出。
  核对：线型、线宽是否生效；视图移动后线是否跟随（视图草图线随视图）。齿轮参数表压到标注时改放右侧栏之上或左上角（`gear_table.origin`）。

- 齿面 Ra 两侧延长线都被更粗的轴段挡住（或延长线位置压标注）时，符号尖端直接落在齿段内的分度线上（无 `ext_pts`）：核对 SW/Creo 符号挂在分度线高度（非模型边，自由放置）。
- 短齿轮段夹在更粗的轴段之间时，齿面 Ra 改为带箭头引线指向分度线（`leader_pts` / `leader_segs`）：SW 视图草图细实线、Creo `tk.drw.line` 画引线，
  箭头用 5 条细线填满；符号自由放置在折线上。核对箭头观感是否接近实心、草图线是否随视图移动。
- 键槽剖切位置 `cut_z` 现在也会给齿面 Ra（分度线延长线上的符号）让位：核对 SW/Creo 剖切线位置随 `cut_z`，断面图仍为键槽断面。
- 轴上方定位尺寸第三道（`track: 2`，轮廓上方约 6 mm）：孔深与横孔定位都从同一端面量起、低一道也重叠时使用，核对 SW/Creo 尺寸线高度取规划 `sheet_pos`。
- 小齿轮（A4 竖放，左视图横向伸进右上角参数表范围）：两视图整体下移到参数表下方，放不下换 A3；核对 SW/Creo 视图位置与参数表不重叠。
- 齿轮基准 A（轴孔 150° 径向引出）：腹板放不下方框时方框放到齿顶圆外（`extra["reach"]` 加长、`sheet_pos` 随之）；核对原生基准方框位置。
- 轮毂键槽槽宽/槽深尺寸：文字压同心圆（齿根圆、齿顶圆、外圆）或分布孔时槽宽尺寸线上移、槽深尺寸线外移（`sheet_pos`）；核对原生尺寸线位置。
- 两个键槽断面图相邻：右侧断面左边的对称度框格与左侧断面伸出的槽宽数字之间按两者宽度加大中心距；核对原生断面图位置。
- 局部放大图（小比例）槽宽尺寸：数字压材料侧波浪线时尺寸线移到波浪线之下（`sheet_pos`）；核对原生尺寸线高度。

## 轴类直径文字与轴线（TODO(实机核对)）
- 轴段/内孔直径文字整段写在轴线（细点画线）上方，下端离轴线 1 mm（`dia_text_center`），轴线不穿过数字（GB/T 4458.4）。
  SW/Creo 直径尺寸的 `sheet_pos` 已随之上移：核对原生文字是否落在轴线上方（SW 尺寸文字位置可能被"居中"选项拉回中点，需关掉）。
  螺纹段以小径细实线为界。
- 短轴承位上方是框格行、文字在轴线上方写不下（或上方被局部放大图圆挡住）时：文字居中写在轮廓内，轴线在文字处断开
  （`shaft_dia_axis_break`，`plan.shaft_axis` = 断开后的各段，图纸坐标）。SW 用 `sheet_centerlines` 在图纸草图中分段画中心线；
  核对：主视图是否另有自动插入的整条中心线（有则隐藏），分段中心线是否与视图对齐。Creo 只给 `warn`（基准轴不能分段），按提示的
  x 区间隐藏基准轴后草绘中心线。
- "其余"粗糙度位置：压到视图标注时由出图检查改放（`plan.general_ra_at`），SW/Creo 用同一位置。

## 圆盘类精度与齿轮腹板孔（TODO(实机核对)）
- 拉伸圆盘（圆形底座 + 同心配合中心孔）`auto_precision`：中心孔为基准 A，带止口的一面（否则底面）注对 A 的端面圆跳动；
  跳动箭头指在止口外一圈的底座顶面。核对原生框格引线附着到底座顶面边线（不是凸台顶面）。
- 孔轴线基准方框：沿孔周换角度/引线长度，避开别的孔、外圆、凸台圆、分布圆（`sheet_at`/`sheet_pos`/`normal`/`reach`）。
- 齿轮端视图腹板孔/均布孔：`n×孔 均布` 斜向引出标注 + `Φxx 分布圆`（圆点指在分布圆上），SW `leader_note`；
  核对 SW/Creo 端视图是否自动画出沉孔两圆、孔中心线与分布圆（AutoInsertCenterMarks 连接线）。
- 齿轮小轴孔 Ra：标在下孔壁轮廓线向右端面外的延长线上（`ext_pts`，细实线 `view_line` / Creo SOLIDFONT）。
- 圆盘中心孔上的键槽：俯视图按轮毂键槽注 b（JS9）与 d+t2（`hubkw`，走 `overall_dimension` 选边线），
  不再注型腔“宽×高”与槽角坐标。核对 SW 选到槽侧壁/孔底象限点。
- 引出标注备选：预览检查仍压线时按代价顺序换位置（`callout_retry`），CAD 端只看最终 label 坐标。
- 孔壁 Ra 引线式（端视图挤、剖视孔腔放不下符号时）：剖视图上箭头指孔壁、引线穿孔腔从上端面伸出，
  符号立在折线上（`leader_pts`/`leader_segs`，SW `view_line` 画引线与箭头填充线，符号自由放置）。核对引线与符号对齐。
- 窄剖面顶面 Ra（实体段都被孔口占了）：带箭头引线指向顶面，符号立在折线上（`leader_segs`）。
- 分布圆直径标注：落点在两孔之间的分布圆上（不在孔里）。

## 圆盘孔位从中心线标注（TODO(实机核对)）
- 拉伸圆形底座（端盖、法兰）俯视图不再用 AutoDimension 左下角坐标：孔位改为规划层给定的线性尺寸（`extra.cpos`，走 `overall_dimension`）。
  对称于中心线的一对孔注中心距、单侧孔注到中心线距离；`pick_pts` 在孔圆最下/最右点与外圆上，核对 SW `AddDimension2`
  选两圆时是否给出圆心距（不是边距），Creo `tk.drw.dim` 同。
- 主视图总宽注 Φ（`prefix: "Φ"`），俯视图不再标总宽。
- 有轮毂键槽时孔位尺寸列在键槽深度 d+t2 尺寸线右侧 7 mm。

## 键槽槽深偏差（TODO(实机核对)）
- 轴键槽断面 d−t1 注 0/−0.1（b ≤ 6）或 0/−0.2（b ≥ 8），与轮毂槽 d+t2 同表（GB/T 1095，用户确认按此规则，原表待核对）。
- SW：`op_shaft_dimension` 对"值(上/下)"文字改设原生双向公差 `_set_bilateral`（`swTolBILAT` 取值、`SetValues2` 单位 m 待核对），
  失败时退回文字后缀（readback `dim_tol_failed`）。

## 短轴承位直径尺寸引出标注（TODO(实机核对)）

约 10 mm 的轴承位上，带偏差的直径文字与圆柱度、轴肩跳动两根框格引线挤在一起、怎么挪都压字时，
规划层把该直径尺寸改为引出标注（`extra["dia_leader"]`，用户确认）：直径线仍在本段，文字经 60° 斜引线横写在水平折线上。

- SolidWorks：`shaft_dimension` 带 `hide_text`，执行器 `SetText(swDimensionTextAll, " ")` 覆盖数值文字；
  核对图上只剩尺寸线与两端箭头（不出现数值），失败记入 readback `dim_hide_failed`。
  引线两段为视图草图细实线（`view_line`，ref `stepN_dia:lead0/1`），文字为注释（`leader_note`，ref `stepN_dia:text`），位置与预览一致。
- Creo（toolkit 路径）：`tk.drw.dim` 文字为空格、放置点在引线起点；核对 Creo 是否接受空格文字；引线为 `tk.drw.line`，文字为 `tk.drw.note`。
- 样例：`tests/test_fuzz_layout.py` 的 `DIA_LEADER_BEARING`。

## 挡圈槽标注标准号第二行（TODO(实机核对)）

挡圈槽引出标注的标准号写在折线下方第二行（用户确认）：折线上“挡圈槽 Φ30.3×1.6”，折线下“GB/T 894-32”。
SW `leader_note` / Creo `tk.drw.note` 的文字为两行（`\n`），放置点仍是第一行的位置；核对第一行落在折线上方、第二行在折线下方，
不对时调整注释的锚点（左上/左下）。样例：`tests/test_fuzz_layout.py` 的 `GROOVE_STD_SECOND_LINE`。

## 内孔作基准的孔径引出标注与折线上的 Ra（TODO(实机核对)）

套类内孔是基准、孔径带偏差文字孔里写不下时，孔径改引出标注（用户确认）：孔径线只在孔内（两端箭头），
斜引线从上孔壁内侧穿出到轴上方的折线，折线上写孔径文字；内孔 Ra 孔里放不下时立在同一条折线上、孔径文字之后
（`extra["on_leader"]`，尖端在折线上，不转）。基准三角形照常贴下孔壁、对齐孔径线。

- 孔径尺寸、引线、文字的下发同“短轴承位直径尺寸引出标注”（ref `bore0_dia`、`bore0_dia:lead0/1`、`bore0_dia:text`）。
- Ra：SW `surface_finish` 为 `at=None, leader=False`（自由放置，同齿面 Ra 立在引线折线上）；Creo `tk.drw.surface_finish` 为 `at=None`。
  核对符号尖端落在折线上、与孔径文字间距约 3 mm，不与文字相压。
- 样例：`tests/test_fuzz_layout.py` 的 `test_bore_ra_on_dim_line`、`BORE_DATUM_TEXT_UP`。


### 车削件与中空件的 SW 原生复核图

使用同一执行器先生成和保存本次零件，再处理关联的 drawing.operations。复核图的技术要求应包含“禁止投产”和设计人 AI。重建后，执行器先读取首页可打印技术要求，逐行核对计划文字，再验证关联尺寸。若警示丢失或重复，停止保存工程图。

导出步骤只重开本次保存的工程图，保留 SW 实例。按重开后的注释位置检查临时 PDF，并将原生文字和计划逐行比对。缺字、错版、不可测或无可打印注释时，保留已有 PDF。检查导出回执中的 planned_note_check 和 technical_note_print_checks。离线指令或模拟测试不能充当实机回执。


### 单实例连接诊断

在原 SW 会话中运行 `uv run cadmcp doctor --sw-existing 2024`。此模式跳过节点配置及服务初始化，既不启动 SW，也不打开、保存或关闭文件。无进程、多实例、版本不符或进程创建时间变化均返回非零退出码。若停在 `rot_lookup`，按上文的会话及注册诊断继续排查，勿反复启动。

`connected` 和退出码 0 只证明本次连接可以读到身份、文档数量和命令状态。即使已有文档或命令正在执行，连接仍可能成功。不能据此判断文档已保存、可关闭、可重放写操作或可用于项目恢复。


### 配板检修孔的副本改型

`uv run cadmcp turned-review request.json --workspace D:\CADWork --component access` 输入仅为 `cad_revise_pivot_access` 的 request。原位检修要求不满足时停在 `design_withheld`，不得自动把取出螺钉改成只插入工具。默认在原始配板坐标中独立回放草图、定位尺寸及贯穿切除，核对原始和预期 STEP 摘要与实体。

在唯一已解锁、无文档、空闲、内存足够的 SW 2024 桌面加 `--execute-existing`。导入隔离工作区的单实体副本，检查导入结果与原实体的双向差集，核对驱动尺寸、切除孔壁与属性。保存、卸载、只读复开，再导出 STEP 与预期实体比对。

核对 `gb_a3.drwdot` 的图号、名称、材料和设计栏链接。副本以第一角法生成 A3 评审图，保存 SLDDRW，复开核验主模型引用、构型、比例和两视图位置。孔组直径应关联俯视图中 X 最大、同 X 时 Y 最小的新增孔上口。复查三维圆边、数量、尺寸值和可见性。另测同径错孔、下口误选、替代文字、参考括号和非计划公差。

矩形四孔另查下排水平孔距、左列垂直孔距。复开后逐一核对两条上口圆边、方向、数值和文字位置，用相同间距的另排或另列作反例。非矩形不补这两项。孔组相对基准的位置仍为坐标清单，不能当关联加工尺寸。

薄环试件单独验证 `cad_check_register_drive` 的 `solidworks_plan`。离线输出必须有非空零件及图纸名。执行时绑定到工作区 SLDPRT 绝对路径和已确认的 A3 模板。复开后查主视外径和厚度的圆边、俯视内孔、原模型与图号、设计栏 AI、禁止加工说明，另查 PDF 对应位置的数值。错选另一端、厚度标注被替换、绑定属性截断、基准件变化均应拦截。离线计划不能代替这次实机验证。

联算流程用 `cad_plan_drive_project` 的源文件及两个摘要，在空闲单实例 SW 2024 的新变更内执行 `cad_build_drive_project`。先保留默认试建，确认四步均读回，工作区与检查点逐字节一致。再在独立评审变更中显式保留文件，核对图纸链接到该变更的真实零件。U 形试片在俯视图用两组顶点坐标核查两条零线、槽深、上下壁位置、开口宽度与居中。错选底面顶点、错边、重复 PDF 文字、旧模板、源件替换、锁屏或进程切换均不得记为实机通过。

每个试件关闭后，在原单实例只读复开，核对路径、文件摘要、零件号与未修改状态。记录单实体六向极值、体积和复关后的文件摘要。尺寸比较在舍入前完成。重复使用同一视图内的尺寸标识即使打印文字相符也要拒绝。对双肋试装另用 `cad_check_trunnion` 保存中途相交的角度和零位姿态，在隔离装配副本中逐项核对。禁止据此操动设备。

另在隔离变更内分别注入预览前图纸替换及同名异目录零件引用，确认登记摘要或关闭文档后不经搜索的引用核对能拦截，恢复检查点并复查原进程。带双销拉杆时，用 `cad_check_pitch_link` 的登记位置、对齐试算及死点分别核对销轴、间距、干涉体积和实际版本。核对螺母真实转相，禁止把离散未碰撞换算成运动许可。

俯仰机构反算用 `cad_plan_pitch_design` 检查各排孔的投影支承环、真实螺钉头空间与原件两孔局部差集，留存所需行程依据及余壁警告。仅在独立 SW 2024 测试变更中用 `cad_build_link_gauge` 试建一件试片和一张 A3 图，先保持默认回退。确认两孔沉台朝向、孔表、A-A 剖切、设计 AI、引用及 PDF 与试片一致；人工检查肩部实线、剖面线、引出线和工艺适用性。记录实测与待核事项，不得把试片视为固定座或加工授权。

完整双耳座先运行 `cad_plan_clevis_design`。对有试建摘要的方案，在空闲的单实例 SW 2024 中使用切除孔模式，以原请求、原摘要、plan_sha256、变更 ID 和进程号调用 `cad_build_clevis_trial`，先保留默认回退。复开检查安装面绝对位置、质量、体积、材料与双向实体差集，核对同轴孔、贯通槽、四处耳尖倒角、剖面两沉台、总尺寸和引线。检查输出 pending 中的剖面填充、边线归属和 PDF 印字。确认未保存件、旧图和实例均未被替换，核对回退记录。保留试件时使用新的测试变更和 `rehearse=false`。离线与模拟结果不代表实机或生产验收。

阶梯平爪在 `cad_plan_clevis_design` 提供 finger_search，使用 `cad_build_jaw_finger_trial` 独立计划摘要试建单件。在解锁的空闲单实例 SW 2024 上先用默认回退，验证原生保存的图号、绝对外框、材料、体积、台阶与孔位。按保存后重新导出的 STEP 做整件比对，冷复开核查剖线、孔径、坐标原点、两孔中心距和引出线。核查 dimension_print_checks 的三项外形和五项孔位坐标，两个方向的零位必须各自匹配原生文字、位置、方向及可见的 PDF 字形。删除或遮挡一个零位、移动尺寸文字应阻断验收。PDF 另查孔径和数量、剖面和标注位置。核查 mount_print_check 中两孔数量、直径符号、数值、通孔标记及其印刷位置。分别验证文字直径符号和线段绘制的圆环加斜杠，空白、遮挡、单独圆或单独斜线均不得通过。真实字体、PDF 导出方式和比例须按本机 SW 再验。未验证项记录在 pending，不得把交接示意当作原生装配。

校验 saved_step 的鼻端到台阶距离、薄端厚度及切深，核对 saved_section_projection 中 A 剖的水平、垂直方向和比例。附错边但文字不变、剖面上下颠倒和比例变更都要做反例。相邻边仅共享角点时仍待核引线目标。给定偏心送销载荷后，全部候选超限应无夹指计划摘要和试件文件，旧版摘要不得试建改型件。

检查暂存 PDF 的技术要求、打印标题栏、AI 签名紧邻的设计格、新增孔圆周和关联直径。直径符号仅有不可读矢量笔画时停止交付。全部通过才在新目录写入最终 PDF 并生成预览。未核实材料、螺纹或原始特征树。检查失败保留原窗口与诊断，禁止用覆盖原件来重试。

### 双孔定心销的实机复核

运行 `uv run cadmcp turned-review request.json --workspace D:\CADWork --component pivot`。将 `cad_design_pivot_joint` 的 request 对象单独保存到工作区，输入为路径与摘要登记的模型及尺寸条件。默认离线重算。核查历史冲突、几何候选、两副配合、沉孔深度和改型增减料。多个可行方案明确指定一个试件，试装只出销体评审图。

在已解锁、无打开文档、空闲且内存充足的唯一 SW 2024 实例上加 `--execute-existing`。确认复开件构型、回转特征、质量属性和文件摘要。原生件沿 X 建模，导出的 STEP 用 `review_to_ir` 变换回复核坐标，双向差集须为空。复开图纸核对源文件、构型、剖切线、长度、外径及偏差、通孔直径、沉孔直径与深度。倒角由实体和注记核实。只有原实例及文件状态均未改变时才卸载本次生成的文档。保留窗口和回执，核查 PDF 预览，禁止投产。

启用 `installation` 时检查 `before_plate`、各条 `routes` 和 `bottom_service`。在位工具被挡且用户要求原位可达时必须停在 `design_withheld`。用独立的 drawing、save_drawing、reopen_drawing 三份 oplog 检查断点。保存前捕获五个原生尺寸标识，复开后逐项对照，替换同值尺寸、多余数量前缀或错误通孔后缀均须在打印前停止。检查无旧 PDF 被覆盖。

### 同心弧槽接板的实机复核

若有 `reference_pattern`，先确认孔列来源与装配姿态，查看 `plan.reference` 的匹配状态和实际偏差。指定 `handling` 时，试装 STEP 在松开工具前后分开，检查是否存在可用方向。记录所有尚未建模的部件。图中不得删除“禁止直接替换”或“禁止投产”的说明。

在复开回执中检查 `arc_mate_readback.native_material` 的原生牌号、材料库、密度及质量，核对保存前后和规格三者。质量或重心被覆盖、同名材料密度错误均应停止。复查各装饰螺纹特征错误、直径类型和终止条件。盲深取原生深度。贯通标记结合贯通底孔只能说明几何范围，仍需核对实际有效牙深及选边。

运行 `uv run cadmcp turned-review request.json --workspace D:\CADWork --component arc-mate`。文件只装 `cad_design_arc_mate` 的 `request` 对象，原件及邻件为可读 STEP 和 SHA-256。多个可试组合要指定 `trial_key`。默认只编译并回放。无试件时查 `design_withheld` 的原因和每组问题。支座装配姿态、是否允许侧送和侧送高度须按当前现场复核。

实机试建在同一命令末尾增加 `--execute-existing`。只使用唯一已解锁、空闲且无文档的 SW 2024 进程及新输出目录。先核对模板、材料库和内存。遇锁屏、低内存、进程变化、脏文档或文件摘要变化时停止，保留窗口，检查回执中的 `stage`、已保存文件和操作日志。

1. 建模时逐个选取孔口，保存前核对单实体体积和质心。卸载本次零件，在原进程只读复开。查 `arc_mate_readback` 中的标记、构型、外形、贯通孔壁、装饰螺纹数量和规格。另核螺纹实际选边。
2. 核对 `step_readback` 里的实际导出文件与试件。故意错移单孔应出现多料和少料，即使体积相同也不出图。
3. 对照 `drawing_before_save` 和 `drawing_readback`。核对原生视图源文件及构型、第一角法、比例、三项外形尺寸的关联、孔表及可见孔口。核对设计栏 AI 和禁止投产说明的打印值，复查局部剖、自由孔号引线与版面。确认卸载后零件、工程图、STEP 和 PDF 摘要未变，原窗口保留。将 `sheet_previews` 放进对话供复核。成功回执仍为评审件，不能直接用于采购、运动或投产。

### 弯直过渡的有限角回转与评审图

运行 `uv run cadmcp turned-review request.json --workspace D:\CADWork --component bend`。输入为 `cad_trial_bend_guide` 的 request 内容，登记的产品原生文件和 STEP 副本须在允许读取的范围内。禁止传入外部操作序列。沿用下面的单实例执行条件，默认只编译。在连接、建模、出图及卸载前核实桌面已解锁。状态未知或中途锁屏时检查已保存路径和日志，保留原窗口，不自动重放。

1. 对照同一截面和半径验证入口基准。检查独立 STEP 和旋转回放的两端、质心、包络、表面积和双向差集。零件编号在直轨编号后加 `-ARC`，正式编号须另核。
2. 实机检查草图平面、选中轴端点次序和标记 4。核对弧段向 −Z 展开，重建后只有一个实体，体积、质心及极值正确。旋向反转时须停止，禁止在原件追加第二个特征试错。
   在出图前检查 `stage=reopen_part`。确认原 SW 进程唯一、桌面可操作、内存满足要求，且只打开本次新建并已保存的干净零件。记录文件 SHA-256，只卸载该零件，在同一进程只读复开。检查 `bend_readback` 中的证据，核对配置、标识、材料牌号、回转特征未压缩、角度和实体几何。出图及卸载后复核文件摘要。任一环节失败均保留已保存文件和 SW 实例，先定位失败步骤。
3. 核对第一角法两视图的源文件、方向、比例、位置，核对保存前和重开后三项外形尺寸的原生对象、名义值和关联状态。另查 PDF 尺寸清晰度、设计栏 AI 和禁止投产说明。半径、圆心角和肩距仍为说明文字，手工核实关联尺寸、基准、公差、材料及安装方案后才能另行安排生产图。

### 从 STEP 输入连续生成车削件及其复核图

`uv run cadmcp turned-review request.json --workspace D:\CADWork --component body` 默认仅编译，不连接 CAD。输入文件使用 `cad_extract_shaft_envelope` 的参数对象，含 drawing，路径和摘要指向实际证据。文件放在指定工作区内。工具强制重新回放几何，检查执行器参数、零件与图纸的关联、设计人 AI 和禁止投产说明。选择 `--component insert` 时还需要 mating_land 的中空件轮廓。一次处理一个零件。

实机运行另加 `--execute-existing`。此命令需取得 CAD 独占锁，仅连接已启动、无文档、无命令执行的单一 SW 2024。每阶段检查至少 4096 MB 内存余量。在工作区新建独立的 SWReview_ 目录，先保存零件，再用同一执行器生成工程图和 PDF。检查保存文件、打印说明和 PDF 摘要后卸载本次文档，保留 SW 进程。失败时查看 stage、output、saved 和阶段日志，可能仍有未保存的文档，请先核对现场。回执中的 executed 表示流程全部成功，execution_started 表示已进入原生执行。输出限复核，禁止直接投产。


### 无参考模型的套件设计

将 `examples/hollow_insert.json` 放入工作区，运行 `uv run cadmcp turned-review D:\CADWork\hollow_insert.json --workspace D:\CADWork --component design`。输入直接使用 `cad_design_hollow_insert` 的 request 内容，无需 STEP 或采购图。先看 sizing 中的试算孔径、最差径向间隙及各段最薄壁厚。不可行时返回 design_withheld 和原因，即使指定执行选项也不连接 SW。通过后执行条件与上一节相同。

正的 bore_pm_mm 作为试算偏差标在直孔上，预览、SW 尺寸指令和重建后回读目标应一致。零表示名义试算，此时不标 ±0。扩口直径不另设独立偏差。试算依据、尺寸约束或偏差变化均生成新的文件标识。


### SW 2024 单实例连接验收

在同一用户桌面运行 `cadmcp doctor --sw-existing 2024`。记录 pid、started、route、revision、documents 和 desktop_lock。出图后用独立进程再查一次，确认 PID 和启动时间不变，测试文档已卸载。此命令只连接已运行实例。

- 桌面锁定时继续允许连接已注册实例。若没有运行实例，单实例可见启动遇到明确锁屏状态会停止，解锁后再试。
- 有窗口却找不到注册对象时，保留窗口并检查桌面、会话、登录和权限提示。不要用第二个实例掩盖故障。
- 显式模板配置优先。系统默认模板路径已失效时，仅在同版 ProgramData 安装模板目录尝试对应的 GB 零件、装配或 A3 横向模板，不改 SW 首选项。
- 复核图应保存后重新打开，检查 AI 设计人关联、标注和 PDF 技术要求。通过连接验收不代表批准投产。

`turned-review --execute-existing` 成功时在 output 目录返回单页 sheet_previews，file 和 pdf 均相对于该目录。分别校验 sha256 与 pdf_sha256 后展示。如果 executed 为 true 且 stage 为 preview，原生操作已经完成，应先查保存的文件及摘要，避免为重试预览重复建模。

### SW 2024 原实例连接复测

在 SW 所在的 Windows 会话运行 `cadmcp doctor --sw-existing 2024`。首次连接、试件保存卸载后各用独立进程检查一次。比较 pid、observed_pid、started 和 revision，记录 route、documents、command_in_progress。诊断成功只说明能读取状态。恢复项目还要求同一进程空闲且无打开文件。隔离运行环境看不到进程时，应在原用户桌面再次核实，避免误开第二个实例。

- 只读身份或状态检查遇到明确的 COM 断线错误时，核对唯一进程及启动时间，再从运行对象表重新取一次代理。诊断可返回 disconnect_stage、disconnect_hresult 和 rebind_attempted。恢复项目也重新核验原始身份与空闲状态。进程变化、权限错误或再次断线均停止。建模、导出和保存命令不随之重放。
- 本机实测曾同时得到 desktop_lock=locked 和 route=pid_rot、stage=connected。锁屏状态只作诊断线索。不要据此推断已有实例必然失联，启动可见新实例仍须遵守桌面检查。

### 台阶板孔表外的腰孔

本项针对独立重建器能识别的多边形台阶板。俯视图将普通孔列入孔表，沿 X 或 Y 的腰孔另用引线和两组坐标尺寸定位。无孔表、腰孔也列入表格或存在斜向腰孔时，不套用本项。

1. 生成时检查图号、主模型及所有视图，包含由 section_cut 形成的主视图。确认腰孔说明标出组内数量、宽度和两端圆心距。腰孔总长等于圆心距加槽宽。
2. 保存后只读复开。检查 CADMCP_SteppedSlotOrdinates 的原生尺寸绑定、X/Y 两个零基准指向的轮廓、实际显示值和全部顶面端弧。按模型核对端弧数量、直径和三维圆心，确认引线指向规划的端弧。未核实的旧图需重新出图。
3. 检查工程图 PDF、项目重印和发布复印。核对腰孔说明及每个坐标值在原生登记位置是否完整可见。项目证据中逐项查 stepped_slot_ordinate_checks。分别改变左右孔距、一排孔的 Y 坐标和端圆心距，确认旧图、错误数字与其他位置的同值文字无法通过。

此检查不代替原生零件 STEP 的完整实体比对，也不验证加工公差。实机需核对模板实际视图、端弧分段及字体。离线回归见 `tests/test_sw_stepped_slots.py`。

### 顶面单端开口盲槽

以 64×46×15 mm 的直角矩形板为例，顶面位于 Z=15，开口边位于 Y=23。用 top 面的 pocket、slot 轮廓，设置宽 12、总长 22.5、中心 (0,18.75)、角度 90°、深 2。两端刀心分别位于 Y=13.5 和 24。图纸应写“开口槽 宽12 圆心距开口9.5 深2”。使用 sections=auto 时还应检查主视图局部剖切。可增加一组顶面普通通孔核对图号、孔径数量及坐标。

生成及复开时，核对俯视图引线附着在 Z=15 的封闭端圆弧，找出与其同轴同径的唯一底部圆弧，核算深度。检查图号、主模型路径和配置属性。原生显示文字、保存文字及对应位置的 PDF 应与规划一致。项目重印时更换注释名应能通过，误选 Z=13 的底部圆弧、改槽宽或深度、丢失引线、印在其他位置均须拦截。用原有合格 PDF 检查失败时是否保留旧文件。

本项适用于无凸台的直角矩形拉伸板、顶面 +Y 单端开口且有俯视图的盲槽。不据此放开型腔板的原生参数改距。离线回归见 `tests/test_sw_open_slot.py`。

### SW 2024 单实例试件批量出图

`scripts/win/sw2024_trial_project.py` 读取与 `cad_plan_trial_project` 相同的 uses 数组。每项填写 source、quantity、part、drawing，有待解决的问题放在 issues。默认只做离线编译，返回输入 SHA-256、图号用量和计划文件名。同一图号只有在规格一致时才合并。

```powershell
$trial = 'scripts/win/sw2024_trial_project.py'
$inputs = @('--project', 'TrialPlates', '--uses', 'trial-uses.json', '--node', 'node.yaml')
.venv/Scripts/python.exe -B $trial @inputs
```

离线可省略 `--node`。指定时只读取唯一 SW 2024 worker 的 templates 并检查本机文件。脚本不采用该节点的工作区、启动配置或其他 worker。使用切除孔和 25 mm 左边框规划。

获准实测后，在已解锁的本机桌面用 `cadmcp doctor --sw-existing 2024` 核对唯一实例。把原样取得的 pid、started、revision 分别赋给下列变量，再执行一次。

```powershell
.venv/Scripts/python.exe -B $trial @inputs --apply --pid $swPid --started $swStarted --revision $swRevision
```

脚本取得本机 CAD 独占锁，检查进程身份、空闲、零文档和内存余量。仅附着原实例，绝不启动或退出 SW。执行期间不要操作桌面或手工打开文件。每次执行在 `.cache/sw2024-trial-project/trial-*` 下新建一个隔离会话，同一队列同步调用一次 `cad_draw_parallel`。只允许关闭本批工作区内可唯一识别的已保存零件和图纸。

复查返回的 directory。以 `result.json` 的 ok、`after.json` 的同一进程和零文档、`verified` 的原生件及 PDF 摘要为准。另存输入、预检、队列和校验结果。只供评审，禁止投产或采购。失败或中断保留现场，特别是已有 `admission.json` 却缺最终结果时，先核查工作区、项目回执和原实例，不自动重跑或清理。

#### 试板 STEP 实体复核

脚本按归并后的图号分别重建设计实体，使用项目的 `step` 可选依赖。默认离线只预检，`step_checks` 中的 planned 表示名义几何可重建，未打开任何 SW 文件。unavailable 表示缺少依赖，指定执行时会在连接前停止。以下范围之外标为 unsupported，保留未核实原因。

- `nominal_plate` 覆盖直角矩形拉伸板，可无孔，或有不碰边、不相交的顶面/底面普通圆通孔及间隙孔。允许至多一个顶面、沿 +Y 单端开口的圆底盲槽。排除凸台、倒角、圆角、螺纹及沉孔。
- `stepped_plate` 仅覆盖独立重建器认可的多边形板，含自底面切入且覆盖整宽的台阶。可带符合该重建器约束的孔槽、竖棱圆角和顶面开口盲槽。比较限于名义实体，螺纹只看底孔，材料、尺寸公差和强度另行核实。

执行时先写入 `step_plan.json` 和 `step/*.nominal.step`。队列通过后逐件从原实例只读复开独立的单构型 SLDPRT，检查图号、活动构型、文件摘要及未保存状态，导出同目录的 `*.saved.step`。不做自动配准，按零件坐标比较两个单实体。逐件回执 `*.receipt.json` 中 difference.added 表示原生导出件多料，removed 表示缺料。两向都无差块且体积守恒方可通过。可将槽横移 1 mm 做等体积反例，确认两向差块都能拦住。

以最终 `result.json` 的每件 verified 和 `step_all_verified` 区分复核范围。即使脚本 ok 为真，仍可能有未支持的零件。只要存在 unsupported，整批 STEP 核实标志就为假。已列入计划的零件如复开异常、导出无效或几何不符，立即失败并保留已写证据。

### 双层沉槽试板

用 `cad_rebuild_recessed_plate` 返回的 `uses` 生成单实例试画计划。比较计划、实际草图和复开实体。第一道宽槽从顶面往内切指定深度，第二道窄槽从实测的共面肩部切穿余厚。两道草图端心相同，宽度不同。端心距不含两端半圆。检查两轴方向的试板并用切角边作为坐标基准。每孔两层各有两个端弧，每个端弧须在其上下边界回读。确认 A-A 剖面在下层无剖面线，槽肩两侧有实料。

宽槽数量、宽度、端心距和深度由一根顶视图引线表示。检查原生引线所指圆弧、窄槽引线及坐标尺寸，打印时核对中文和设计栏 AI。第一张图保存复开后再导出 STEP，双向差集为空后检查肩面、槽壁、圆孔及数量。复测时分别漏切一个宽槽、改一处槽深、平移一个端弧、漏加工一个小孔，均不得判为原件相符。记录 `saved_slots`、`saved_bores` 和 `measurement_faces_merged`。离线 `planned` 并不证明 SW 实机验证通过，底孔几何也不证明攻牙合格。

### 将沉槽试板放回原装配复核

已有 `cad_rebuild_recessed_plate` 输入、原始 STEP 和包含 `revised` 复开校验的报告时，用 `--source-policy policy.yaml` 指定只读范围。每个要比对的试件传一组 `--recessed-source request.json report.json`。策略用 `read_allow` 逐一列出本机原件。使用原请求中的位姿，勿对已配准副本再次变换。示例为离线运行。

```powershell
.venv/Scripts/python.exe -B scripts/win/sw2024_trial_project.py --project Review --uses uses.json --source-policy policy.yaml --recessed-source request.json report.json
```

检查 `step_checks` 里对应试件的 `assembly_reference`。来源摘要、请求及报告、重算规格、装配变换和试画任务均须一致。预检只产生 `nominal_difference`，`verified` 保持为假。按上文单实例流程完成实机复开后，检查 `saved_difference` 及两向差集。外部证据不符须阻止通过，原请求中质量、孔深和用途待核项继续保留。被列入队列的其他试件不自动获得外部原档证明。

### 已获授权的内存退出测试

在独立可恢复的试装目录保存文件及摘要。使用绑定进程的 `project_memory` 采样，再用 `require_document_headroom` 等待余量。检查失败报告的 `pinned_cleanup` 和容量报告的 `standalone_client_memory.last_pinned_cleanup`。清理测量不得重置单步峰值。未经许可不关闭桌面应用。

测试控制器应核实本机 CAD 所有权、文件摘要、无未完成写入以及独立恢复能力。退出项目作用域后，仅对同一身份、二次核验仍空闲且内存等待失败的目标调用适配器 `exit_idle_after_pressure(expected, pressure, authorized=True)`。默认不允许退出。须保留同一客户端在清理前、清理后、等待结束时的三次 SW 提交量采样。内存已恢复时返回 memory_recovered。进程句柄未确认退出时不得拉起新实例。接口仅供本机控制器显式调用，普通 MCP 请求不会隐式退出。原进程绑定的队列恢复票据仍限定原进程。

项目全部完成后，若用户允许清理无效时退出，可在持有本机 CAD 所有权且确认无后续写入的本机控制器中显式调用 `cadmcp.gateway.project_retention.exit_after_completed_batches`。依次传入适配器、原进程身份、同项目上一批与最新一批的完整返回值，并显式指定 `authorized=True` 和每批提交内存净增长门槛 `minimum_mb`。使用最近两次独立完成的记录，禁止传入暂停或仍待同进程续跑的项目。两批均需有已核验的原生文件、审查证据、交付通过记录和至少两次未能降低累计提交量的清理。只计算当前运行中由 SW 内存增长触发的清理（commit_samples.sw_cleanup），不借用续跑前或仅客户端触发的清理。还要确认 SW 句柄数增长。仅当可用物理内存或可用提交额度低于适配器的 memory_reserve_mb 时才进入等待。等待 10 秒并重验空闲状态、两批文件和提交量。退出前再次检查系统余量、SW 提交量、文档数及命令状态。系统余量恢复、数据缺失或 SW 占用降至门槛以下均保留实例，只允许原进程正常退出，禁止强杀和自动重开。

### 双槽导入销的 SW 2024 单件试验

用带 `pin_lead` 的双耳座请求执行离线规划。核对报告与原始请求摘要。验证无合格端部或三孔通道被阻断时，`pin_trial` 无试件步骤。若局部筛查通过，仍须读取装配阻断项，尤其是销尖偏心超过纠偏行程。

用 `cad_read_clevis_review` 的 `pin_trial` 返回的 `evidence.steps` 和当前变更号执行 `cad_build_checked`，先保持 `dry_run=true`。检查零件和依赖图各一项，设计为 AI，A3 图有 11 项轴类尺寸且技术要求列出两端锥长与端径。实际试建需按既有同实例、内存和工作区检查执行，试演设 `dry_run=false` 和 `rehearse=true`。核实回滚与原文档保持。

实机另查已保存零件的轴线、两槽位置、完整直段、两端直锥与复开 STEP，核对单页打印图的标注与技术要求。体积相同仍可能槽位错误。试改锥长后需重新编译，数值草图没有参数联动证明。两端倒角无法证明挡圈可装或承载，试件不得据此放行。

### 定深纠偏后试建双槽销

优先使用 `cad_build_lead_pin_trial`。用同一输入依次试短行程、单向导向不足、最深位置干涉及满足条件的对照。检查不合格路径没有 `pin_plan_sha256` 和夹指试建。与原文件摘要绑定的试建仅接收原始请求、计划摘要、变更号和当前单一 SW 2024 进程号。验证摘要、进程、锁屏或源文件变化时中止。默认试演回退，检查文档、检查点和实例保持。

核对保存体两锥面、包围盒、体积与重新导出的单实体 STEP。槽间距改错且体积不变也应拒绝。原生图必须仅引用该试件。PDF 需为一页 A3，可提取的图号和设计人 AI 必须在标题栏，逐项核对两端锥面说明、槽位及 11 项尺寸。合成 PDF 仅验证识别器。原生关联、界线、轮廓、版面与实机材料库仍需实机核验。
