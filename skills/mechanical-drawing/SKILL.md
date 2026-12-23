---
name: mechanical-drawing
description: 用 cad MCP 完成非标自动化设备零件和装配的建模、出图、改图与 BOM。历史机械图纸学习、生产图复用以及已挂载项目包的项目出图按对应参考执行。
---

# 机械设计出图工作流

**从产品 3D 和工艺文件做新设计，按[主流程](references/main-flow.md)走**（`cad_get_workflow(topics=["main-flow"])`），它只用 core 目录的工具。

本文下面的内容和其他专题是按完整目录写的。安装版默认 core 目录里没有的工具，能在 `cad_find` 查到对应方法的用 `cad_run`，其余需要“全部工具”模式（桌面程序“设置”页，或 `--tool-profile full`），主要是：历史样本学习与各类专用试算和试装、SW 重连、排队预检和并行出图、交付包打包与接收。做不了的报告工程师，不能记为通过。安装版里没有 Python 和 uv：各专题中 `uv run …`、`python …` 开头的命令只在源码环境可用，安装版跳过，并把对应检查列为未做。

以机械设计和自动出图为目标。用户要求学习历史样本时，优先[提炼可迁移的设计方法](references/design-transfer.md)。历史项目仅作取证和对照，未经明确要求不补旧图、不修旧项目。客户给新产品与工艺时直接从需求拆解开始，已有规格再按特征分流。

无需客户端安装此技能。MCP 客户端先调 `cad_plan_workflow`，无规格时传 `specs=[]`，`activities` 选 `new-design` 或 `learn-method`。把返回的 `topics` 交给 `cad_get_workflow`，有规格后再按对象规划。

学习历史案例时先对照已学单元。跨目录原文件用 `cad_plan_file_learning` 按内容、构型和依赖查已核成果，SW 保存索引用 `cad_plan_saved_learning` 按指定对照查增减行与尺寸差异，SW 装配快照用 `cad_plan_assembly_learning` 核对文件、构型、数量和局部位姿，另查整组移动影响的相邻件。静态求交矛盾用 `cad_recheck_placed_solids` 复核。单个实体轴向调位用 `cad_trial_axial_adjustment` 查相邻件和回转空间，需要装拆时再查沿轴抽出与六角对边的侧向进退。其余设计问题用 `cad_plan_learning_delta`。同一案例或单元只学一次，变型只学差异及受影响的关联项。保留出处，重复件不增加支持度。独立验证每个新项目的安全、成本、制造与安装条件。

先确认对象、实际特征、配套关系和本次交付物。只读下表命中的专题和必要章节。一个任务可以组合多项，改动后重新判断影响范围。文件名或项目号不能决定检查范围。信息不足时列出待核项，不能把未知当作不适用。专题只帮助选择做法，始终保留平台校验和项目规定的验收项。

## 每次设计都要把关

**独立复核历史设计。** 人工图纸、AI 旧稿、目录推荐和高频做法都只提供候选。先依据当前需求、工况和接口独立计算，再与原方案对照。主动找出可能使方案失效的极限工况或公差组合，记录假设、最小余量、冲突和复验方法。重复文件不能增加可信度。发现冲突时保留原依据，排查版本、单位、基准和实物差异，复算替代方案。关键输入缺失或冲突未消除时保持待审，不得自动放行。

**安全第一、成本第二、易于制造、易于安装。** 先确认功能、工况、风险与验收依据。只在安全与功能满足时比较总成本。核对加工、检验、装拆条件。按[四项标准](references/design-priorities.md)记录各项依据和未决风险。缺少安全依据时仅给待审方案。静态无干涉不能证明运行安全。

- 用本项目的接口、有效版次和 `cad_get_conventions` 确定材料、工艺、精度和图框。关键载荷、强度、寿命或行程按实际工况计算并保留依据。用 `parameters` 和表达式传递驱动尺寸，单位 mm、deg、kg。
- 调用 CAD 前用 `cad_list_targets` 和 `cad_get_capabilities` 核对版本及能力，用 `cad_change_begin` 隔离变更，原档只读。同一项目保留一个 SW 实例，多人或多个 Agent 可并行预检，单端顺序写入，及时保存并按内存卸载已保存且未被占用的文档。
- SW 初次连接超时后，仅对 `cad_list_targets.sw_reconnect` 列出的目标，在原实例已解锁、空闲且无打开文档时调用 `cad_reconnect_sw`。成功后复核活动目标及能力。仍不可用时保留窗口，继续离线预检，禁止循环重试或重放写入。
- 自制件核实图号、名称、材料、处理和配合要求。装配定位建 `CS_` 坐标系。用 `cad_build_part` 或 `cad_build_assembly` 建模，核对实体、质量、接口和适用的干涉检查。每步处理全部 `rules` 错误，逐条评估警告。几何、密度和质量不一致要追因。
- 对已核实的应交件用 `cad_build_drawing` 出图。新制、重出、补图和毛坯图统一 `title_block.designer: AI`。核对原生设计栏和 PDF 同格印字，保留历史签名，不代签校对、审核、批准。
- SW 生成单页图按保存、只读复开、必需的 PDF 导出及视图检查执行。用实际图框与本版视图位置核验，禁止套用另一版固定边距。D031 表示未证实设计人栏，须处理后复验。
- 分清设计与制图。旧图框可能把设计栏链接到 `DrawnBy`。核对原生注释、属性链接和打印值，再读紧邻左侧的同排封闭栏名。只有设计栏确证时才认定设计人。图包复核的 `design_signature` 只证明该栏，不能代替单独的制图栏或审核记录。
- 复开核对尺寸关联、视图、标注和打印结果。用 `cad_prepare_review` 的 `design_review` 复查四项标准，交代证据和待决项。装配图有原生明细表时，逐项核对配套图实际引用的模型摘要及原生、打印标题栏中的图号和名称。多模型图、外购件和缺图分别确认供图范围。另核构型、版次、材料和数量。把本次 PDF 渲染的清晰预览直接放进对话，附图号、版次、原生图及 PDF 链接。未通过时标明草稿和问题。发布前执行 `cad_validate`，保留人工审核及验收。
- 从本次审图结果的 `sheet_previews` 按图名和页码取预览。每项的 `file` 为 PNG，`pdf` 为对应原图，核对两者的 SHA-256 与本次记录相符。批量交付时另附 HTML 索引以便逐页查验。缺页、悬空或验证失败的图单列问题，不得用上一版预览补齐。
- 单张试画先等构建结束，再用 `build_preview.pages` 展示草稿。核对 `native_sha256` 和最终打印摘要，若有 `repaired_items`，复核修正后的序号和引线。不要抓取生成中的 PDF，自动调整序号后可能再次打印。审图后以审图版本为准。

## 按任务选用

已有规格时，将本次建模用的零件、装配和工程图规格放在同一个 `specs` 数组，调用 `cad_plan_workflow`。只做局部工作时用 `targets` 指定模型或工程图名。它只向下查引用，改动共用件还要另查上级装配和配套图。有气口、行程、改版等要求时传 `activities`，例如 `["ports","revision"]`。按返回的 `topics` 调用 `cad_get_workflow`，对照每个对象的 `reasons` 和 `pending` 核实依据。建模返回的 `workflow_topics` 只针对当前对象。

选择专题不执行任何验收。外部文件、未知库件和未提供的模型要补查原档。安装位只能触发安装检查，气缸座名称不能证明装了气缸。图纸改版或构型切换后重新规划，核对专题及依赖变化。

同一行内的链接也是分别选用的。单根销出图只选轴与销、零件图与打印，有配合再查精度。其余专题在对应特征、接口或交付要求出现时再加。专题里的历史案例链接用于查证同类问题，其他项目独立确定尺寸、工况和验收值。

| 触发条件 | 只读相关内容 |
|---|---|
| 已有整机快照和模型目录，需要分批复核或核对变更 | [整机任务与按需查询](references/machine-work.md)，先用 `cad_plan_machine_work` 取得摘要，再用 `cad_read_machine_work` 查异常 |
| 平垫片或直套筒复刻、配合反算和试建 | 用 `cad_plan_round_sleeve` 先查摘要，再按[直套筒与平垫片](references/round-sleeve.md)复核或试建 |
| 圆管和圆棒描述不一致，或需核对中空截面 | 调用 `cad_check_round_stock`，按[用料与工序复核](references/machine-work.md#圆料与工序)保留原文和同截面证据 |
| 从需求拆整机、工位或选型 | [项目拆解](references/project.md)、[工位规划](references/station-plan.md)、[按四原则选型](references/design-priorities.md#选型比较)。有规格时选型任务用 `selection`，尚无规格时可直接调用 `cad_run('method/option-compare')` |
| 按节拍和装填率确定备料数量、复核旧筒、极限壁厚、载重与换型尺寸 | [按换批配方反算备料容量](references/station-plan.md#按换批配方反算备料容量)，任务选 `feed-buffer` |
| 已有备料筒，需要配套单排底板、批次载荷和装拆空间 | [分筒底座与竖直取放](references/station-plan.md#分筒底座与竖直取放)，任务选 `buffer-rack` |
| 两对正交指外夹直立圆件，按偏载、力矩和壁面限力初筛驱动，反算夹指接板、复核滑座力矩、适配径向直线导轨、反算定心后的夹持停止区间或检查失压与失电后的分段保持力 | [四指外夹与驱动选型](references/grip-drive.md)，任务选 `grip-drive` |
| 按产品三维模型修形夹爪、区分夹持面与挡肩、检查离座趋势或试排共用随动承托板 | [从产品反算夹爪仿形试件](references/motion.md#从产品反算夹爪仿形试件)，任务选 `finger-imprint` |
| 圆件在圆腔内分步对中、反求预定位净距，或用两对夹指试装 | [圆腔双轴定心](references/station-plan.md#圆腔双轴定心)，任务选 `round-centering` |
| 总长、停位相同的端部凸台，按宽度分档试配 | [端部凸台分档试验板](references/station-plan.md#端部凸台分档试验板)，任务选 `tab-gauge` |
| 区分多个停位，反算感应开关设定、靶面覆盖和台架孔距 | [轴向检测开关试验板](references/station-plan.md#轴向检测开关试验板)，任务选 `switch-plate` |
| 由产品实体反推平行夹指开口、接触面、避筋凸台、行程、带件接触试装、双指夹持选型、带件平移避碰、随动级相对运动及停位行程核对，气爪双孔座试装，或圆筒外侧的进入空间 | [平行夹指张开试装](references/station-plan.md#平行夹指张开试装)，任务选 `parallel-fingers` |
| 已验证底座的空筒取出、横移避让和试装姿态 | [空筒撤出与横移](references/station-plan.md#空筒撤出与横移)，任务选 `buffer-withdrawal` |
| 从供应商目录筛选内六角螺钉或核对装入型号和质量 | [内六角螺钉目录与实装质量](references/station-plan.md#内六角螺钉目录与实装质量)，任务选 `socket-catalog` |
| 横移行程不足，比较保留、重排和换型，换轨重排支承板孔位，试装驱动端与截短导轨，核对缸杆随动、杆孔干涉、推板与螺母旋合、保持工位调节杆端、紧固件和两端工具空间 | [横移机构重排与换型](references/station-plan.md#横移机构重排与换型)，任务选 `traverse-layout` |
| 单导轨平移、调整基准、同程换轨比选、按杆端位置重画推板、偏载和驱动位置 | [单导轨驱动线与压紧增量](references/station-plan.md#单导轨驱动线与压紧增量)，任务选 `slide-drive` |
| 机加工板块、槽腔或孔 | [板块](references/plate.md)、[孔与孔表](references/holes.md) |
| 按固定沉孔列与导向轴设计单端开口座，联选毛坯、沉孔及螺钉 | [开口导向座](references/plate.md#从安装孔列反求开口导向座)，任务选 `channel-plate` |
| 环板穿栓、外六角件 STEP 量测与原生试装、扳手连续接触高度、目录与板厚联选、偏载预紧试算、承压失效后的法兰替换 | [双面穿板紧固试装](references/plate.md#双面穿板紧固试装)，任务选 `through-fastening` |
| 产品端面有多组通孔，需反算配套板并试装 | [按实测通孔生成配套板](references/plate.md#按实测通孔生成配套板)，任务选 `mate-plate` |
| 矩形板四角等距切边、中心孔与等分安装通孔 | [四角切边等分通孔板](references/plate.md#四角切边等分通孔板)，任务选 `flange-plate` |
| 圆环板中心通孔与一圈等分安装通孔 | [单圈等分通孔环板](references/plate.md#单圈等分通孔环板)，任务选 `ring-plate` |
| 对称燕尾滑配、快换定位截面 | [燕尾副核查](references/dovetail.md)，任务选 `dovetail` |
| 需用槽调位或验算可调范围 | [长槽调节](references/slot-adjustment.md)，任务选 `slot-adjustment` |
| 沿同心圆弧槽调角、反算接板、查垫圈承托和转动时工具空间 | [同心圆弧槽与共同转角](references/slot-adjustment.md#同心圆弧槽与共同转角)，任务选 `arc-slot` |
| 主板通孔和配板止口共用空心销、反算间隙及中心螺钉 | [双孔定心与中心紧固](references/slot-adjustment.md#双孔定心与中心紧固)，任务选 `pivot-joint` |
| 紧固件在落座后被挡，需验证原位驱动或螺钉头通过 | [原位检修与配板改型](references/slot-adjustment.md#原位检修与配板改型)，任务选 `pivot-access` |
| 上层不能单独移走，允许主板整体撤出后再取螺钉 | [保持上层固定并撤出下层](references/service-route.md#保持上层固定并撤出下层)，任务选 `pivot-removal` |
| 切向微调座台肩与座边冲突，或需联查浮动销防卡间隙和换向回差 | [切向调节与浮动销](references/slot-adjustment.md#切向调节与浮动销)，任务选 `slide-register` |
| 双耳支承调节杆，需联查有效牙段、换向窜动和分组选垫 | [调整螺杆与轴向窜动](references/slot-adjustment.md#调整螺杆与轴向窜动)，任务选 `register-drive` |
| 锁母端面有一字槽、杆端占中或需要比较侧向扁位与轴向工具 | [端槽与扁位工具空间](references/slot-adjustment.md#端槽与扁位工具空间)，任务选 `face-drive` |
| 同时评审调节杆、锁母、垫片和装卸空间，按多姿态生成 SW 试件队列 | [微调项目联算](references/slot-adjustment.md#微调项目联算)，任务选 `drive-project` |
| 双肋支承、夹块俯仰、限位与中途碰撞 | [双肋俯仰与外管限位](references/slot-adjustment.md#双肋俯仰与外管限位)，任务选 `trunnion` |
| 俯仰机构带双销拉杆、旋合区间、死点及固定座位置复核 | [双销拉杆联动](references/slot-adjustment.md#双销拉杆联动)，任务选 `pitch-link` |
| 已知目标俯仰角，反算拉杆端部、筛查固定座孔排并试建接口检验片 | [俯仰调节链反算](references/slot-adjustment.md#俯仰调节链反算)，任务选 `pitch-design` |
| 双耳座沉孔边距不足、杆端配合与穿销空间 | [双耳座改型](references/slot-adjustment.md#双耳座改型)，任务选 `clevis-design` |
| 多组槽共同限位、从调节范围反算槽长或比较圆孔方案 | [多向调节板](references/slot-fastening.md#从所需位移反算调节板)，任务选 `slot-pattern` |
| 调节板座面、台阶干涉、缩边与工具空间 | [用实际座体复核调节板](references/slot-fastening.md#用实际座体复核调节板)，任务选 `slot-pattern` |
| 工具退刀、预装顺序、合装后检修 | [比较工具与紧固顺序](references/slot-fastening.md#比较工具与紧固顺序)，任务选 `slot-pattern` |
| 一块板对应多个攻牙座，检查直压螺钉长度和支承 | [按实际座孔筛选直压螺钉](references/slot-fastening.md#按实际座孔筛选直压螺钉)，任务选 `slot-pattern` |
| 要按载荷、紧固工艺和工具选择整套方案 | [按工况复核调节板](references/slot-fastening.md#按工况复核调节板)，任务选 `slot-pattern` |
| 多种产品共用压头，检查双端初触、工件卡住和可用行程 | [换型与双端压紧](references/motion.md#换型与双端压紧)，任务选 `pusher-joint` |
| 旋拧时侧接头扫过底板、锁母工具空间 | [带侧向接口的杆端调整](references/motion.md#带侧向接口的杆端调整)，任务选 `pusher-joint` |
| 阀组接头是否贴肩、相邻弯头能否依次装入 | [接头肩面与相邻弯头装配](references/pneumatic.md#接头肩面与相邻弯头装配)，任务选 `ports` |
| 通过长槽向盲孔拧入螺钉并直接压紧 | [长槽紧固选型](references/slot-fastening.md)，任务选 `slot-fastening` |
| 无垫片平底沉孔螺钉选长与试装 | [沉孔螺钉筛选](references/counterbore-joint.md)，任务选 `counterbore-joint` |
| 直接压紧连接的预紧范围、抗滑和防松审查 | [紧固工艺筛选](references/joint-preload.md)，任务选 `joint-preload` |
| 已知孔组、受力路径，需分配偏心载荷或试算定轴转动 | [螺钉组载荷分配](references/joint-loads.md)，任务选 `joint-loads` |
| 汇总转盘、摆臂等定轴负载的惯量及输出轴力矩 | [定轴驱动复核](references/rotary-drive.md)，任务选 `rotary-drive` |
| 比较回转件减重方案、装配惯量降幅或各工位装载组合 | [回转件减重试验](references/rotary-options.md)，任务选 `rotary-options` |
| 比较圆盘单腔和带中肋双腔的孔边余壁、厚度偏差、切除惯量与加工量 | [径向减重腔初筛](references/radial-pockets.md)，任务选 `radial-pockets` |
| 总长与分段、公差叠加、参考尺寸或厚度链核对 | [共线尺寸链](references/linear-chain.md)，任务选 `linear-chain` |
| 安装孔位置固定，需调整矩形件直边余壁或斜面到孔口的间距 | [孔边余壁试改](references/edge-stock.md)，任务选 `edge-stock` |
| 需判断内六角工具能否轴向插入、退出或原位维护 | [内六角工具通道](references/socket-access.md)，任务选 `socket-access` |
| 需要拆出子组或先移走挡件才能操作 | [分步拆出与维护空间](references/service-route.md)，任务选 `service-route` |
| 复核螺钉随工具直抽、横移和手柄净空 | [螺钉与工具扫掠](references/service-route.md#螺钉随工具直抽和横移)，任务选 `service-route` |
| 历史螺钉换长、换型，检查换件后干涉为何减少 | [按支承面试换螺钉](references/service-route.md#按支承面试换螺钉)，任务选 `screw-substitution` |
| 保持接板安装界面，按实测短螺钉反算整组沉孔深度 | [按实测螺钉加深沉孔](references/service-route.md#按实测螺钉加深沉孔)，任务选 `screw-seat` |
| 复核整套装配的光杆与攻牙底孔重叠，查图纸引线、牙深和环带外干涉 | [按螺孔组复核整套装配干涉](references/counterbore-joint.md#按螺孔组复核整套装配干涉)，任务选 `tap-overlap` |
| 同一装配有多种相似螺钉，核对混料和误装，按总装图序号编写并复查防错说明 | [螺钉长度防错](references/counterbore-joint.md#螺钉长度防错)，任务选 `screw-mixups` |
| 已知撤离要求，需要自动寻找路线或生成试装姿态 | [撤离路线搜索](references/service-search.md)，任务选 `service-search` |
| 轴、实心销、轴套或盘盖 | [轴与销](references/shaft.md)、[套与盘盖](references/sleeve.md)。有轴端孔、横孔时加[轴上孔](references/shaft-holes.md) |
| 圆料轴套的一对扳手平面、按工具厚度反算扁位 | [带扳手平面的配作轴套](references/sleeve.md#带扳手平面的配作轴套)，任务选 `spanner-sleeve` |
| 齿轮、花键、配合或形位要求 | [齿轮](references/gear.md)、[花键](references/spline.md)、[精度与表面](references/precision.md) |
| 折弯、焊接或铸造 | [钣金](references/sheet-metal.md)、[机架](references/frame.md)、[铸件](references/casting.md) |
| 已有装配 STEP，需要查单组或多组绕平行轴独立开合时的中途碰撞 | [独立转轴与实体全程净距](references/motion.md#独立转轴与实体全程净距)，任务选 `pivot-sweep` |
| 门、盖或翻板改型后，需将局部装回总图检查外围固定件 | [局部改型与外围固定件](references/motion.md#局部改型与外围固定件)，任务选 `pivot-context` |
| 机架外零件缺少显示网格，需要复核 SW 保存包围盒 | [原生零件保存包络](references/motion.md#原生零件保存包络)，任务选 `saved-envelope` |
| 多扇门停住后，检查换箱、抽出工装或滤芯的全程空间 | [停门后抽出载荷](references/motion.md#停门后抽出载荷)，任务选 `pivot-withdrawal` |
| 滑台、托盘、料箱平移时检查偏载与接托切换 | [等高滑移与支承交接](references/motion.md#等高滑移与支承交接)，任务选 `slide-support` |
| 由实际接触区试算落地接架并拆成可复用板件 | [落地承接架试算](references/motion.md#落地承接架试算)，任务选 `landing-stand` |
| 在梁背试排可拆止挡、连接孔与工具空间 | [可拆梁钩与工具空间](references/motion.md#可拆梁钩与工具空间)，任务选 `beam-hook` |
| 四边双折回边的盖板或门板，需要核对展开尺寸、角部让位与切割清单 | [回边板试展](references/sheet-metal.md#四边双折回边试展)，任务选 `return-panel` |
| 面板锁、穿板插座或拉手，需要区分贴合、穿板间隙和背件位置 | [穿板件与开口配合](references/sheet-metal.md#穿板件与开口配合)，任务选 `panel-insert` |
| 两版装配中应只改指定实体，需识别移位、镜像、配错构型和额外去料 | [装配变更逐体核对](references/part-comparison.md#装配变更逐体核对)，任务选 `assembly-change` |
| 销、止挡或杆件贴合后仍可能沿轴滑动，需要找离缝和阻挡位置 | [轴向保持与接触变化](references/motion.md#轴向保持与接触变化)，任务选 `axial-restraint` |
| 从 STEP 复核圆角矩形管和各壁开孔 | [矩形管分壁开孔](references/frame.md#矩形管分壁开孔)，任务选 `tube-member` |
| 矩形管孔靠近弯角，需要联查移孔、对壁和安装干涉 | [矩形管孔组横移](references/frame.md#矩形管孔组横移)，任务选 `tube-shift` |
| 装配、连接、接口核验 | [装配](references/assembly.md)、[安装与紧固](references/mounting.md)、[接口量测](references/assembly-interface-checks.md) |
| 从孔位反求安装姿态或检查反装 | [孔组定位与方向复核](references/mount-search.md)，任务选 `mount-search` |
| 变更厚度后调整背面安装件、孔口与贯通孔深度 | [厚度变化与安装面](references/mount-shift.md)，任务选 `mount-shift` |
| 圆孔或短槽定位销的长度、伸入与背面退让 | [试验销轴向包络](references/pin-span.md)，任务选 `pin-span` |
| 检查盲孔是否可侧靠，或两个零件是否有三段连续同轴孔壁 | [侧靠定位销](references/precision.md#侧靠定位销)，任务选 `side-locator`，孔位未知时用 `cad_find_locator_interfaces` |
| 两个吸盘共用产品顶面、需避开凹字或检查反装 | [双吸盘落点与偏置安装板](references/design-transfer.md#双吸盘落点与偏置安装板)，活动 `pickup-plate` |
| 有运动、气动或取放 | [行程与止挡](references/motion.md)、[气动安装](references/pneumatic.md)、[气缸初选](references/pneumatic-screen.md) |
| 出图或采购 | [零件图与打印](references/drawing.md)、[明细与序号](references/bom.md)、[批量出图](references/batch.md) |
| 改图、替换或发布 | [参数改版](references/revision.md)、[外来模型](references/edit-existing.md)、[发布](references/release.md) |
| 单层装配换件后对照两版图纸、位姿和干涉 | [装配改版复核](references/bom.md#装配改版复核)，活动 `assembly-revision`，含视图构型和重绑复印检查，再按[四原则选型](references/design-priorities.md#选型比较) |
| SW 单页总装图的序号圆或直引线压尺寸线 | [序号圆与尺寸线净距](references/bom.md#序号圆与尺寸线净距)，活动 `balloon-clearance`，只在需要时试排和复印核查 |
| 原件与复刻件质量不同、体积复测、同名材料多密度、螺纹孔建模起面 | [复核零件质量与体积](references/part-comparison.md)，任务选 `part-comparison`。同坐标系的复刻规格可传 `cad_inspect_existing.tap_reference` |
| 查旧图、复用或提炼经验 | [查版本](references/archive.md)、[历史资料](references/historical-drawings.md)、[方法与交付](references/project-workflow.md) |
| 涉及某个已建立项目包的项目，或明确沿用其资料时 | 项目包已挂载时可用：在 `available_topics` 里找以项目代号开头的专题和项目包附带的专题（取放复核、整机图纸验收、通用专题的项目案例等） |

例如，单改光销长度选轴与销、参数改版。销装入门铰链且影响开门空间时，追加装配、接口量测和回转净距。普通钣金罩先查折弯和展开，出现长圆孔再查孔边距。没有关联的专题不用读，也不要照搬案例中的尺寸和材料。

MCP 客户端先用 `cad_get_workflow()` 取本页。按文件名去掉扩展名组合查询，如 `topics=["shaft","revision"]`。长文先用 `topics=["project-workflow#"]` 查标题，再用 `topics=["project-workflow#轴端锥面与同轴孔"]` 取指定章节。只在明确需要导出全套资料时用 `include_all=true`。
