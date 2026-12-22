# CAD-MCP 统一平台设计

从工位需求到整机出图的能力边界、实机反例和下一阶段设计见机械设计架构评审。首期规格编译和原生执行层继续沿用。

> 状态：v0.2（2026-12-09）。FreeCAD 已实机验证矩形板和嵌套装配出图，SolveSpace 已实机验证独立零件建模与改参。SolidWorks 2024 SP05 已实机验证板件、垫块、装配和空心轴建模与工程图生成、空心轴剖面及中心线回读、公差保存和纵向 A4 图框；完整改参、发布与交付验收仍在进行。Creo 待实机验证（§16）。Autodesk Inventor 的矩形板、普通圆通孔和关联工程图流程已加入 Windows 验收脚本。
> 覆盖版本：SolidWorks 2022 / 2024 / 2026，Creo 7.0 / 9.0 / 10.0
> 首期主环境：SolidWorks 2024 + Creo 10.0
> 当前调试优先覆盖 SolidWorks 和 Creo 的原生建模、改版、出图与发布验收。其他 CAD 接入在后续阶段推进。

---

## 0. 目标与非目标

**总目标：替代机械工程师的建模与出图工作**——工程师给出需求与关键决策，AI 完成零件建模、装配、工程图、BOM，工程师只做审核签字。

**目标**

0. 以"能直接交给车间加工的图纸"为验收标准，而不是"能操作 CAD"。
1. 一个 MCP 服务（`cadmcp`）供 Claude Code 和 Codex 使用。设计规格与机械工程工具共用，按目标 CAD 的能力生成原生文件。
2. 六个 CAD 版本并存，不强制升级；每个版本由独立的 Worker 进程驱动。
3. **永不破坏原始设计数据**：所有写操作在隔离工作区里进行，带版本降级保护、快照与回滚。
4. 每次操作都返回**可验证的结果**（再生错误、质量属性、干涉结果、截图），AI 能自我检查和修正。
5. 开源组件（CADapter、CREOSON、Creopyson 等）作为**可替换的参考/依赖**，而不是平台本身。

**非目标（首期）**

- 不做“从一句话生成整台设备”。首期聚焦：读取 → 参数修改 → 零部件替换 → 校验 → 出图/BOM → 保存新版本。
- 不把几百个原生 API 平铺给 AI。原生调用只作为受控的逃生通道（默认关闭）。
- 不替代 PDM/PLM，只与之对接（检出/检入、版本号）。

---

## 1. 对原方案的修正与补充

原方案方向正确（统一接口 + 双适配器 + 多版本兼容），以下几点需要修正或补强，否则会在实施中踩坑：

| # | 问题 | 本设计的处理 |
|---|------|-------------|
| 1 | 直接把 CADapter / 0xFFD / creo-mcp 当 MCP 服务挂到 AI 上，会得到三套互不一致的工具集，Skills 无法复用 | 自研统一 Gateway，开源项目只作为 Adapter 内部依赖或代码参考 |
| 2 | 同一台机器多 SolidWorks 版本时，`SldWorks.Application` 只指向最后注册的版本 | Worker 用**带版本号的 ProgID** 启动/附着（2022=`.30`，2024=`.32`，2026=`.34`），并强烈建议“一台机器/VM 只装一个 SW 大版本” |
| 3 | 单位不一致：SW API 用米/弧度，Creo 取决于模型单位 | 平台统一对外 **mm / deg / kg**，单位换算只在 Adapter 内做 |
| 4 | AI 选取面/边几乎不可靠（实体 ID 不稳定、跨版本不同） | 建立**命名基准规范**（接口平面、安装轴、连接坐标系），工具只接受命名引用，见 §6.3 |
| 5 | CAD 的 Undo 不可靠，“失败回滚”不能依赖 CAD 内部撤销 | 回滚基于**文件快照**（变更会话开始时复制），见 §7 |
| 6 | 大装配（1000–5000 件）读结构树会撑爆模型上下文、且超过客户端工具超时（Codex 默认约 60s） | 分页 + 深度限制 + 摘要返回，全量结果写入工作区文件；长操作走**异步 Job**，见 §5.4 |
| 7 | CREOSON 没有现成的干涉检查、复杂装配约束等能力 | 在 CREOSON（开源 J-Link Java 服务）中**增加自定义命令**，比另起 TOOLKIT 工程更省；只有 J-Link 做不到的才上 Object TOOLKIT C++（需核实授权） |
| 8 | 开源项目许可证/成熟度 | creo-mcp 无明确许可证 → 只读参考，不复制代码；CADapter（Apache-2.0）可引入但需锁定 commit 并做内部审计 |
| 9 | 文中引用的项目版本/测试记录尚未实机验证 | 第 1–3 周用**契约测试**在六个版本上逐项验证，结果写进能力矩阵（§9），以测试结果而非文档为准 |

---

## 1.5 核心决策：设计规格（Design IR）驱动，而不是让 AI 点 CAD

要替代画图，AI 必须能**从零**建模和出图。让 AI 逐步调用"选面→画草图→拉伸"既不稳定也无法检查。本平台改为：

```
需求 ──AI──► 设计规格 spec（JSON：参数、基体、孔、型腔、基准、装配、出图要求）
                 │
                 ├─► IR 解析（CAD 无关）：参数求值、孔标准展开、包围盒、质量估算、孔标注文字
                 ├─► 设计规则检查（CAD 无关）：孔边距、破边、盲孔深度、螺纹深度、孔距、折弯边距…
                 ├─► 出图规划（CAD 无关）：图幅/比例、投影布局、坐标尺寸、孔标注、技术要求、标题栏、明细表
                 │
                 └─► 适配器"编译"成原生操作计划 ──执行──► SolidWorks / Creo 原生模型与工程图
                                                          └─► 回读：再生错误、实测质量、尺寸数量 → 与 IR 对账
```

| 好处 | 说明 |
|------|------|
| 稳定 | 孔尺寸查标准、坐标由程序算，AI 只决定"要什么" |
| 可检查 | 建模前就能做规则检查；建模后用 CAD 实测质量与估算对账（偏差 >3% 报警） |
| 一份描述两个 CAD | 同一 spec 编译到 SW 或 Creo |
| 参数化 | `spec.parameters` 映射到 SW 全局变量和 Creo 参数。平台改参会重建依赖。Creo 可将适用的独立板厚参数绑定到原生拉伸和顶面基准。两套 CAD 的普通圆通孔组可共用一个孔径控制项，SolidWorks 用等径关系和关联直径尺寸，Creo 用模型参数、草图直径关系和参数化工程图标注。 |
| 可版本化 | spec 是 JSON，随模型一起保存，变更可 diff、可回滚 |

**代价（能力边界）**：spec 描述不了的零件 AI 就画不了。v0 覆盖：

| 类型 | 状态 |
|------|------|
| 板/块类机加工件（外形、各类孔、型腔、凸台、倒角圆角） | ✅ |
| 阶梯轴 | ✅ |
| 简单钣金（底板 + 直边折弯、展开尺寸） | ✅ |
| 标准件/外购件装配（坐标系对齐、线性阵列） | ✅ |
| 轴/套/盘盖细节：键槽、挡圈槽、退刀槽、越程槽、螺纹、齿轮轴、内孔/轮毂键槽、法兰均布孔、径向横孔、中心孔、轴端螺孔 | ✅（后加） |
| 焊接件、铸件（板块类毛坯） | ✅（后加） |
| 斜孔、型材端面加工、复杂曲面 | ❌ 按需扩展 spec |

**下一步必须做**：让工程师统计常画零件类型及占比，按占比决定 spec 扩展顺序。

**退路**：spec 覆盖不了的零件，走"打开现有模型 → 改参数/替换"或受控原生调用（`cad_native_call`，默认关闭）。

---

## 2. 总体架构

```
 ┌───────────────────────┐   ┌───────────────────────┐
 │      Claude Code      │   │       Codex CLI       │
 │  + 企业 Skills / CLAUDE.md │ │  + AGENTS.md / Skills │
 └──────────┬────────────┘   └──────────┬────────────┘
            │  MCP (stdio 本机 / Streamable HTTP 远程)
            ▼
 ┌──────────────────────────────────────────────────────┐
 │                cadmcp Gateway (Python, FastMCP)       │
 │  ┌────────────┐ ┌────────────┐ ┌───────────────────┐ │
 │  │ 统一工具层  │ │ 策略/审批   │ │ 变更会话 & 快照     │ │
 │  │ (~30 tools)│ │ Policy     │ │ ChangeSet/Snapshot │ │
 │  └─────┬──────┘ └────────────┘ └───────────────────┘ │
 │  ┌─────┴──────┐ ┌────────────┐ ┌───────────────────┐ │
 │  │ 路由/调度   │ │ 能力矩阵    │ │ 审计日志 / Job 队列 │ │
 │  │ Router     │ │ Capability │ │ Audit / Jobs      │ │
 │  └─────┬──────┘ └────────────┘ └───────────────────┘ │
 └────────┼─────────────────────────────────────────────┘
          │ Worker 协议：JSON-RPC 2.0 over HTTP（localhost 或内网 + token）
   ┌──────┴───────────────┬──────────────────────┬───────────────...
   ▼                      ▼                      ▼
 ┌──────────────┐   ┌──────────────┐      ┌──────────────┐
 │ SW Worker    │   │ SW Worker    │      │ Creo Worker  │   × 每个 CAD 会话一个
 │ ver=2024     │   │ ver=2022     │      │ ver=10.0     │
 │ SolidWorks   │   │ SolidWorks   │      │ Creopyson ──►│
 │ Adapter      │   │ Adapter      │      │ CREOSON(+ext)│
 │ (COM/pywin32)│   │ (COM/pywin32)│      │  ──► J-Link  │
 └──────┬───────┘   └──────┬───────┘      └──────┬───────┘
        ▼                  ▼                     ▼
   SOLIDWORKS 2024    SOLIDWORKS 2022         Creo 10.0
        └──────────── 工作区（本地 SSD）◄──── PDM/PLM/NAS 检出 ───┘
```

**三层职责划分**

| 层 | 职责 | 不做什么 |
|----|------|---------|
| Gateway | MCP 协议、统一工具 schema、参数校验、单位/引用规范化、路由、策略审批、变更会话、快照、审计、Job | 不直接调用任何 CAD API |
| Worker | 绑定**一个** CAD 进程（一个版本一个会话），串行执行命令，心跳上报版本/能力/状态 | 不做业务决策，不管文件版本策略 |
| Adapter | 把统一命令翻译成原生 API（SW COM / CREOSON / J-Link 扩展），返回统一结构 | 不暴露原生对象到 Worker 外 |

为什么把 Gateway 和 Worker 分进程：

- CAD COM 调用会卡死/崩溃，Worker 挂掉不影响 Gateway，可自动重启并报告；
- 同一个 Gateway 能同时连本机的 SW 2024 和远程节点上的 Creo 7；
- Worker 协议与语言无关：首期 SW Adapter 用 Python（pywin32），若遇到 COM ByRef/Variant 问题严重，可单独把 SW Worker 换成 C#/.NET 实现，Gateway 不变。

---

## 3. 部署拓扑与多版本共存

### 3.1 推荐拓扑

| 模式 | 适用 | 说明 |
|------|------|------|
| **A. 单机模式**（首期） | 工程师在自己的 Windows 工作站上跑 Claude Code/Codex | Gateway 以 stdio 启动，Worker 在同机 localhost。零网络配置 |
| **B. 节点池模式**（第 2 阶段） | 旧版本（SW 2022、Creo 7）集中在少量节点上 | 每个节点运行 `cadmcp-node`（Worker 管理器），向 Gateway 注册；Gateway 可本地也可集中部署 |

### 3.2 多版本共存规则

1. **SolidWorks：一台机器（或 VM）只装一个大版本。** 多版本共存时 COM 注册、Toolbox、插件、文件关联会互相覆盖。确需共存时，Worker 必须用带版本号的 ProgID：

   | 版本 | Revision | ProgID |
   |------|----------|--------|
   | 2022 | 30 | `SldWorks.Application.30` |
   | 2024 | 32 | `SldWorks.Application.32` |
   | 2026 | 34 | `SldWorks.Application.34` |

   并在连接后校验 `ISldWorks.RevisionNumber()` 前缀，不匹配直接拒绝。
2. **Creo：可在一台机器多版本共存**，每个 Creo 会话配一个独立 CREOSON 实例（不同端口，如 9056/9057/9058），每个 CREOSON 指向对应版本的安装目录与 J-Link。
3. **每个 Worker 一个 CAD 进程、一个命令队列**，命令严格串行。不同 Worker 之间可并行。
4. Worker 注册信息（示例）：

```yaml
# cadmcp-node.yaml
node_id: ws-mech-017
workers:
  - id: sw2024
    cad: solidworks
    version: "2024"           # 期望版本，启动后用实际 revision 校验
    progid: SldWorks.Application.32
    visible: true             # 首期可见，方便工程师旁观
    port: 7311
  - id: creo10
    cad: creo
    version: "10.0"
    creoson: { host: 127.0.0.1, port: 9058, home: "D:/creoson-creo10" }
    creo_cmd: "C:/PTC/Creo 10.0.x/Parametric/bin/parametric.bat"
    port: 7312
workspace_root: "D:/cadmcp/workspaces"
```

---

## 4. 组件设计

### 4.1 Gateway（`cadmcp`）

网关用 `gateway/server.py` 暴露 MCP 工具，`ir/` 定义零件、装配和工程图规格。工程规则与图面规划在 CAD 无关层运行，适配器执行原生操作。`changeset.py` 管理变更会话，`policy.py` 管理读写和发布权限。

| 工作类型 | 执行方式 | 结果 |
|---|---|---|
| 项目规格准备 | 多个 Agent 分工准备各部件的 PartSpec 和 DrawingSpec | 每种零件一份规格，重复件在装配中引用 |
| 批量新建 | 当前会话的 `cad_draw_parallel` 用线程池预检，由一个 CAD 写入端依次执行 | 同一工作目录中的原生零件、可选装配、工程图与审图证据 |
| 已有项目 | `cad_build_missing_drawings` 按登记装配的依赖关系补图 | 跳过已覆盖项，保留原有图纸 |
| 后台任务 | `cad_drawing_capacity`、`cad_job_status`、`cad_job_cancel` | 读取阶段、PID 和内存余量，或请求在下一操作边界停止 |

### 4.2 单个 SolidWorks 会话处理整个项目

1. 以 `cad_change_begin` 的项目、目标和变更号为边界。Agent 提交规格，执行器持有该目标的锁。在同一个 SW 实例中处理这批文件，线程池不接触 COM 对象。
2. `gateway/drawing_pool.py` 取物理可用与可提交内存中的较小值，扣除预留后按每个规划任务预算取整，并受逻辑处理器数和零件数量限制。默认预留 5120 MiB、每个规划任务 256 MiB，可通过 [Windows 节点配置](../config/node.windows.example.yaml) 中的 `project_drawing` 调整。这是线程调度估计。CAD 写入端固定一个，不根据空闲内存启动额外窗口。
3. 预检全部零件和图面，排除重复名称、错误引用及输出冲突。保存检查点后，先建零件，再按引用装配。装配需通过精确干涉检查。先在装配图写好 BOM 关联属性，再出各零件图。装配可选，当前批量新建接口支持一个装配层级。多层装配可分层登记，再用补图工具按依赖关系遍历。
4. 适配器在批次内固定 SW 进程，暂缓空闲回收重启。每项保存后卸载生成文档，避免同时驻留所有部件。每个操作边界检查内存与取消请求。停止时保留已完成内容以及检查点。不会强退正在写入的进程或终止用户的其他文档，SW 自身缓存可能继续占用内存。
5. 全部生成后执行 `cad_prepare_review`，检查原生引用、悬空标注、打印 PDF、BOM 及缺图清单。结果仅用于复核。发布仍须通过工程项目自身的审核流程。

发布前有两道硬门（`gateway/release_gates.py`）：

- **实体干涉**：每个顶层装配须对当前模型用 `cad_check_interference` 检查过，结果为零或逐项写明原因（`exemptions`）。模型一改结果失效。原因须由工程师在图纸签署里确认；含包络占位件的“零干涉”同样须签署，签署里列出占位件。导入的装配同样要查，目标查不了或检查报错的记“未检查”（签审包写明报错原因）并须签署。不超过 0.001 mm³ 的重叠忽略，项数和最大体积写进干涉记录和签审包。CAD 打开文档时生成的 `~$` 占用文件不计入摘要也不随发布带出，文件读不了则报错。不能做精确检查的目标（含模拟目标）记为“未检查”。门禁名 `interference_clear`；策略文件的 `commit_requires` 没列出时自动加上并提示，确要关闭须另写 `disable_interference_gate: true`。
- **图纸签署**：`cad_prepare_review` 生成签审包，工程师在桌面“设计审核”页或 `cadmcp design approve <项目> drawings` 打开图纸逐张签署。签署绑定将要发布的全部文件（含磁盘上的 `*.spec.json`）、规格和干涉结论，内容变化即失效；每个确认条目绑定它依据的文件和模型摘要，内容变了就重新逐条确认，并标“自上次签署后有变化”；发布时复制出的文件须与清单逐项一致，多出、缺少或变化一律拒绝。发布写入版本号和更改记录不影响签署。更改记录的批准栏只写签署人（没有签署就留空），说明默认写平台生成的“首次发布/更改：模型名”；`cad_prepare_review` 的 `change_note` 写进签审包给签署人看，签署后才印到图上（改说明即须重签）。更改说明只属于写它的那次修改，新一次修改没给说明就用默认文字。`cad_change_commit` 的 `description`、`by` 不进更改记录，只在结果和归档里记为“未经签署的说明”。设计项目件必须三道门都有效。真实 CAD 目标上带原生工程图，或带原生模型、图纸和平台规格清单以外任何文件（PDF、DXF、图片、压缩包、其他 CAD 图纸、计算书等）的发布一律须有有效签署，与有没有设计项目标记无关（没有设计项目的签 `release-<项目>` 签审包）；模拟目标默认不要求，未签署时记“图纸未经签署”。策略项 `require_drawing_signature` 只能改策略文件，没有任何工具能关。 免签的平台文件只认平台本会话登记写出的那些（规格、CAD 操作记录、大装配精简结果），不按文件名认；导入的和交付包恢复的文件一律不豁免，交付包来源记在发布清单里，续版后仍算外来件。平台写出的文件被直接改写后，生成签审包和发布都拒绝并列出文件名；改过的操作记录移到会话 `out/altered-files`，规格须重新构建。交付包来源按去版次的文件名记录。图纸规格之外的规格文件按原始字节签署。失败构建的操作记录移到工作区外；大装配的读取结果写在工作区外。引用的外部文件变了且检查持续报错时，装配记“未检查”、保留已查出的干涉项交签署人确认。

`cad_change_begin` 的 `sources` 不收工作区里的文件；发布目录里带设计项目标记或不完整的版本可以打开查看，但该会话不能再发布。其余原件照常导入（按文件系统身份比较，符号链接、大小写、`..` 绕不过）：本平台的设计在原会话里提交，已发布的项目用 `base_revision` 续版。模型、图纸和文件名不接受 `~`、`.` 开头或 `.tmp`、`.bak`、`.lock` 等临时文件名。先复制到别处再导入无法查来源，仍受上面的干涉与签署要求约束：真实目标上发布内容含导入的原生件（导入、复制、另存、续用、从交付包恢复的文件，改没改过都算）一律须有效签署。原生装配、图纸的保存引用和 `reference_map` 按同一规则检查，指向其他会话或带标记发布版本的拒收；其余工作区以外的引用在签审包列出路径和哈希，有变化即须重签。导入装配查过干涉后又报错的，模型没变时保留此前的干涉项和豁免并写明最近一次报错（没处理的干涉仍然挡发布），模型变了才记“未检查”。

### 4.2.1 保存进度和续画

每个模型或工程图构建完成后保存文件，核对非空和 SHA-256。`gateway/project_progress.py` 将已保存文件、剩余顺序、进程号和检查点写入变更目录下的临时文件，刷盘后原子替换 `project-*.json`。装配图更新零件 BOM 属性时同步核对并更新原生文件哈希。进度记录与项目模型分开保存，避免每次复制整机文件。

低内存和取消请求在操作边界生效。保持原 SW 实例和原变更会话，用相同规格及 `resume=true` 调用。只有已登记文件、规格指纹、哈希和进程号匹配时，才跳过已完成的步骤。恢复后重新做装配干涉和整批出图复核。进度记录用于当前会话内续画，不能代替断电备份或跨进程重建。

### 4.3 Adapter 接口（Python 协议）

```python
class CadAdapter(Protocol):
    # 会话
    def info(self) -> CadInfo: ...                       # 版本、SP、单位、授权模块
    def capabilities(self) -> dict[str, CapabilityLevel]: ...

    # 文档
    def open(self, path: str, readonly: bool) -> DocRef: ...
    def close(self, doc: DocRef, save: bool = False) -> None: ...
    def save_as(self, doc: DocRef, path: str, copy: bool) -> SaveResult: ...
    def file_saved_version(self, path: str) -> str: ...  # 文件最后保存的 CAD 版本

    # 读取
    def structure(self, doc: DocRef, depth: int, page: Page) -> StructureNode: ...
    def feature_tree(self, doc: DocRef, page: Page) -> list[FeatureNode]: ...
    def get_parameters(self, doc: DocRef, filter: ParamFilter) -> list[Param]: ...
    def mass_properties(self, doc: DocRef) -> MassProps: ...

    # 修改（都在变更会话内）
    def set_parameters(self, doc: DocRef, updates: list[ParamUpdate]) -> list[ParamResult]: ...
    def replace_component(self, asm: DocRef, comp: CompRef, new_path: str, all_instances: bool) -> OpResult: ...
    def insert_component(self, asm: DocRef, path: str, placement: Placement) -> CompRef: ...
    def add_mate(self, asm: DocRef, mate: MateSpec) -> OpResult: ...
    def create_part(self, spec: PartSpec) -> DocRef: ...  # 草图+特征的声明式描述

    # 验证
    def regenerate(self, doc: DocRef) -> RegenResult: ...   # 含每个失败特征的错误码
    def interference(self, asm: DocRef, opts: InterfOpts) -> list[Interference]: ...
    def clearance(self, asm: DocRef, pairs: list[CompPair], min_mm: float) -> list[Clearance]: ...

    # 输出
    def export_bom(self, asm: DocRef, opts: BomOpts) -> BomTable: ...
    def make_drawing(self, doc: DocRef, template: str, views: ViewSpec) -> DocRef: ...
    def export(self, doc: DocRef, fmt: str, path: str) -> str: ...  # step/pdf/dxf/png
    def screenshot(self, doc: DocRef, view: str) -> bytes: ...
```

所有方法：输入/输出都是平台单位（mm/deg/kg），抛出的异常统一映射为 `CadError(code, message, native_code, hint)`。

---

## 5. 统一 MCP 工具接口

### 5.1 设计原则

1. **工具数量控制在 30 个左右**，按任务而不是按 API 划分；每个工具描述写清楚“何时用 / 不要何时用”。
2. **每个工具都带 MCP 注解**：`readOnlyHint` / `destructiveHint` / `idempotentHint`，让 Claude Code / Codex 的审批机制正确生效（只读工具可放行，写工具需确认）。
3. **写操作必须在变更会话内**（`cad_change_begin` 之后），否则 Gateway 直接拒绝并提示。
4. **返回值 = 结果 + 证据**：写操作默认附带再生状态；可选附带截图。
5. **大结果分页 + 落盘**：超过阈值（如 200 条或 30KB）时返回摘要 + `artifact_path`（工作区内 JSON/CSV），AI 需要时再读。
6. 所有工具都有可选 `target` 参数（worker id，如 `sw2024`）；不传时使用当前活动目标。

### 5.2 工具清单

| 分组 | 工具 | 读/写 | 说明 |
|------|------|------|------|
| 会话 | `cad_list_targets` | R | 列出可用 Worker：CAD、版本、状态、所在节点 |
| | `cad_select_target` | R | 设置当前活动目标 |
| | `cad_get_capabilities` | R | 当前目标对每个工具的支持级别（full/partial/none）及限制说明 |
| 项目 | `cad_open` | R | 打开模型（默认只读）；返回 `doc_id`、文件保存版本、是否会被升级 |
| | `cad_clone_project` | W | 从历史项目复制到新项目（SW 用 Pack and Go；Creo 用 Save a Copy + 重命名），自动改名规则 |
| | `cad_list_open_docs` | R | 当前打开文档 |
| 变更会话 | `cad_change_begin` | W | 开始隔离变更会话，支持从已发布版本恢复规格及原生文件，返回 `change_id` |
| | `cad_change_status` | R | 当前会话已执行操作、受影响文件、再生状态 |
| | `cad_change_commit` | W | 校验通过后保存为新版本（新文件名/新修订号），可选检入 PDM |
| | `cad_change_rollback` | W | 回滚到会话开始（或某个检查点） |
| | `cad_checkpoint` | W | 会话内打检查点 |
| 读取 | `cad_get_structure` | R | 装配结构树（深度、分页、过滤：按名称/属性/是否标准件） |
| | `cad_get_features` | R | 零件特征树（含抑制状态、错误状态） |
| | `cad_get_parameters` | R | 全局变量/方程式/尺寸/自定义属性（SW）；参数/尺寸/关系（Creo）统一成 `Param` |
| | `cad_get_references` | R | 列出模型中的命名基准（接口平面/轴/坐标系），供装配与约束使用 |
| | `cad_where_used` | R | 某零件在装配中的所有实例及其约束 |
| 修改 | `cad_set_parameters` | W | 修改单个已登记模型的参数，自动再生关联装配和工程图 |
| | `cad_set_project_parameters` | W | 预检合并后的规格，使用同一检查点按依赖顺序更新多个模型及其工程图。SolidWorks 和 Creo 可批量原位改参已登记的直肩阶梯轴及独立板厚驱动的通孔矩形板，同时更新由参数驱动的零件命名坐标系及依赖它的装配配合 |
| | `cad_move_plate_holes` | W | 按孔组和规格序号修改原生孔位，重出登记的依赖模型和工程图并回读校验 |
| | `cad_replace_component` | W | 替换零部件（如换气缸/电机型号），返回失效约束列表 |
| | `cad_insert_component` | W | 插入零部件（标准件库 ID 或路径），按命名基准放置 |
| | `cad_add_constraint` | W | 添加装配约束（只接受命名引用） |
| | `cad_create_part` | W | 用声明式 PartSpec 创建零件（草图 + 拉伸/旋转/孔/阵列等） |
| | `cad_suppress` | W | 抑制/解除抑制特征或零部件 |
| 校验 | `cad_regenerate` | R* | 重建并返回所有错误/警告特征 |
| | `cad_check_interference` | R | 干涉检查（可限定组件集合，忽略螺纹/标准件配合） |
| | `cad_check_clearance` | R | 最小间隙检查 |
| | `cad_mass_properties` | R | 质量、重心、惯性 |
| | `cad_validate_design` | R | 执行企业规则（命名、属性完整性、材质、最小壁厚、标准件编码等），规则在 Gateway 中实现，跨 CAD 复用 |
| 输出 | `cad_generate_drawing` | W | 按公司模板生成工程图（视图、尺寸导入、BOM 表、标题栏属性） |
| | `cad_export_bom` | R | 从结构树 + 自定义属性生成 BOM（不依赖工程图表格），输出 CSV/XLSX |
| | `cad_export` | R | 导出 STEP/PDF/DXF/PNG 到工作区 |
| | `cad_export_release` | R | 从发布目录中的原生文件导出到当前会话，返回发布版本、源文件和成品的 SHA-256 |
| | `cad_screenshot` | R | 指定视角截图，供多模态模型目视检查 |
| 异步 | `cad_job_status` / `cad_job_cancel` | R | 查询/取消长任务 |
| 逃生 | `cad_native_call` | W | 原生 API 调用（默认关闭；仅管理员 policy 打开，且仅在变更会话内） |

\* `cad_regenerate` 会改变模型的内存状态但不落盘，归为只读+需会话。

### 5.3 关键工具 schema 示例

```jsonc
// cad_set_parameters 输入
{
  "doc_id": "d-7f3a",
  "updates": [
    { "name": "Frame_Length", "value": 1450, "unit": "mm" },
    { "name": "Frame_Width",  "value": 820,  "unit": "mm" },
    { "name": "Material",     "value": "AL6061-T6", "kind": "property" }
  ],
  "regenerate": true,
  "screenshot": "iso"          // 可选：none | iso | front | top ...
}

// 输出（统一结果信封）
{
  "ok": false,
  "change_id": "c-20261126-003",
  "applied": [
    { "name": "Frame_Length", "old": 1200, "new": 1450, "unit": "mm" },
    { "name": "Frame_Width",  "old": 800,  "new": 820,  "unit": "mm" }
  ],
  "rejected": [
    { "name": "Material", "code": "PARAM_NOT_FOUND",
      "hint": "该文档无名为 Material 的自定义属性；可用：Material_Spec, 材料" }
  ],
  "regen": {
    "status": "warnings",     // ok | warnings | errors
    "errors": [],
    "warnings": [
      { "feature": "Mounting_Plate_Hole_Pattern", "code": "SW_FEATURE_WARN_DANGLING",
        "message": "阵列参考尺寸超出板边界" }
    ]
  },
  "screenshot_path": "D:/cadmcp/workspaces/c-20261126-003/shots/0004_iso.png",
  "duration_ms": 3820,
  "target": { "id": "sw2024", "cad": "solidworks", "version": "2024 SP3" }
}
```

### 5.4 长任务（Job）

- 干涉检查、大装配打开、出图、BOM、导出 STEP 预计 > 20s 的，Gateway 立即返回：
  `{ "job_id": "j-91", "status": "running", "eta_s": 90 }`，并发送 MCP progress 通知。
- AI 用 `cad_job_status` 轮询。这样不受 Claude Code / Codex 工具超时限制。
- 后台队列在任务完成、失败或排队取消时释放执行函数，按结束顺序保留最近 50 条历史。列表查询只取摘要，按任务编号查询时还原完整 JSON 结果。单条压缩结果大于 64 KiB 时使用自动删除的系统临时文件。历史淘汰并且最后一个查询结束后关闭文件。临时目录不可写时保留压缩数据，无法编码时保留原结果。该阈值仅控制压缩结果的缓存，不限制编解码峰值或 SW 进程内存。项目断点和交付文件独立保存。
- Codex 侧仍建议在配置里调大 `tool_timeout_sec`（如 180）。

### 5.5 统一错误码

`TARGET_UNAVAILABLE`、`TARGET_BUSY`、`CAPABILITY_UNSUPPORTED`、`NO_CHANGE_SESSION`、`POLICY_DENIED`、`VERSION_DOWNGRADE_RISK`、`DOC_NOT_FOUND`、`PARAM_NOT_FOUND`、`REF_NOT_FOUND`、`REGEN_FAILED`、`CAD_TIMEOUT`、`CAD_CRASHED`、`NATIVE_ERROR`。
每个错误都带 `hint`，写给 AI 看：下一步该怎么做。

---

## 6. 统一数据模型

### 6.1 单位

对外一律 **mm、deg、kg、N、N·m、s**。Adapter 负责换算：SW API 内部是 m / rad；Creo 读取模型单位系统（mmNs、inlbs 等）后换算。参数若为无量纲或字符串，`unit` 为空。

### 6.2 参数统一

| 统一 `kind` | SolidWorks | Creo |
|------------|-----------|------|
| `global` | 全局变量（Equations Manager） | 模型参数（Parameters） |
| `dimension` | 尺寸 `D1@Sketch1@Part.SLDPRT` | 尺寸 `d12`（建议改为命名尺寸） |
| `equation` | 方程式 | 关系（Relations） |
| `property` | 自定义属性 / 配置特定属性 | 参数（字符串型，用于 BOM） |
| `config` | 配置（Configuration） | 族表实例（Family Table instance） |

### 6.3 命名引用（关键）

AI 不选面、不选边。所有装配放置与约束只接受**命名引用**：

```
<component_path>/<reference_name>
例：Frame-1/MP_Top          (机架实例 1 的顶面安装平面)
    Cylinder_SC32x50-2/AX_Rod  (气缸实例 2 的活塞杆轴线)
    Base_Plate-1/CS_Mount       (底板的安装坐标系)
```

**企业建模规范（需配套推行）**：标准件、外购件、常用机构件都要建好命名基准：

| 前缀 | 含义 |
|------|------|
| `MP_` | Mounting Plane 安装平面 |
| `AX_` | 轴线（安装轴、运动轴） |
| `CS_` | 连接坐标系（首选：一个坐标系对齐就完成定位） |
| `PT_` | 关键点 |

`cad_get_references` 会列出这些基准；没有基准的模型只能做参数修改/替换，不能可靠地新增约束——这是平台能力的硬边界，要在 Skills 中写明。

### 6.4 结构节点

```jsonc
{
  "path": "Machine-1/Frame_Asm-1/Upright-3",
  "name": "Upright", "instance": 3,
  "file": "Upright_40x40_L1450.SLDPRT",
  "type": "part",                // part | assembly
  "config": "Default",
  "suppressed": false, "virtual": false,
  "standard_part": { "code": "MIS-HFS8-4040", "source": "misumi" },  // 来自属性
  "properties": { "PartNo": "J9901-020-003", "Material": "AL6063" },
  "children_count": 0
}
```

---

## 7. 文件安全：工作区、版本保护、快照与回滚

### 7.1 工作区

```
D:/cadmcp/workspaces/<change_id>/
  ├─ src/          # 从 PDM/NAS 检出或复制的原始文件（只读）
  ├─ work/         # AI 实际修改的文件
  ├─ snapshots/    # 检查点（硬链接/复制）
  ├─ shots/        # 截图
  ├─ out/          # 导出的 BOM/工程图/STEP
  └─ changeset.jsonl  # 本会话所有操作日志
```

- 原始目录（PDM/NAS）永远只读；Gateway 拒绝对 `workspace_root` 以外的路径执行保存。
- SolidWorks 导入时保留源目录层级，按文件中保存的完整路径把已复制的装配和工程图绑定到对应工作副本。确认回写时先在暂存副本校验指向源位置的引用，之后才复制到源目录。Creo 复制到 `work/` 后设置工作目录，改版时按依赖预载实际保存的迭代。
- 发布时先复制到发布目录同卷的暂存区。SolidWorks 按原路径将包内引用绑定到最终发布目录并回读校验。Creo 从暂存区打开最新的原生迭代，按实际加载的文件核对引用。`change_report.json` 的 `release_references` 记录包内依赖、外部依赖及发生重写的文件前后 SHA-256，`native_sha256` 记录交付原生文件的 SHA-256。准备成功后将完整目录提交为发布版本。回写计划用归档前的工作文件校验和识别设计变更。
- 从发布目录导出时，平台核对源文件和记录的包内依赖。SolidWorks 和 Creo 回读实际加载的引用，再生成 PDF 或 STEP。生成成功后核对归档文件的校验和，以原子替换方式保存导出成品。

### 7.2 版本降级保护

打开前读取文件的保存版本（SW：`ISldWorks.VersionHistory`；Creo：文件头版本信息）：

| 情况 | 策略 |
|------|------|
| 文件版本 = Worker 版本 | 正常 |
| 文件版本 < Worker 版本（如 2022 文件在 2026 打开） | 默认**只读**；如要修改，必须在 policy 中允许 `allow_upgrade_save`，且只能另存为新文件，结果中显式标记 `upgraded_from: 2022` |
| 文件版本 > Worker 版本 | 返回 `VERSION_DOWNGRADE_RISK`，并推荐合适的 Worker |

**路由建议**：Gateway 自动按“文件保存版本”优先选择同版本 Worker；这就是为什么需要保留 SW 2022 / Creo 7 Worker。

### 7.3 变更会话生命周期

```
cad_change_begin(project, target)
   ├─ 检出/复制 → work/，记录源文件哈希
   └─ 快照 #0
cad_set_parameters / replace / insert ...   （每步记录到 changeset.jsonl）
cad_checkpoint  → 快照 #n（可选）
cad_regenerate / interference / validate    （提交前必须通过的检查由 policy 定义）
cad_change_commit(rev_rule)
   ├─ 保存到新文件名/新修订号（绝不覆盖 src/）
   ├─ 生成变更报告（参数前后值、替换清单、校验结果、截图）
   └─ 可选：检入 PDM 并写回修订号
cad_change_rollback(to=#k) → 释放文档 → 恢复原生文件及会话模型索引
```

检查点保留已经保存的原生改参、原生文件迭代及关联图纸。回滚后可从恢复的文件直接冷读和导出。

### 7.4 Policy 示例

```yaml
# policy.yaml
defaults:
  require_change_session_for_writes: true
  allow_upgrade_save: false
  commit_requires: [regen_ok, validate_design]
  max_open_assembly_components: 8000
tools:
  cad_native_call: { enabled: false }
  cad_change_commit:
    require_human_confirm: true      # 通过 MCP elicitation 或客户端审批
paths:
  read_allow:  ["\\\\nas01\\design\\", "D:/PDM_Vault/"]
  write_allow: ["D:/cadmcp/workspaces/"]
```

---

## 8. Adapter 实现要点

### 8.1 SolidWorks Adapter

| 能力 | 主要 API | 备注 |
|------|---------|------|
| 连接 | `win32com.client.Dispatch("SldWorks.Application.32")` / `GetActiveObject` | 用 makepy 为每个版本生成早绑定类型库；CADapter 的 typelib 方案可直接借鉴 |
| 打开/另存 | `OpenDoc6`、`Extension.SaveAs3`（`swSaveAsOptions_Copy`） | 静默模式、处理缺失引用对话框 |
| 克隆项目 | `Extension.GetPackAndGo` + `SavePackAndGo` | 支持前后缀改名 |
| 参数 | `EquationMgr`、`Parameter("D1@Sketch1")`、`CustomPropertyManager` | 注意配置特定属性 |
| 结构树 | `Configuration.GetRootComponent3` 递归 `GetChildren` | 大装配用轻化模式打开、只读属性时不解析 |
| 再生 | `ForceRebuild3`，遍历 `Feature.GetErrorCode2` | 输出失败特征清单 |
| 替换 | `AssemblyDoc.ReplaceComponents2` | 之后检查 `Mate2.Status` 找失效配合 |
| 配合 | `AssemblyDoc.AddMate5` / `CreateMate` + `SelectByID2` 命名基准 | 只用命名基准选择 |
| 干涉 | `AssemblyDoc.InterferenceDetectionManager` | 大装配走 Job |
| 质量 | `Extension.CreateMassProperty` | |
| 工程图 | `NewDocument`(模板) + `Create3rdAngleViews2`/`CreateDrawViewFromModelView3` + `InsertModelAnnotations3` | 首期只做“标准三视图+轴测+BOM 表+标题栏” |
| 截图 | `ModelView` 设置方向 + `SaveAs` PNG | |

**Python vs C# 决策**：首期 Python（与 Gateway 同语言、可复用 CADapter 代码）。若契约测试中 ByRef 输出参数、`SelectByID2` 回调、事件等问题超过可接受范围，再把 SW Worker 用 C#（.NET Framework 4.8 + 对应版本 interop dll）重写——Worker 协议不变。

### 8.2 Creo Adapter

```
Creo Worker (Python)
   └─ Creopyson ──HTTP JSON──► CREOSON server ──J-Link──► Creo
                                   └─ 企业扩展命令（Java，J-Link）
```

| 能力 | 实现 | 备注 |
|------|------|------|
| 打开/保存/复制 | CREOSON `file` 命令组 | `creo_set_creo_version`：Creo 7 需显式设置 |
| 参数/尺寸 | `parameter`、`dimension` 命令组 | 建议模板中尺寸命名化 |
| 关系 | `file` / `relations` 相关命令 | |
| 族表 | `familytable` 命令组 | 对应统一 `config` |
| 结构/BOM | `bom` 命令组 + 参数 | |
| 再生 | `file_regenerate` | 失败特征需扩展命令读取详细状态 |
| 装配 | `file_assemble`（含约束） | 复杂约束走扩展 |
| 质量 | `file_massprops` | |
| 工程图 | `drawing` 命令组 | 首期：模板 + 一般视图 + 投影视图 + 表格 |
| **干涉/间隙** | **扩展命令**：J-Link `pfcInterference` 全局干涉评估 | CREOSON 原生没有 |
| **特征失败详情** | **扩展命令** | |
| 截图 | `interface_export_image` | |

**⚠ 从零建模是 Creo 侧最大风险**：J-Link / CREOSON 不能直接创建草图特征。三个选项：

| 方案 | 能力 | 成本 |
|------|------|------|
| A. TOOLKIT 授权（元素树 `ProFeatureCreate`） | 完整 | 需购买授权、C/C++ 开发 |
| B. 起始件 + UDF 库 + J-Link 放置 UDF（`compile.py` 已按此编译） | 板件/轴类够用 | 需 Creo 工程师一次性建 UDF 库 |
| C. Mapkey/Trail 回放 | 脆弱 | 不推荐 |

建议：先确认是否已有 TOOLKIT 授权；没有则走 B。首期 Creo 侧以"打开现有模型→改参数→再生→BOM/导出"为主。

**扩展 CREOSON 的方式**：CREOSON 是开源 Java（基于 J-Link），按它的 command handler 结构新增 `cadmcp_*` 命令，打成企业内部分支包，**每个 Creo 版本分别编译测试**（J-Link jar 随版本变化）。J-Link 做不到的（个别高级几何/出图功能），再评估 Object TOOLKIT C++ 及其授权成本。

---

## 9. 能力矩阵与版本兼容

能力矩阵由**契约测试自动生成**，不是手写的期望值：

```yaml
# capabilities.generated.yaml （示意，值来自测试结果）
solidworks:
  "2024": { cad_set_parameters: full, cad_replace_component: full,
            cad_generate_drawing: partial, cad_check_interference: full, ... }
  "2022": { ... }
creo:
  "10.0": { cad_set_parameters: full, cad_check_interference: full(ext), ... }
  "7.0":  { cad_check_interference: partial, notes: "需 creo_set_creo_version(7)" }
```

- `cad_get_capabilities` 返回该矩阵当前目标的那一列，Skills 在执行前先查。
- 工具调用时若能力为 `none`，Gateway 直接返回 `CAPABILITY_UNSUPPORTED` + 替代方案提示，而不是让 CAD 报一个看不懂的错。

---

## 10. Claude Code / Codex 接入

### 10.1 单机（stdio）

**Claude Code**（项目级 `.mcp.json`，随仓库分发）：

```json
{
  "mcpServers": {
    "cad": {
      "command": "cadmcp",
      "args": ["serve", "--stdio", "--node-config", "D:/cadmcp/cadmcp-node.yaml"]
    }
  }
}
```

或：`claude mcp add --scope user cad -- cadmcp serve --stdio`

**Codex**（`~/.codex/config.toml`）：

```toml
[mcp_servers.cad]
command = "cadmcp"
args = ["serve", "--stdio", "--node-config", "D:/cadmcp/cadmcp-node.yaml"]
tool_timeout_sec = 180
startup_timeout_sec = 60
```

### 10.2 集中部署（Streamable HTTP）

Gateway 以 `cadmcp serve --http :8765` 运行，客户端用 URL 配置。当前鉴权为单个共享令牌（Bearer 请求头或 `/mcp/<令牌>` 路径，后者供 ChatGPT 连接器使用，见 `docs/CHATGPT.md`）；计划改为每人一个 token（便于审计到人）。

### 10.3 客户端侧指令

- 仓库根目录同时放 `CLAUDE.md` 和 `AGENTS.md`（内容相同，或 `AGENTS.md` 引用 `CLAUDE.md`），写入：永远先 `cad_change_begin`；修改后必须 `cad_regenerate` + `cad_validate_design`；不确定命名引用时先 `cad_get_references`；禁止要求用户手工选择几何。
- Skills（§11）以 `SKILL.md` 形式放在仓库 `skills/`，两个客户端都能加载。

---

## 11. MCP 与 Skills 的分工

| 层 | 内容 | 例子 |
|----|------|------|
| MCP 工具（本平台） | 软件操作，CAD 无关 | `cad_set_parameters`、`cad_check_interference` |
| 工程计算库（Python 包 `mecalc`，也作为 MCP 工具暴露） | 可验证的计算，**不靠 prompt** | 气缸推力、丝杆寿命、电机惯量比、型材挠度 |
| Skills | 工作流 + 公司规范 + 何时调用哪些工具/计算 | `machine-frame`、`fixture-design`、`design-review` |
| 知识库/RAG | 历史设备、标准件库、选型手册 | 供 Skills 检索 |

建议把工程计算暴露为第二个小 MCP 服务 `mecalc`（`calc_cylinder_force`、`calc_ballscrew_life`、`calc_servo_sizing`、`calc_beam_deflection`……），与 CAD 无关、无需 Windows，可单元测试，也方便工程师单独审核公式。

---

## 12. 测试策略

1. **契约测试（每个 CAD 版本一套环境）**：同一组测试用例（`tests/contract/`）对 6 个 Worker 逐一运行，输出能力矩阵。用例针对统一工具，而非原生 API。
2. **金样模型**：准备 3 套公司真实模型（单工位夹具 / 上下料机构 / 整机），每套在 SW 和 Creo 各一份（如有），并为每个版本保存一份“该版本原生保存”的副本，用来测版本保护逻辑。
3. **结果断言**：核对质量属性（容差 0.1%）、包围盒、特征数、BOM 行数和干涉对数。商业 CAD 验收还渲染已交付的 PDF，按出图计划核对纸幅、页数和视图区可见内容，并保留 PNG 供图面复核。
4. **Mock Adapter**：Gateway、Policy、ChangeSet、Job 全部在 macOS/Linux 上用 Mock Adapter 跑 CI；只有契约测试需要 Windows + CAD。
5. **AI 端到端评测**：模型可根据 [机械制图工单](COMMERCIAL_BRIEF.md) 和 JSON Schema 独立生成规格。程序记录各次原始回复、首次通过及返工次数，商业 CAD 验收使用通过工单校核的规格，并记录失败步骤、MCP 调用次数和耗时。仍需在授权 CAD 节点覆盖其余验收任务并积累跨任务评测数据。

---

## 13. 代码仓库结构（v0.2 实际）

```
cad-mcp/
├─ src/cadmcp/
│  ├─ ir/                 # 设计规格：part / assembly / drawing 模型 + 解析（resolve、assembly_resolve）
│  ├─ expr.py             # 安全参数表达式（映射 SW 方程式 / Creo 关系）
│  ├─ standards.py        # 公制螺纹底孔、过孔、沉孔标准
│  ├─ materials.py        # 材料与密度
│  ├─ library.py + data/library.yaml   # 标准件/外购件库（带 CS_ 基准）
│  ├─ rules.py            # 设计规则（R001–R020、S005–S011、G001–G006；R020/A013：mount 特征/装配引用示例库件时 warning，设计项目展开则直接拒绝）
│  ├─ detailing/          # 出图规划 + 出图检查（D001–D008），按职责分模块
│  ├─ render_svg.py       # 工程图 SVG 预览（mock 目标 / AI 目视自检）
│  ├─ versioning.py       # SW ProgID/版本号映射、版本降级保护
│  ├─ policy.py / changeset.py         # 策略、隔离工作区、快照、回滚、不可覆盖发布
│  ├─ adapters/
│  │  ├─ base.py, native.py, mock.py
│  │  ├─ solidworks/      # compile.py（IR→原生操作，可测）+ executor.py（COM 执行）+ adapter.py
│  │  └─ creo/            # compile.py（IR→UDF 计划）+ adapter.py（Creopyson）
│  ├─ gateway/            # service.py（核心服务）+ server.py（MCP 工具，19 个）
│  └─ cli.py              # cadmcp serve / doctor
├─ examples/cylinder_station.py        # 示例：气缸推料工位（底板+立柱+安装板+气缸）
├─ skills/mechanical-drawing/SKILL.md  # AI 出图工作流
├─ scripts/win/           # Windows 安装与实机探针
├─ config/                # 节点配置、策略、Codex 配置示例
├─ tests/                 # 15 个测试（mock，无需 CAD）
├─ .mcp.json, CLAUDE.md, AGENTS.md
└─ docs/DESIGN.md, docs/WINDOWS_TEST.md
```

一期为单包结构，Worker 与 Gateway 同进程（`Target` + 锁串行化）；节点池模式时再拆为独立 Worker 进程，适配器接口不变。

## 14. 分阶段计划（替代原 90 天表）

| 阶段 | 周 | 交付 | 验收标准 |
|------|----|------|---------|
| P0 骨架 | 1–2 | core 数据模型、Gateway、Mock Adapter、ChangeSet/快照、审计；Claude Code 与 Codex 都能连上并跑通 mock | CI 全绿；两个客户端能完成 mock 的“改参数→再生→提交” |
| P1 只读 | 3–4 | SW 2024 + Creo 10：打开、结构树、参数、质量、再生、截图、BOM | 三套金样模型结构树与 BOM 和人工结果一致 |
| P2 修改 | 5–7 | 改参数、替换零部件、插入+命名基准约束、干涉（含 CREOSON 扩展） | 验收清单第 1–9 项在两个主版本通过 |
| P3 兼容 | 6–8（并行） | SW 2022/2026、Creo 7/9 契约测试 → 能力矩阵；版本保护路由 | 6 个版本能力矩阵生成；降级保护用例 100% 通过 |
| P4 输出 | 8–9 | 工程图（公司模板）、BOM 导出、`cad_validate_design` 规则 | 出图返工时间 vs 人工基线 |
| P5 Skills | 9–11 | `mecalc` + 首批 Skills（机架、夹具、气缸/电机替换、design-review） | 验收清单 12 项端到端，AI 成功率指标 |
| P6 集成 | 11–12 | PDM/Windchill 检出检入、节点池模式、推广培训 | 试点小组真实项目使用 2 周 |

---

## 15. 待确认事项

1. 每个版本的确切 SP/维护版本号（SW 2024 SPx、Creo 10.0.x.y）。
2. 是否有 PDM（SOLIDWORKS PDM / Windchill / 其他），以及 API 访问权限。
3. Creo 是否已有 TOOLKIT（Object TOOLKIT C++）授权；J-Link 是否已安装（Creo 安装时可选组件）。
4. 工作站能否装 Python 3.12 / Java，是否有网络隔离（影响 `uv` 安装与 MCP 远程模式）。
5. 现有标准件库是否已有命名基准；若无，补基准的工作量需要单独排期（这是 §6.3 的前提）。
6. Claude Code / Codex 的使用方式：工程师本机交互为主，还是需要批量/无人值守任务。

---

## 16. 实现状态（2026-11-28）

| 模块 | 状态 | 验证方式 |
|------|------|---------|
| 设计规格 IR（板件/L 形件/轴/钣金/装配/出图） | ✅ | 单元测试 |
| 孔类：螺纹/过孔/沉孔/沉头/销孔/腰型孔，内侧面（`at`） | ✅ | 单元测试 |
| 轴类：键槽（GB/T 1095/1096）、挡圈槽（GB/T 894）、退刀槽、端部倒角、配合公差 | ✅ | 单元测试 + 预览图 |
| 精度：基准、几何公差、表面粗糙度，配合面粗糙度规则 | ✅（SW 原生符号；常量缺失时退回注释并报 D019） | 单元测试 + 预览图 |
| 外购件安装接口（`mount`）与装配接口校验（A003/A004） | ✅ | 单元测试 |
| 选型计算 `cad_calc`（气缸、伺服+丝杠/同步带、螺栓组），计算书随版本归档 | ✅ | 单元测试 |
| 规则检查、出图规划（GB 第一角、优先 1:1 与 A4/A3、坐标尺寸、分布圆、孔标注、轴类断面图、文字重叠 D009、缺视图 D010） | ✅ | 单元测试 + 预览图人工检查 |
| 变更会话、快照回滚、不可覆盖发布、提交门禁、关联重建 | ✅ | 单元测试 |
| MCP 服务（stdio / HTTP，20 个工具，读写注解） | ✅ | stdio 实测 |
| Claude Code 端到端（自然语言 → spec → 出图 → 发布） | ✅（mock） | `claude -p` + Sonnet |
| SolidWorks 编译器（IR → 原生操作计划） | ✅ | 单元测试 |
| SolidWorks COM 执行器（零件/装配/工程图） | ⚠ 已编写，未实机运行；假 COM 对象跑通全流程、核对参数个数 | 待 `scripts/win/probe_sw.py` |
| 缺失标准件模型时的包络块占位 | ✅ | 假 COM 测试 |
| Creo 适配器（打开/参数/再生/质量/导出） | ⚠ 已编写，未实机运行 | 待 `scripts/win/probe_creo.py` |
| Creo 从零建模与出图 | ⚠ TOOLKIT 插件 cadmcp_tk（`creo_toolkit/`，协议见 docs/CREO_TOOLKIT.md）已编写，未实机运行 | 待 Creo 10 实机 |
| FreeCAD 零件与 TechDraw | 拉伸类零件、原生回读、STEP 导出。TechDraw 支持矩形板圆角、圆形通孔、矩形孔阵列、等距孔列、关联尺寸和可编辑标题栏。 | FreeCAD 1.1.4 / Apple Silicon macOS，`tests/test_freecad.py` |
| FreeCAD 装配 | 原生组件链接、命名坐标系定位表达式、阵列、嵌套装配、STEP，以及包络标准件的质量与干涉标识。 | FreeCAD 1.1.4 / Apple Silicon macOS，`tests/test_freecad.py` |
| FreeCAD 装配图 | TechDraw 外链投影、实测总体尺寸、可见安装孔距、原生序号与明细表、PDF/SVG。剖视与配合标注待扩展。 | FreeCAD 1.1.4 / Apple Silicon macOS，`tests/test_freecad.py` |
| SolveSpace 零件与工程图 | 矩形及圆形拉伸件、圆形通孔、原生驱动尺寸与重算检查、经原生几何复核的多视图 SVG、DXF/PDF/SVG 原生投影和闭合 STEP。 | SolveSpace 3.3 / Apple Silicon macOS，`tests/test_solvespace.py` |
| 精确干涉检查 | FreeCAD 用原生实体相交体积。mock 用包围盒法。SolidWorks 执行器使用 InterferenceDetectionManager。 | FreeCAD 实测，SolidWorks 待实机 |
| SW 原生：断面图、轴类尺寸、草图尺寸参数化 | ⚠ 占位（非致命），待实机实现 | — |
| CI | ✅ GitHub Actions：Windows / Linux / macOS | 每次推送 |
| 焊接件、铸件 | ✅ | 单元测试 + 预览图 |
| 精度自动补全（轴承位基准/圆柱度/轴肩端面跳动、套类、盘盖止口垂直度） | ✅（标准数值待核对原文，见 WINDOWS_TEST.md） | 单元测试 + 预览图 |
| PDM 集成、节点池 | ❌ 后续阶段 | — |

## 17. CAD 接入与工程验收

各适配器共用设计规格、规则和出图方案。优先推进实际生产使用的专业机械 CAD，第一批是已有适配器的 SolidWorks 和 Creo。后续专业目标根据使用场景、原生工程图 API 和实机条件排序。开源 CAD 用于补充场景、跨软件验证和交换格式回导。

| CAD | 当前状态与接入路径 |
|-----|------------------|
| SolidWorks、Creo | 已有适配器。先在 Windows 实机验证板件、轴和装配工作流，记录原生模型、工程图和重生成结果。 [实机测试手册](WINDOWS_TEST.md) |
| Autodesk Inventor | 已实现板件、坐标系约束装配、关联工程图、明细表及实体干涉接口。已纳入商业 CAD 验收脚本，待有许可证的 Windows 实机验收。 [Inventor 验收步骤](WINDOWS_TEST.md#autodesk-inventor) |
| Solid Edge | Windows COM 适配器支持公制矩形板、有序拉伸、普通圆通孔及板厚和孔径编辑。直肩台阶轴及单一同轴通孔采用原生有序回转。MCP 编辑后复测圆柱面、轴向范围与体积。嵌套 `.asm` 支持阵列、旋转、原生固定约束、位姿回读与实体干涉。板件 `.dft` 含关联尺寸和孔标注。轴类 `.dft` 支持全长主视、轴线和关联轴段尺寸，轴套增加原生纵剖、剖面线与关联内径。配合偏差来自共享 GB/T 表，刷新时按当前标称直径重算尺寸后缀。装配 `.dft` 含关联投影、总体尺寸、顶层明细表、序号气泡和原生主视全剖。发布时在图纸副本中更新标题栏和可编辑修订表，回读检查标注和搬移后的引用。图纸可刷新和导出 PDF。授权节点实机验收待完成。 [Solid Edge 验收步骤](WINDOWS_TEST.md#siemens-solid-edge) |
| Siemens NX | 已接入 NX Open 批处理运行器，实现公制板件及贯穿孔、直阶梯轴及单个同轴通孔、原生参数改动、带固定和刚性组约束的嵌套装配、实体干涉检查及 STEP 导出。板件、直肩轴及装配总图支持独立工程图、关联尺寸、归档回读和 PDF 导出。直肩实心轴支持原生断开视图并标注实长。空心轴支持全长纵剖，按实际剖切边校验整个孔壁和关联孔径标注。轴图支持关联中心线和配合偏差。装配图包含一级明细表和关联实例的序号。发布在图纸副本上更新标题栏及原生修订表，重新打开核对可编辑性和原有标注。已纳入商业 CAD 的 MCP 验收脚本，授权 NX 节点验收待完成。 [NX 验收步骤](WINDOWS_TEST.md#siemens-nx) |
| CATIA V5 | Windows CAA Automation 适配器支持矩形板及普通圆通孔、原生改参、零件发布与 STEP。新板件用固定的左下板角与水平、竖直边约束控制长宽。改长宽时核对同一次操作中的孔位与实体尺寸。关联工程图更新后若视图越出纸面，保留上一份工作图并拦截 PDF 导出。旧版未固定板角的板件仍支持厚度及孔参数编辑。Hole 定位草图从两条板边控制孔位，俯视图可标关联距离和板角零点。普通圆通孔可生成关联孔径及数量标注。刷新逐项校核标注和模型值。完整板件图可发布，暂存图写入版本标题和可编辑修订表并导出 PDF，再用搬移副本验证原生引用。继续改版时，成功刷新后的工作图回到审阅状态。旧版草图圆孔及无板边约束的 Hole 仍可读取和编辑。`.CATProduct` 支持嵌套装配、阵列、原生固定约束、归档引用校验和 DMU Clash。装配审阅图支持带原生编号参数的圆圈序号，冷打开后核对明细表对应行，并根据装配中矩形板的实测尺寸和位姿定位及复核主视图引线。没有可用引线的件号由 D012 报告。仰视图镜像 X 基准、装配发布所需的关联总体尺寸、以及精确 B-rep 干涉检测仍待实现。授权 Windows 实机验收待完成。 [CATIA 验收步骤](WINDOWS_TEST.md#catia-v5) · [Dassault CAA](https://www.3ds.com/support/documentation/developer-guides) |
| Onshape、Autodesk Fusion | 候选。验证 Onshape 的图纸与文档版本联动。Fusion 的工程图创建 API 处于预览，需单独验证制图操作后再承诺支持。 [Onshape Drawings API](https://onshape-public.github.io/docs/api-adv/drawings/)、[Fusion DrawingManager](https://help.autodesk.com/cloudhelp/ENU/Fusion-360-API/files/drawing_DrawingManager_createDrawing.htm) |
| FreeCAD | 已实测矩形板出图、嵌套装配和装配图、实体干涉、打印导出与归档回读。待扩展沉孔剖视、轴类和装配剖视。 [FreeCAD 开源仓库](https://github.com/FreeCAD/FreeCAD) |
| SolveSpace | 已验证原生约束、尺寸修改、加工件工程图和 STEP 交换。待扩展装配链接、圆角剖视和更多特征。 [SolveSpace](https://github.com/solvespace/solvespace) |
| LibreCAD | 开源候选。先核对 DXF 图层、线型、原生尺寸和纸面交付。 [LibreCAD](https://github.com/LibreCAD/LibreCAD) |

FreeCAD 1.1.4 的安装板样件已通过 MCP stdio 完成建模、出图、改孔位、发布与原生回读。原生验收核对了孔径、孔位、节距、隐藏线和中心线。另在 FreeCAD 中直接平移发布副本的孔草图，确认图上关联尺寸从 64 mm 更新到 66 mm，并以 TechDraw 导出的 SVG 复查了样件排版。

FreeCAD 1.1.4 的定位工装样件已通过 MCP stdio 验收，覆盖零件建模、嵌套装配、改参、干涉检查、回滚和发布回读。定位销在通孔内时包围盒重叠，实体相交体积为零。定位销移入板材后，实测相交约 628.3 mm³。将整套发布文件移到另一目录后，顶层和子装配均使用搬移后的组件路径，组件在 FreeCAD 图窗中默认可见。在 FreeCAD 原生文档中将命名基准沿 X 轴移动 2 mm 后，定位销随之移动 2 mm。发布的 STEP 回导为四个实体。

定位工装的装配图已通过 MCP stdio 出图、改参、回滚、发布 A 版和 PDF/SVG 导出。四个原生视图回读总体尺寸 60 × 40 × 34 mm。紧固件数量在明细表中按规格变更从 2 更新到 1，回滚后恢复到 2。另在原生文档内移动紧固件 4 mm，图上引线端点同步移动 4 mm。编辑原生明细表的序号单元格会更新图上序号。A4 打印预览已核对投影、尺寸、中文明细表及更改记录。安装底座样件另核对原生孔距从 90 mm 改到 86 mm。

量规安装板在真实 MCP stdio 中接入 SolveSpace 3.3 和 FreeCAD 1.1.4。SolveSpace 从同一份规格生成带五个通孔的原生零件，将外形宽度从 96 mm 改到 102 mm 并更新标注图。发布件在两种 CAD 中测得相同的 102 × 56 × 9 mm 和约 48,790.928 mm³。实际发布的 STEP 在 FreeCAD 中回导为一个有效闭合实体。另验收了发布副本的原生尺寸修改、四孔孔径联动及孔破边时保留原文件。A3 打印页已检查孔径、坐标尺寸、标题栏和发布记录。

每个目标按实机证据逐项声明能力。选真实需求的板件、轴类和带外购件的装配，由 AI 从需求完成建模、出图、改版和归档。验收记录包含以下证据。

1. 原生文件可在声明的版本中打开、编辑并重新生成。核对实测外形、质量、特征和装配接口。
2. 工程图能随设计变更更新。核对投影方向、必要视图、尺寸、公差、标题栏、BOM、悬空标注和打印效果。
3. 发布文件可在独立工作区回读，变更过程可回滚。记录车间使用反馈、工程师返工项和人工制图基线。
