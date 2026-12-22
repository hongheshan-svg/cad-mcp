# 学习现有 SolidWorks / Creo 项目

让平台从公司现有项目里学会“我们一贯怎么画、怎么设计”，经人工确认后生效。

## 学什么

| 类别 | 内容 | 生效方式 |
|---|---|---|
| 出图习惯 | 未注尺寸公差、未注几何公差 | **自动**：`cad_build_drawing` 时 spec 没写就用它 |
| | 常用粗糙度 Ra、配合/公差带、公差标注方式、常用比例、各尺寸段常用图幅 | AI 参考 |
| 技术要求 | 反复出现的技术要求原文 | AI 参考（按零件类型取舍，不自动加） |
| 标题栏 | 几乎所有文件都填同一值的属性（公司名、审核人…） | **自动**：作为标题栏默认值；“审核/批准/设计”映射到平台字段，其余写成图纸自定义属性供模板 `$PRP` 链接 |
| 设计惯例 | 常用材料、热处理/表面处理、倒角 C、圆角 R、零件编号格式 | AI 参考 |
| 标准件/外购件 | 多个装配里重复出现、名字像标准号或外购品牌的零件 | **自动**：并入 `cad_search_library`（origin=learned） |
| 相似件 | 每个零件/装配的尺寸、材料、名称、特征、配套图纸 | `cad_find_similar` 直接可用（只是检索，不需要确认） |

## 数据来源

- **原生文件**（`.SLDPRT/.SLDASM/.SLDDRW`、`.prt/.asm/.drw`，Creo 多迭代只取最新）：在 Windows 上用真 CAD **只读**打开，
  回读特征、尺寸、属性、材料、质量、组件；工程图另读图纸页（图幅、比例、模板）、视图、尺寸公差与配合代号、注释。
  每个文件读完即关闭。长期批次使用 [SolidWorks 专用后台节点](WINDOWS_TEST.md#solidworks-后台批次内存保护)，在文件之间保存进度并按使用量或处理数量回收实例。进程内存硬上限和主机预留分别保护单次重任务与整机可用内存。
- **PDF / DXF / STEP**：离线解析，任何电脑都能跑（PDF 读文字与图幅；DXF 读文字、尺寸、图框范围；STEP 读产品名和近似包围盒）。
  扫描版 PDF（图片）没有文字，只能得到图幅。

## 步骤

```powershell
# 1. 扫描（可中断，重跑只扫新增或改过的文件）。--target 指定读原生文件用的 CAD 目标（node.yaml 里的 id）
uv run cadmcp learn scan D:\项目\2024 D:\项目\2025 --node-config D:\cadmcp\node.yaml --target sw2026 --target creo10
#    先试 20 个：加 --limit 20；只扫 PDF：--only pdf（不需要 --target）
# 2. 统计出草案（不生效）
uv run cadmcp learn draft --node-config D:\cadmcp\node.yaml
# 3. 打开 learned\report.md 看统计；在 learned\draft.yaml 把要采用的条目改成 enabled: true，然后
uv run cadmcp learn approve --node-config D:\cadmcp\node.yaml --by 王工
#    或直接按 id 确认：--ids drawing.general_tolerance,title_block.公司
# 撤销：uv run cadmcp learn revoke drawing.general_tolerance --node-config ...   进度：uv run cadmcp learn status ...
```

扫描真 CAD 时不能同时开着 MCP 服务（一台电脑只允许一个进程驱动 CAD），先退出托盘程序或 MCP 客户端。

结果目录默认是工作区旁的 `learned\`（`workspace_root` 的上一级），可在 node.yaml 用 `learn_dir` 指定，
多个节点共用一份时放到共享盘：

```
learned/
  corpus/records.jsonl   每个文件一条扫描记录（续扫依据）
  draft.yaml             草案：每条带支持度（support/of）和例子文件，enabled 默认 false
  report.md              给人看的统计报告
  conventions.yaml       已确认、生效的条目
  index.json             相似件索引
```

重新扫描、重新出草案时，已确认的条目在新草案里保持勾选；`approve` 不带 `--ids` 以 draft.yaml 的勾选为准（取消勾选即撤销）。

## 标题栏版式

读采购 PDF 的标题栏、往图框里印单台用量都需要知道各格的位置和尺寸。程序只内置一套编造的示例版式；你单位的图框在本机
`<learn_dir>/title_blocks.yaml`（默认 `learned\title_blocks.yaml`）里自行量取填写，**不要提交到代码库**。
服务启动时读取，改后需重启。没有这个文件时只认示例版式，实际图纸会报标题栏无法识别并带本节提示；
格式不对则启动报错。

坐标为 `[左, 下, 右, 上]`，单位 mm，原点在纸张左下角。`label` 是该格前固定印的字样（比较时忽略空白和大小写）。
下例数值是虚构的：

```yaml
a4:                       # 横向 A4；七格都要写
  code:              {label: 图号,     label_box: [180, 42, 200, 49], value_box: [201, 42, 250, 49]}
  revision:          {label: 版本号,   label_box: [180, 35, 200, 42], value_box: [201, 35, 250, 42]}
  material:          {label: 材质,     label_box: [180, 28, 200, 35], value_box: [201, 28, 250, 35]}
  surface_treatment: {label: 表面处理, label_box: [180, 21, 200, 28], value_box: [201, 21, 250, 28]}
  mass_text:         {label: 重量,     label_box: [180, 14, 200, 21], value_box: [201, 14, 250, 21]}
  name:              {label: 名称,     label_box: [252, 28, 266, 35], value_box: [267, 28, 292, 35]}
  model:             {label: 模型名称, label_box: [252, 21, 266, 28], value_box: [267, 21, 292, 28]}
bilingual:                # 可省略：另一套图框，按 A4 横向量取，A3 随右边平移
  marks:                  # 全部对得上才认这套版式
    - {label: 材质, box: [120, 10, 140, 18]}
    - {label: 示例标识, box: [120, 20, 140, 28]}
  material:          [152, 10, 192, 18]
  surface_treatment: [154, 20, 194, 28]
  heat_treatment:    [156, 30, 196, 38]
  mass_text:         [158, 40, 198, 48]
  lower_identity:    [160, 50, 200, 58]   # 图号与名称所在的两格
  upper_identity:    [162, 60, 202, 68]
quantity:                 # 可省略：SolidWorks 出图印单台用量（QuantityLayout=GBAboveDescription）的空格
  name_cell_mm: [40, 16]  # 名称格宽、高；空格在它正上方、同宽
  cell_height_mm: 14
  text_x_mm: [3, 22, 30]  # “单台用量”、数值、pcs 距空格左边
  text_y_mm: 8            # 距空格下边
legacy_properties: [示例料号]  # 可省略：旧版 SW 文件另需补读、可按原值检索的自定义属性名
```

## AI 怎么用

- `cad_get_conventions(category?)`：设计前读一次已确认的公司习惯。
- `cad_find_similar(kind?, bbox_mm?, material?, text?)`：新零件先找相似老件；要复用就
  `cad_change_begin(project, sources=[老文件])` 后 `cad_inspect_existing` / `cad_edit_existing`。
- `cad_find_similar(kind="drawing", text="完整图号")` 返回原生工程图的路径和已读取的 `native_drawing` 证据。用图页的图幅与比例、视图比例、模型引用及孔标注位置选择正确来源。不同目录的同图号工程图按各自的路径和模型引用查验。
- 零件和装配结果中的 `drawing_layout_references` 附上实际引用该模型的原生图的纸张、投影、比例和视图类型。同一张图的其他模型引用、未解析视图及回读错误随记录提供。旧索引直接使用已有的原生读数。
- 使用 `drawing_code` 查找零件或装配时，`archive_uses` 按所选模型的确切文件路径列出已回读的历史引用方，包含直接使用的工程图、子装配和间接使用的上层装配图。`depth` 表示最短引用层数，`referenced_file` 指向对应的上一步模型。导入工作区后，用当前原生引用确认改版范围。
- `cad_search_library(include_archive=true)` 可直接查历史标准件和外购件。`source_candidates` 按源文件记录尺寸与使用该文件的装配。同名多来源时逐项核对归档、构型和安装接口。`loaded_by` 对应曾经实际加载该文件的装配，`same_basename` 对应待核的同名候选。新增回读后重建草案即可更新历史检索。
- SolidWorks 装配的 `assembly_references.unresolved_instances` 提供尚未解析的实例及 CAD 报告的 `reported_file`。有抑制读数时同时给出 `suppressed`。用完整路径定位原件并核对当前构型。`model_references` 和 `archive_uses` 只采用原生回读确认的引用。标准件和外购件的重复使用统计排除已知抑制和未解析的组件。
- 新回读记录标明 `reference_scope: active_occurrences` 时，`unresolved_references` 表示当前构型未解析的顶层活动实例，`suppressed_instances` 给出已抑制实例及可读到的组件构型。准备 BOM 和干涉复核时还要按装配层级核对引用。
- `cad_find_similar` 也可按原生工艺说明的词句检索，例如 `text="喷钼层厚20μm"` 或 `text="焊后时效处理"`。`drawing_note_references` 保留注释原文、所在工程图和实际引用模型，有已读取的标注信息时附图页、视图和标注名。复用前回查同版原图，按引线和当前装配构型核对适用范围。
- `drawing_pdf_references` 把 SolidWorks 图纸、视图实际引用的模型、同图号 PDF 放在一条记录中。已有图框比对且三份来源大小和修改时间一致时，结果包含页码、版次、材料、表面处理和重量对照。同项目目录下同完整文件基名且两张图均读到完整图号时，先列为 `revision_status: unverified` 的候选。可以从工程图、模型或 PDF 检索到这些记录。
- 对本机配置的横向 A4 生产图框（见下文“标题栏版式”），批量核对先定位图号、版次、材料、表面处理和重量的栏位标签，再读取值。图号和版次以 `SLDDRW` 实际引用的模型及标题栏属性链接为准。候选 `title_block_check` 带回仍待原生回读或发生冲突的两边字段。同版图框的工艺字段差异进入历史采购图复核资料。
- 生成复核资料时，用学习记录中的来源文件大小、修改时间及已有的 SHA-256 确认图纸、模型和采购 PDF，再保留原页供人工核对。
- 当 SolidWorks 工程图已读、所引用模型仍待回读时，也可按模型名称检索 `part` 或 `assembly`。`read_level: drawing_reference` 表示模型路径来自当时实际解析的图纸引用，`drawings` 列出对应图纸。此类记录先用于寻找生产图，尺寸和材料待原生模型回读。
- `cad_build_drawing` 返回 `learned_defaults`，列出这次自动套用了哪些公司默认值。
