# CAD-MCP 适配器 SDK

第三方 CAD 或国产 CAD 实现一个适配器就能接入 CAD-MCP。接入后，这个 CAD 自动拥有平台的全部能力：
MCP 工具、REST API、设计规格、规则检查、出图规划、学习功能和统一操作。适配器只负责“翻译”，
即把平台已经算好的几何和出图规划转成这个 CAD 的原生 API 调用。

SDK 属于标准接口 v1（见 [INTERFACE.md](INTERFACE.md)），按语义化版本管理。**目前 SDK 整体是实验性**
（接口 v1.4 起：还没有 SolidWorks 或 Creo 真机证据），真机验证前下面三条可能调整，调整会升次版本并记在
[`interface/v1/CHANGELOG.md`](../interface/v1/CHANGELOG.md)；某个方法验证后登记为稳定，才由 `tests/test_interface.py` 按这三条拦截：

- v1 内 `cadmcp.sdk` 导出的名字只加不删；
- 不会给 `CadAdapter` 新增必需方法；
- 必需方法和可选方法的签名都不改。

`interface/v1/interface.json` 的 `sdk` 段列出全部方法和签名，`stability.stable` 列出已稳定的元素。

## 五步接入

1. **复制模板** [`examples/adapter_template/`](../examples/adapter_template/)，改包名、入口点名和类名。
2. **实现必需方法**（其中 `build_part` 和 `build_drawing` 是接入最低要求，必须真正实现）：`info`、`capabilities`、`file_version`、`build_part`、`build_assembly`、`build_drawing`、
   `open`、`regenerate`、`export`。还没做的方法先抛 `CadError(CAPABILITY_UNSUPPORTED, ...)`。
3. **如实声明能力**：`capabilities()` 对每个标准能力项给出等级 `full`、`partial` 或 `none`（能力项见 `cadmcp.sdk.CAPABILITIES`）。
   每接通一项，就把对应项从 `none` 改上来。
4. **登记入口点**（pyproject.toml）：
   ```toml
   [project.entry-points."cadmcp.adapters"]
   my-cad = "my_cad_adapter.adapter:MyCadAdapter"
   ```
   把这个包装到运行 cadmcp 的同一个 Python 环境，然后在节点配置里引用它：
   ```yaml
   workers:
     - id: mycad-2025
       adapter: my-cad            # 或直接写 my_cad_adapter.adapter:MyCadAdapter
       version: "2025"
       options: {visible: false}  # 原样作为关键字参数传给构造函数 MyCadAdapter(version, **options)
   ```
   入口点指向函数也可以，此时平台调用 `函数(整段 worker 配置)`，函数返回适配器实例。
5. **跑契约测试**：
   ```bash
   cadmcp adapter check my-cad --version 2025           # 真机：会真的建模、出图、导出
   cadmcp adapter check my-cad --version 2025 --static  # 只检查声明，不启动建模
   ```
   也可以写进自己的测试（模板已带 `tests/test_contract.py`）：
   ```python
   from cadmcp.sdk import check_adapter
   def test_contract(tmp_path):
       report = check_adapter(lambda: MyCadAdapter("2025"), tmp_path)
       assert report.ok, report.text()
   ```

## 契约测试查什么

**接入最低要求**：至少能从 spec 建板类零件（`build_part.extrude`）并出工程图（`build_drawing`），而且两项都要在契约测试里实际跑通。
不满足就判为不合格——一个把所有能力都声明成“不支持”的适配器，虽然声明和行为一致，也不算接入成功。
模板原样就是这种状态，所以模板自带的测试一开始就失败，实现第 3、5 步之后才会通过。

**验收厂商适配器时看报告第二行**，例如：
`支持 12/20 项能力；实际跑通 6 项（build_part.extrude：建模、…）；跳过 0 项`。
重点确认三件事：支持了多少项能力；建模、出图、导出这几项是“实际跑通”，而不是被跳过；没有用 `--static` 跑（加了 `--static` 只核对声明，不实际建模，不能作为验收依据）。

除最低要求外，契约测试查的是**声明和行为是否一致**。声明支持的能力必须真能用，结果也要符合约定；
声明不支持（`none`）的能力被调用时必须抛 `CAPABILITY_UNSUPPORTED`，不能崩溃，也不能静默返回成功。
建模和出图走的是平台的完整服务流程，和 MCP、REST 实际调用时完全一样。

| 检查 | 要求 |
|---|---|
| 接入最低要求 | 零件建模和出图两项都声明支持，并且在本次测试里实际跑通 |
| `info()` | 包含非空的 `cad` 和 `version`，且与实例属性一致 |
| `ext` | 给出 part、assembly、drawing 的扩展名，以 `.` 开头且互不相同 |
| `capabilities()` | 只用标准能力项，等级只能是 full、partial、none。平台以后新增的能力项，老适配器没声明的按 none 处理，不算违约 |
| `file_version()` | 不认识的文件返回 `None`，不能抛异常或猜版本；自己生成的文件要能认出来 |
| 板类零件（`build_part.extrude`） | 100×60×20 的板，带一个孔：文件存在、扩展名对、重建无错；如果返回了实测包围盒，误差不超过 0.5 mm |
| 轴类零件（`build_part.shaft`） | 两段台阶轴 |
| 装配（`build_assembly`） | 由上面的板和轴组成的装配 |
| 出图（`build_drawing`） | 板的工程图 |
| `inspect()` | 返回结构要符合统一文档模型 `DocumentInfo`。声明了 `set_parameters_existing` 时必须实现 |
| `export.step` / `pdf` / `dxf` / `svg` | 导出的文件存在且非空 |
| 错误码 | 抛出的 `CadError.code` 必须在标准错误码表里 |

平台内置的 mock 适配器在 `tests/test_sdk.py` 里跑同一套检查。这套检查上线时就查出 mock 声明了 `export.pdf` 却导不出 PDF，
还查出 FreeCAD 和 SolveSpace 用了未登记的能力项 `export.svg`，两处都已修复。

## 写适配器的原则

- **只翻译，不加工程规则**。平台把 spec 解析成 `ResolvedPart` 或 `ResolvedAssembly`，所有几何都已求值，单位是 mm、deg、kg；
  `DrawingPlan` 里视图、比例、尺寸、公差、粗糙度、技术要求和标题栏都已规划好。
  新的工程知识应该放进平台的 CAD 无关层（`ir/`、`rules`、`detailing`），这样所有 CAD 都能用上。
- **只从 `cadmcp.sdk` 导入**。其他平台内部模块随时可能改动。
- **装配按命名坐标系定位**（`CS_*`）。组件的变换矩阵已经算好。
- **出错抛 `CadError`，给出 `hint`**。`hint` 写给调用方看，告诉它下一步该怎么做；CAD 原生的报错信息放进 `native_code`。
- **只读回读不能修改文件**：`inspect`、`read_native`、`learn_survey` 都不保存，打开过的文档要关掉（参考 SolidWorks 适配器的 `_close_opened_documents`）。
- **长时间批量运行要控内存**：区分系统提交余量与可用物理内存，保存后释放自建文档和句柄。桌面实例持续复用。SolidWorks 的 `recycle_memory_mb` 仅用于独占、受限的后台进程，项目锁定期间禁止主动重启。

## 可选方法

`cadmcp.sdk.OPTIONAL_METHODS` 列出全部可选方法，每个都有默认实现：不支持就返回 None 或抛 `CAPABILITY_UNSUPPORTED`。常用的几项：

| 方法 | 实现后可用的功能 |
|---|---|
| `inspect` + `apply_edits` | `cad_doc_read`、`cad_doc_set`，即改现有文件（`set_parameters_existing`） |
| `read_native` / `learn_survey` | 原生回读、学习现有项目（`native_readback`） |
| `references` / `where_used` | 改共用件时自动更新引用它的装配和工程图 |
| `measure_interference` | 实体干涉检查（`interference.exact`） |
| `has_library_item` / `library_path` | 标准件、外购件用 CAD 原生模型；没有时平台生成包络块占位 |
