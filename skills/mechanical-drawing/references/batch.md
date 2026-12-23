# 批量出图与恢复

## 归并独立试件

同模板生成多个试件时，先排除已知干涉、缺失或冲突的方案。向 `cad_plan_trial_project` 提交 project 和 uses。每个位置用唯一 source，给 quantity、原结果的 issues 以及 trial.job 内的 part、drawing。不要从失败结果提取旧规格绕过检查。试算件按图号生成稳定文件名，保留原设计标注，改签 AI 和 TRIAL。原始版次、规格或视图意图不同的同图号不能合并，数量只列在 register。备选方案分开计数，不相加采购。

仅在 preflight.status 为 compiled 且 jobs 非空时，核对 register 和模型引用，在独立变更会话将原样 jobs 交 `cad_draw_parallel`。补齐安装件与周边后复核装配、受力、制造和装拆。试件队列不构成发布依据。

### 开窗平板与切口

对无折弯平板，先核对矩形通窗、开边切口、孔和圆角是否独立。按切口成形后的实体判断圆角方向，凹根补料，凸端减料。薄板沉头锥面贯穿时按两端实径核对，不能把预孔径当成出口径。工况和有效啮合长度另查。

`cad_preflight_sw_queue` 的 `window_plate` 列出通切数量、单独处理的竖边圆角数量、沉头数量和估算质量。原图未注公差等级存疑时，先处理 D026，再进入试件队列。保留原始记录，不擅自套用默认等级。

`scripts/win/sw2024_trial_project.py` 按参数重建名义 STEP。实机保存后核对双向实体差集、直孔壁范围和沉头两端直径及方向。看 `step_checks` 的 `verified` 和 `openings_verified`。缺项或 `unsupported` 代表未验，几何一致也不能证明螺纹合格。出图模式连接时可追加 `--extra-tool cad_plan_trial_project --extra-tool cad_draw_parallel`。

## 分段取消与续画

`cad_job_cancel` 的 `cancel_requested` 只表示收到请求。用 `cad_job_status` 确认 `cancel_effective` 和最终状态。正在运行的 `cad_draw_parallel` 等当前原生操作结束，在安全边界停止。已完成工作保留。核对 `result.error.details` 的 boundary、completed、remaining、last_verified、progress 和 checkpoint。按返回的 resume 决定能否以完全相同的输入续画。首次规划阶段尚无进度时重新提交，不要强设续画。单次 CAD 调用可能仍会完成，核对返回和工作区后再决定下一步。

## 一次调用完成有依赖关系的新建任务

按本平台的参数选择运行方式。

| dry_run | rehearse | 行为 |
| --- | --- | --- |
| true | false | 默认。仅预检规格、规则及依赖，不执行 CAD |
| false | true | 在目标适配器上实际试建并按 expect 核对。成功后恢复工作区和模型登记，核对恢复后的文件摘要。返回 steps 与 trial_sha256，artifacts 为空 |
| false | false | 正式执行，成功后保留新件和图纸，仍需审图及验证 |

试建会临时写盘，保留检查点和审计记录。需要足够磁盘和内存。使用模拟适配器时估算值仍为估算。缺少 CAD 实测时，指定的实测预期不能通过。先确认试建返回 `rolled_back=true`，再决定正式执行。若恢复或摘要复核失败，保留现场，禁止自动重试。

需要先建零件，再试装和出图时，在同一变更调用 `cad_build_checked`。借鉴 [SolidCraft MCP 的批次与逐步检查](https://github.com/tangency-labs/solidcraft/blob/main/docs/mcp.md)，使用本平台已有规格、内存调度和工作区检查点。每批最多 64 步，适合一个单元。大型项目按依赖拆分，将已登记的模型留给后续批次引用。上千张同类图仍按下文队列分批保存、复核及恢复。

1. 核对目标和能力，开启隔离变更。将返回的 `change_id` 放入 `request`。按依赖顺序写 `steps`，每步的 `spec` 使用对应建模工具的完整规格，并写 `kind` 为 `part`、`assembly` 或 `drawing`。图纸设计栏统一 AI。只新建，拒绝覆盖。SW 装配步引用工作区独立零件时，每个 `file:` 实例必填 `expected_native` 摘要与构型，装配步的 `workspace_steps` 须以相同的 `file:` 相对路径为键逐一给出对应 STEP 的 `file` 绝对路径和 `sha256`。预检读取 STEP，执行时从原生构型另导出 STEP 比较双向材料差，卸载后再核对来源。含铸造毛坯联动的零件沿用单件工具。
2. 默认 `dry_run=true` 预检全部步骤的参数、依赖、规则及布局。预检不会执行原生建模，`expectation_pending=true` 表示还没有实测结论。先核对警告和工况，再用同一请求显式设 `dry_run=false`。不接受脚本或任意工具名。
3. 从独立设计计算填写可选 `expect`。零件或装配可给 `volume_mm3`、`mass_kg`、按 XYZ 排列的 `bbox_mm` 与对应绝对容差 `volume_tol_mm3`、`mass_tol_kg`、`bbox_tol_mm`。未给容差时严格比较。缺少实测值和估算值均不能通过。图纸可给 `pdf_pages`，核对本次原生图、PDF 和逐页预览的摘要。页数符合仍要复核尺寸、签名、视图和版次。
4. 预检失败时修正报错步骤。执行失败先查 `error.details.failed`、`expectation.delta` 和 `rolled_back`。回退范围为本批工作区和登记状态，已完成步骤也失效。若回退失败，保留现场，禁止重放。成功后按 `artifacts` 取原生文件和预览，执行 `cad_prepare_review`、`cad_validate`，按四原则审查。建成不代表批准生产。

读 `planned_warnings` 和省略条数。对 `workspace_steps`，按 `workspace_contacts` 逐对定位。`box_separated` 表示外包框已分离，`separated` 仍需比较实距与误差，`contact_review` 可能是贴合，`overlap` 须核实共同材料。完整性还取决于 `outside_scope`、`budget_exhausted` 和 `unresolved`。单步最多详测 256 对。明确要求无实体交叠时，在装配步给 `require_no_penetration=true`，检查不完整或发现交叠即停止。默认可生成评审件，交叠原因待核。该检查只看计划姿态，不能代替动态间隙或原生验收。

### 逐步核对批次结果

实际执行或试建后查 `report`，执行失败查 `error.details.report`。用 `change_id` 和 `checkpoint` 对照同一会话的变更日志。预检只返回计划。报告只涵盖本批新建文档，不能据此判定装配中每个实例的位姿、构型、干涉或配合均正确。

- 先看 `outcome`。正式执行为 `executed`，试建成功恢复为 `restored`，执行失败并回退为 `rolled_back`。遇到 `restore_unconfirmed` 停止重放。每步的 `sha256` 记录步骤结束时的文档摘要，回退后不能当作现存文件凭证。
- 按 `failed_step` 查 `steps`。失败步为 `failed`，直接或间接依赖它而未执行的步骤为 `blocked`，其余未执行步骤为 `not_run`。若在最终摘要复查时才发现文件变化，已完成的下游步骤仍标为 `completed`，并以 `affected_by` 指向失败步。批次级失败时可没有失败步。
- 模型的 `cad` 为有效原生回读，`estimate` 为规格预估，`unverified` 列出无有效回读的指标。装配只有 `bbox_bounds_mm` 时保留各轴最小、最大坐标，不能直接充当 `bbox_mm` 尺寸预期的回读。质量覆盖开启或回读明确为未知时，质量预期不能通过。图纸页数单列在 `build_snapshot`。
- `delta_from_estimate` 和 `delta_from_expected` 分别用实测减去规格预估和指定预期。差值缺失不能按零处理。检查 `mismatch` 和原步骤的 `expectation`。零件指定 `step_change` 时另查同坐标 STEP 比较的增减体积、构型和问题清单，等体积也可能发生错位。

### 分页查批次日志

用 `cad_build_history(change_id=当前变更ID)` 按日志原始行号升序查看执行摘要。默认每页 10 批，`limit` 为 1 至 50。将返回的 `next_after_record` 传给 `after_record` 读取下一页，直到它为 null。行号包含其他操作，末尾若只有其他操作，最后一页可能为空。只预检的请求没有执行记录。

- 先查 `records` 中各批的 `outcome`、`failed_step`、`error_code` 和 `phase`。有失败步时，查 `failure.mismatch`、`delta_from_expected`、缺测项和 STEP 比较状态。`counts` 统计各状态步数，`affected_steps` 标出受影响的下游步骤，包括摘要复核时发现上游变化前已经完成的步骤。
- 将某条摘要的 `record` 传回同一工具，省略 `after_record`，展开 `records[0].steps`。按 `depends_on_steps` 查批内依赖，`external_dependency_count` 仅统计批外引用。用失败批次的 `record` 作为下节的 `failure_record` 核对重试。检查点编号不适合作为日志行号。
- 日志只记录当时状态，试建恢复后不能依据步骤的原生文件摘要领取交付物。出现 `restore_unconfirmed` 时保留现场、核对工作区，禁止自动重放。

### 核对失败后的重试

调用 `cad_review_build_retries(change_id=当前变更ID)` 只读查看最近一次批次执行失败。查更早的失败时，从 `failure_records` 选取 `failure_record`。编号按当前变更日志从 1 开始，包含其他操作占用的行。回退后检查点编号可能复用。预检不产生执行记录。

- `before` 列出原失配指标，缺测为 null。依次查看 `retries` 中含原失败文档的后续批次，顶层 `status` 取最后一次比较结果。`checks_verified` 表示同一批有序规格、已登记依赖文件摘要和全部验收条件一致，后续完整执行的实测、图纸快照页数或 STEP 比较满足原检查。`after` 仅列出原失配指标的复测值。没有可比记录时查看 `no_failure` 或 `no_retry`。
- `design_changed` 包括同名改件、批次变化及登记依赖变化。`checks_changed` 包括修改目标或容差、删去检查和改变 STEP 要求。两者均须另行确认需求。`retry_failed` 表示重试仍失败。`unverified` 包括旧记录缺少摘要、无实测复核或无法定位失败步。遇到 `restore_unconfirmed` 停止自动重试并保留现场。
- `outcome=restored` 仅证明试建后已恢复。`executed` 表示当时正式执行成功，之后仍可能回退。日志分析不复开文件、不推断修复原因、不批准交付。核对当前文件和原生复开结果后再审图。

## 已保存的单个零件

用 `cad_build_part` 单独建模时，记录返回的 `part_recovery.change_id` 和 `sha256`，并保留原工作区。仅对本机已成功保存、有实测质量和体积的独立 SolidWorks 零件使用。若返回 `part_recovery_unavailable`，先查原因，不能把建模成功当作可恢复的证明。

1. 在原节点重新确认目标和版本。用同一项目名和目标执行 `cad_change_begin`（原会话还没提交时传 `existing="new"`；要接着原会话整套画用 `existing="continue"`，不必走本节），不要预先导入同名零件。使用前次返回的两项值调用 `cad_restore_part`。可以在新的 MCP 进程中执行，SW 仍按单实例及内存策略管理。
2. 先核对 `restored_from` 的原生及规格摘要，再查实测质量、体积、规则、材料与需要核验的孔壁。遇到文件变更、额外引用、同名冲突或质量覆盖时停止沿用该记录。内存不足时保留记录，等回收及复测通过再重试。
3. 恢复后按登记的模型名继续调用 `cad_build_drawing` 或装配工具，重新准备审图和验证。该记录不恢复工程图、装配、铸造毛坯联动、发布或审核结论。整批暂停续作仍按原队列记录执行。

### 复用已审过的零件图

同项目同目标的独立零件恢复后，若本次需求、零件原生摘要、规格、图框、版次和单套用量未变，可用 `cad_restore_part_drawing`。先按[配套图与明细](bom.md)查候选。传入当前设计要求生成的完整 `spec` 和原 `cad_prepare_review` 的 `record`（`file` 为证据 JSON 绝对路径，`sha256` 为原摘要，`drawing` 为已登记的图名）。不要把旧图作为新会话的同名来源导入。单页、单模型且原图标注、设计栏和打印均确认后才可尝试恢复。

检查返回的 `restored_from`。原生工程图在重绑后通常改变摘要，零件摘要必须相同。复开副本必须只引用当前工作区内的该件，重印页须与原打印内容一致。遇到版次、用量或技术要求变化时按新要求重出。恢复只登记当前零件图，不继承签审。重新调用 `cad_prepare_review` 和 `cad_validate`，并按实际装配明细再次检查单套用量。旧装配跨批配套核对不能填补当前会话缺少的总装或独立交付清单。

### 定位审图资源增长

同一项目内，单张工程图只引用一个项目内零件，且已锁定 SW 实例、没有打开的文档时，尺寸回读与打印可以共用一次从磁盘只读打开的图。打印前后仍需核对实际引用和文件摘要。不得借用用户已打开的图，也不得跨图保留句柄。

用同一份已保存图纸做对照，记录每轮实际打开次数、卸载后的文档数、等待相同时长后的 SW 提交内存和句柄数。对照 PDF 的逐页文字和相同分辨率下的像素。短时间内存下降只能说明本轮净增减小，长期稳定性需另测。

项目保存卸载后，如果 SW 尚未达到硬上限，但预计下一步会触顶，启用内存等待的队列可在原实例释放一次客户端引用并重新采样。仍有进程额度缺口时暂停并保留断点。达到硬上限直接暂停。恢复前核对已保存文件和设计规格，不能通过关闭用户窗口腾出空间。

在同一个 SW 实例下分别查看零件图（review_document）、装配图（review_assembly_drawing）和装配体等检查（review_assembly）的提交量、工作集、句柄与客户端 COM 接口变化。核对有效采样数和卸载后空闲值，缺测时标明未知。单批增长不足以判定泄漏。图纸引用或内容变化后重新核验，不能沿用旧结果。

### 出图前核对文件名

每个模型和工程图先确定独立的文件基名。图号、名称、构型与文件基名分开管理。跨目录同名件先核对源文件摘要、配置和安装路径，禁止仅靠改变大小写区分。排除 Windows 保留设备名、路径分隔符、控制符、结尾空格和句点。显式指定图名和自动追加 `_DRW` 后都要核对，先通过 `cad_preflight_sw_queue`，再写入隔离工作区。已登记同名模型的改版按改版流程处理。

### 单台用量与采购数量

- 自包含单层装配按单台用量出图时，调用 `cad_preflight_sw_queue` 并设 `quantity_per_assembly=true`。逐张核对展开 BOM 与零件图 `title_block.Quantity`，属性仅填正整数字符串。漏填、冲突、含单位或与 BOM 不符时暂停。另用独立清单发现错装、漏装。数量预检的 `print_verified=false` 表示尚未查验图框。
- 确认图框实际带有关联数量格。原生属性取数字，格内允许同值数字或数字加固定单位 `pcs`。复开后同页、同格、同位置的 PDF 必须核准相同印字。没有关联格时只报告装配明细数量。不要拿更改处数、页数或邻格数字充当零件用量。
- 成套、备件、采购批次及多父装配共用件须先确定统计口径。批量采购数不能直接填为单台用量。不同版次即便数量相同也须核实变更依据。
- 对新制单页横向 A2/A3 零件图，已确认使用 SW 内嵌 gb_a2 或 gb_a3 名称上方空格可用、且其尺寸已写入本机 `title_blocks.yaml` 的 `quantity`（见 `docs/LEARN.md`）时，可设 `title_block.QuantityLayout=GBAboveDescription`、`Quantity` 为 1 至 999 的正整数字符串。按“单台用量 4 pcs”格式印刷，单独出零件图时须自行依据独立清单核定数量。已有关联格、格内有注释、格式不匹配时停下复核。不得占用公司标识或改写共享模板。

### 保留选视意图

- 自动选视需省略 `views`。显式写入默认视图序列会固定视图，可能改变特征可见性和尺寸布局。组装队列和冻结设计研究时用 `DrawingSpec.planning_payload()` 保留区别。已有冻结清单若因默认字段差异不再匹配，回查原规格和实际视图后再由清单负责人确认，禁止从当前队列自动刷新旧摘要。
- 预检遇到禁用剖视的 D015 时，查看 `section_option`。候选会试编译，原图仍保留警告。检查未选中的内部特征组、实际穿过的实例、剖切转折和腔底名义余厚。列入剖切组不保证剖到全部实例或剖到孔轴，局部剖还需核实深度和表达方向。采纳后重新排版并核实原生剖面、尺寸和 PDF。

- 有独立交付清单时，先在节点策略中登记，再调用 `cad_preflight_sw_queue`，传 `delivery_project` 和清单版次 `delivery_revision`。只向预检传这两个参数。未传项目时仅检查编译和设计规则，不能据此判断交付齐套。对照 `drawing_delivery.issues` 逐项核实来源、图号、缺图和展开实例，遇到 `hold` 先修正再排队。清单版次与各张图纸自己的版次分别复核。实例匹配只核对标识和引用，仍要复测姿态、接口、间隙和实际 BOM。
- 试装清单可依据独立采购记录和已确认的试验范围编制，保留替换依据。禁止从待检队列反推清单或把试装范围当成整机生产范围。预检只编译规格，实际出图后重新审查原生文件、PDF 和交付报告。

- 排队前按模型来源核对图号。总装、子装、零件和仅列入 BOM 的附件均须有独立图号。同一来源安装多次时复用实例。发现不同来源共号时先核对图签、版次、配置、父装配和实际尺寸，再按已确认的物料分配修订输入。禁止通过添加空格、切换大小写或任意加后缀消除冲突。历史项目另用 `cad_review_model_numbers` 查同号线索。

- 补图前先查 `external_drawing_checks`。同一外部文件在多工位复用时，按来源查一份有效版次，按 `occurrences` 逐处查安装方向和数量。没有独立依据时保留待核项。若有已核实的参数化复刻规格，先在同一变更会话建零件，用 `part:` 替换外部引用。坐标系变动时换算实例位姿，复测质量、孔位和干涉。
- 即使剩余缺图为零，仍须查 `invalid_registered_drawings`。例如 D024 表示原生操作失败，须在隔离工作区修复、保存复开，复核 PDF。最终查 `cad_prepare_review` 的 `pending_native_drawings` 和 `drawing_delivery`。

## 内存不足时正常退出 SW

默认同一项目保持同一实例。用户明确允许内存回收无效时退出，且本次已保存、可独立复开的工作满足下列条件，才使用正常退出流程。

完工后复测时，先分开记录 SW 提交内存、工作集、句柄数和 MCP 客户端占用。对同项目连续两批已完成的复核结果，可按 Windows 测试文档的 `exit_after_completed_batches` 流程检查持续滞留。本机控制器须先核实交付包和未完成任务，明确授权与门槛。只有清理失败且系统余量仍不足才考虑正常退出。完工后按适配器预留量检查，暂停时按当前步骤所需余量检查。退出前复测物理内存和提交额度，确认保存记录、进程身份、零文档且无命令。不要仅凭任务管理器使用率关闭 SW。

1. 先等待当前写入完成，核实装配、引用零件和图纸已保存并记录摘要。检查暂停记录。单步内存门槛的 `pinned_cleanup` 分别保留清理前、释放引用后、等待后的 SW 与客户端提交量。其他提交量含系统变化。工作集下降不能代替提交额度恢复。若预算已满足，继续使用现有实例。
2. 如果暂停记录或恢复凭证要求同一进程才能继续，先保留实例。不得改写 PID 或跳过校验。可独立恢复的副本须结束写入、解除项目绑定并确认唯一原进程、启动时间、版本、零打开文档、无命令。持有 CAD 所有权的本机执行器才可调用 `exit_idle_after_pressure`。退出后等原进程句柄确认终止。禁止强杀，超时不得再开第二个实例。
3. 复查可用内存。桌面解锁且无 SW 进程时单独启动，核验新身份和已保存文件摘要，再复开实际装配检查路径、构型、位姿、质量和明细。只补缺失步骤。记录重启前后结果，不能据单次占用认定泄漏来源。

## 同一会话恢复

1. 用 `cad_drawing_capacity` 看物理内存和可提交余量。`effective_reserve_mb` 取项目与适配器中较大的预留值。规划容量只表示并行准备数量，原生写入仍只有一路。单件操作看 `standalone_steps.document`，装配、装配图和会触发装配重建的改件看 `standalone_steps.assembly`。检查 `shortfall_mb` 中物理内存与提交量两项缺口。保留原 SW 进程，等待回收后仍为 `TARGET_BUSY` 时，记录缺口并继续离线工作，不反复提交或调低预留。
   - 单件 SW 任务用 `cad_drawing_capacity` 查看当前目标的 `standalone_client_memory`。最外层文档清理后，`recent_unloads` 最多保留同一 SW 进程最近 16 次采样。对照文档数、SW 私有提交、客户端私有提交及 COM 接口数。客户端累计增长 256 MiB 时尝试回收，回收量较小时逐步拉长间隔。单件准入遇到系统余量不足时额外回收一次，重新核对额度。查看 `last_cleanup.client_change_mb`，负数表示客户端私有提交下降。缺少采样时不要假设内存已释放。
   - 单项目 SW 批次看进度文件的 `memory.commit_samples`。比较同一次运行的 `initial`、`latest`、`peaks` 和 `last_release`。分别检查 SW 私有提交、MCP 进程私有提交和 Python COM 接口数。按 `phases` 比较每阶段的 `net_change_mb`（SW）与 `client_net_change_mb`（MCP）。`other_commit_mb` 是系统已提交量扣除这两个进程后的估算，含其他进程及系统开销。可用额度另看 available_commit_mb，各项峰值不一定同时出现。对比相同负载、文档数和回收后的多轮趋势，再判断是否疑似泄漏。
2. 保存后中断时核对变更会话、进度和 SW 进程。对 `low_memory`、`pending_verification`，在余量恢复后用原输入调用 `cad_draw_parallel(resume=true)`。核对已保存文件、模型有效规格、同名规格文件、依赖和重建状态。复用的已登记子装配和下级模型也要匹配。`file:` 直接引用按工作区相对路径和摘要核对，不用文件名匹配不同目录的同名件。
3. 明细表属性回写需核对改动前后的摘要。若恢复提示模型或规格变化，检查外部编辑、引用路径、构型和版次。缺少新校验依据的旧进度文件不能证明一致性。保留已保存文件，另建副本重验，不手改日志放行。原会话丢失时不能用旧日志接管活动文档。恢复后仍须检查原生引用、嵌套外部文件和最终复核证据。

## 缺图检查
- 单台装配配套图的数量可用 `cad_build_missing_drawings(names=[装配名], quantity_per_assembly=true, dry_run=true)` 计算。按登记模型名汇总各层实际实例，阵列、重复子装配和共享件均按路径计入。返回的 quantity_basis.registered_instances 只覆盖登记模型，不代替外部件、库件、备件或采购批量清单。只给新图写入 Quantity，已有图不改。自定义数量冲突时先核对口径，禁止以单台用量覆盖采购批量。
- 审图时区分装配明细用量、规格字段、原生标题栏和 PDF 印字。图框未关联数量时记录为未回读，不要把属性中的数值当成打印证据。按本表用量比较，多级装配下同一零件的每子装配用量和每台总用量可能不同。核对独立清单、构型、版次和供图范围。
- 装配完成后用 `cad_build_missing_drawings(names=[装配名], dry_run=true)` 预检总装及其下各层自制件的缺图。需要出子装配图时，把相应装配名加入 `names`，或按交付范围设置 `include_subassemblies=true`。只补自制件图时可用 `cad_build_missing_part_drawings`。用 `overrides` 指定本版图框、视图、BOM 和工艺要求。执行后按 `skipped` 处理输出名占用、旧件规格缺项或关联模型待更新，再用 `cad_prepare_review` 核对成图。
- 批量补图预检时逐件查看 `layout_checks` 的 `error` 和 `rules.findings`。若 D027 指出技术要求压住视图，先核实图框和左边距，按工艺条款分行，保留数值与限制。重跑预检，必要时调整图幅或比例。出图后再用 PDF 核对实际间距。成组圆孔板件还可按[板件打印孔位核对](project-workflow.md#板件打印孔位核对)复验孔数、孔心和视图方向。
