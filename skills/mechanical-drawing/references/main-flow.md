# 主流程：从产品 3D 和工艺表到图纸发布

按 core 目录（安装版默认）写。各工具的参数见工具说明，这里只讲顺序、要交什么、错了怎么改、在哪里停。本文以外的专题里出现而工具列表没有的工具，先用 `cad_find` 找能力库方法（`cad_describe` → `cad_run`）；找不到就是需要“全部工具”模式（桌面程序“设置”页，或 `--tool-profile full`），做不了的检查报告工程师，不能记为通过。

三个签署点只能由工程师完成：需求门、方案门、图纸门。到点就停下，说清要签什么、在哪签：桌面程序“设计审核”页，或命令行 `cadmcp design approve <项目> requirements|concept|drawings --by <姓名>`（Windows 安装版写 `cadmcp-cli.exe design approve …`）。不要代签，不要自己运行这条命令。

## 0 准备

`cad_get_conventions` 读公司习惯；`cad_list_targets`、`cad_get_capabilities` 确认 CAD 在线和支持范围。

## 1 读输入

`cad_project_begin`：交产品 STEP 和工艺文件（Excel、PPTX、文本）的绝对路径。
然后 `cad_project_get(part="inputs")` 读原文和锚点；Excel（`.xlsx`、`.xlsm`、`.xls`）按 `inputs/F2/1` 逐段读完。读取结果列出图片等未读位置时，去看原图或请人补充，不能当作没有内容。

产品 STEP 读出了面和孔时，在这一步查编号，第 5 步引用：`part="inputs/F1"` 是摘要；清单分页查，如 `inputs/F1/holes?d=8~9&page=1`、`inputs/F1/planes?dir=0,0,1`（返回里有总页数 `pages`）；单个对象用 `inputs/F1/<编号>`。文件号以读到的为准。

- 路径被拒：把文件放到允许读取的目录。
- `read_status` 不是 `read`：按原因另存或补文件；图片、图示读不到，向工程师要文字说明，不要猜。

## 2 写需求

`cad_describe("data/design-requirements")` 取字段，再 `cad_project_put(kind="requirements")`：工序、前后关系、功能、工艺量、节拍（s）、基准、禁区、验收项、未决项。

- 每个数值标来源：客户给定 `client`（必须带锚点）、计算 `calculated`（锚点加代入数值的算式）、假定 `assumed`（写理由）。
- 功能名和模板对齐（如 `push`、`support`），用 `cad_find(kind="module")` 看现有模板。
- 不知道的写进 `open_items`，不要填一个像样的数。未决项会拦住签署，要拿到答复后删掉它再提交。
- `cell_mismatch`：数值或单位与所引原文不符，改成原文值，或改标 `calculated`。
- 数值类验收项给 `acceptance[].limit`（带单位）和 `op`（`>=`、`<=`，指能力须满足“能力 op limit”），两项同给。
- `process_row_unreferenced`：逐行确认漏掉的 Excel 行是不是工序。

## 3 需求审批（停）

`cad_project_check` 没有需求相关的 error、没有拦截项（`ready_to_sign.requirements`）后，请工程师签需求门。工位和方案可以接着起草，但需求一改，已有签署和下游对象都过期。

## 4 方案与机构

依次 `cad_project_put` `stations`、`concept`（字段见 `data/design-stations`、`data/design-concept`）。

- 工位：每道工序只分一次，顺序满足前置，按节拍排时间。能同时做的动作写 `processes[].parallel`（`after`、`basis`），不写按串行算。转运、缓冲时间写 `stations.transfer`、`buffer`（s，带来源）；不知道就不填，保持未决，不要填 0 充数（确实没有才填 0 并写依据）。
- 机构：优先用模板，`cad_describe("module/…")` 看输入、接口名和适用条件，输入逐个给来源。模板不适用才用 `custom`（自己给零件、装配、图纸规格，工程师会逐项复核）。
- `custom` 承担力、扭矩、载荷的工序要给 `custom.calcs`，行程给 `custom.motions`（和 `action_points`，格式同模板），没给列为须人确认。计算由程序做，不要自己填结果：
  - `calcs[]`：`name`、`kind`（梁 `beam_cantilever`/`beam_simple`，圆板 `plate_circular_*`，轴 `shaft_combined`，销和螺栓剪切挤压 `pin_joint`，压杆 `column_buckling`，以及 `cylinder`、`screw_drive`、`belt_drive`、`bolt`、`guide_unit`、`gripper_grip`、`strap_clamp`）、`inputs`、`criteria`（`result`、`op`、`limit`，应力也可给 `safety_factor`）。
  - 板厚、直径、跨度等几何量写 `{"part": 零件名, "path": "base.thickness"}`（或 `features.<名>.…`、`parameters.<名>`、`bbox.x`），行程写 `{"motion": 运动名}`；手填的会列为未与模型关联。载荷、许用值带来源。库里没有材料 E、屈服时要自己带来源给。
  - 每个力、扭矩、质量工艺量都要有载荷不小于它的计算（`calc_load_too_small`）；几处相同结构分担时写 `share`（分担数和依据）。强度类计算要有应力或安全系数判据（`pin_joint` 剪切、挤压都要）。行程量命名含 `stroke`/`travel`/行程，运动行程须不小于它。
  - `covers` 引用 `derived.<计算名>.<结果>`、`derived.<运动名>.travel_mm` 或 `check.<计算名>.<结果>`。判据不过是 `calc_failed`，改结构或工况，不要放宽许用值。校核过的 custom 仍须工程师复核。
- 每道工序的每个功能都要有机构 `serves`；`interfaces` 写 `<实例>.<接口名>`，`output` 配 `mounting`。
- 在 `serves[].covers` 声明机构的哪项能力承担本工序的哪个工艺量（`quantity`）或验收项（`acceptance`）。`capability` 写 `input.`、`derived.`、`selected.`、`check.` 开头的引用且须带单位，行程引 `input.stroke_mm`（`selected.cyl.stroke` 没有单位）。没声明列为未决，能力不足报错。
- 写明选择理由和淘汰的候选；计算用 `cad_calc`，其他方法用 `cad_find` 查。气缸、丝杠、同步带、受力螺栓先算再选型，默认工况只算初值，返回的 `warnings` 要告诉工程师。缺载荷时不下“够用”的结论。行程、载荷有登记参数时给 `cad_calc` 传 `parameter_bindings`，改版后按审图包的「选型计算」重算。
- 动作顺序、独占资源和单周期时间可用 `cad_run('method/station-plan')` 核对；工位范围另有独立留存时传 `baseline` 查删件、配置和动作差异，没有就写明未核对范围。
- 拆图前登记应交图、配置、工位实例和免出图依据。跨工位共用图号时先核对版次、配置和规格，发现差异查变更，防同名覆盖。局部审图通过不代表整机交付；装拆、配合和采购件复核见 [装配接口检查](assembly-interface-checks.md)。
- 现有规格能表达：板块类机加工件、阶梯轴（键槽、挡圈槽、退刀槽、螺纹等）、直边折弯钣金、型钢焊接件、铸件、标准件和外购件装配。复杂曲面、斜孔、斜齿轮、锥齿轮、蜗轮、渐开线花键、曲线折弯做不了，告诉用户人工建模。Creo 的钣金只部分支持（无展开图），焊接件不支持。

改已提交的对象要带它当前的 `base_digest`；上游改过后，下游按顺序复核重交。

## 5 整机布置与检查

要出总装就 `cad_project_put(kind="layout")`（`data/design-layout`）：接地面、接口配对、产品 STEP 与基准、工位摆放、运动状态、目标点、禁区、取放方向。然后 `cad_project_check`。

- 产品基准用 `face`（平面编号）、`hole`（孔编号）、`x_to` 引用，目标点用 `feature` 引用面或孔。坐标和方向由程序从几何算出，不要手抄。没引用的基准和目标记为 `product_geometry_unverified`，列为须人确认；只有几何没读出来时才自己填数值。
- 引用报 `product_geometry_ref`：按提示改编号或数值；输入文件重读后旧编号要重新查。
- error 按每条的 `fix` 改，直到没有。同类太多时用 `cad_project_get(part="findings/<code>")` 看全部。
- `suggestions` 给出底板该开的孔组：抄进 concept 里底板的 `holes`，重交 concept，再重交 layout。
- 干涉、禁区侵入、目标偏差改位姿或方案，不要删禁区、目标点或放宽公差来消掉。
- pending 是没查或查不清的事项，不是通过。须逐条确认的超过 20 条会拒签，能查清的先查清：补数据、声明 `covers` 或改布置。

## 6 方案审批（停）

请工程师签方案门，并把 `assumed` 值、异常清单和 `to_confirm` 讲清楚。需求、工位、方案、布置或输入文件任何一项变化，签署都作废，要重签。

## 7 展开

`cad_project_expand` 得到 `requests`（零件、装配、图纸规格）。规格原样使用，改了会被拒；要改就回第 4、5 步。未签署时只能 `trial=true` 出试算件，试算件不能提交和发布。

## 8 建模和出图

`cad_change_begin` 得到 `change_id`。必须传 `output_dir`，图纸保存到那里：填 AI 软件当前项目文件夹的绝对路径，没有就问用户；返回的 `model_dir`、`export_dir` 是实际目录，告诉用户。零件不止一个时按文末[分步实现](#分步实现)做。按顺序处理每个 `requests[i]`：`cad_build_checked`，`request` 里放 `change_id` 和该批 `steps`，默认只预检；通过后同样内容加 `dry_run=false` 实际生成，成功后再做下一批。真实 CAD 上每次只交一两步：一次调用太久客户端会报超时，而服务端仍在继续建。报超时后先用 `cad_change_status` 看做到哪一步，不要直接重发。

- 失败时看 `error.hint` 和 `details.rolled_back`，确认已回退再重试。
- “与设计项目发出的不一致”或“签署已失效”：重新 `cad_project_expand`，必要时重签。

## 9 校验和干涉

`cad_validate`（处理全部规则错误，逐条说明警告；此时干涉门未过是正常的）→ `cad_check_interference`（每个顶层装配各查一次，传 `name`）→ `cad_verify_drawing`（每张图，需真实 CAD）→ `cad_export_bom`。
大装配的干涉、BOM、审图包传 `background=true`，用 `cad_job_status` 取结果。单独的 STEP、PDF、DXF 用 `cad_export`。
目标做不了的检查记为未检查（模拟目标、没有精确干涉能力的目标），交付时照实说明。导入的装配也要查（`cad_check_interference` 传 `file`）；检查报错会记为未检查，把原因告诉工程师。真实 CAD 上只要发布内容含导入的原生件，就要工程师签图纸门。导入已有文件只用原件（工作区文件拒收；带设计项目标记的发布版本只能查看、不能再发布），不要把其他会话的产物拿来导入。结果里有包络占位件时，即使零干涉也要工程师在图纸门确认。

每个自制零件用 `cad_calc(kind="part_strength")` 核算强度，字段见工具说明。先列全受力：自重、工件、夹紧、惯性、急停、误撞、搬运吊装，取最不利的一种。改了尺寸会按新尺寸重算，没算或没通过不能签审和发布。公式不含应力集中、疲劳、冲击，也算不了复杂形状：能偏保守地简化成最弱截面就简化，不能就用 `engineer` 交工程师。

有干涉时：

- 是设计错误：回到对应步骤改模型，改完重查。
- 是设计意图内的重叠（螺纹旋合、过盈配合）：再调一次 `cad_check_interference`，`exemptions` 里逐项给 `components`（原样取返回的相交组件）和 `reason`（依据）。原因要让工程师在图纸门逐条确认，你写了不等于放行。不要用原因掩盖没弄清的干涉。
- 任何零件或装配一改，检查结果就失效，要重查并重写原因。

## 10 生成签审包，请工程师签图纸门（停）

模型和图纸都定下来、干涉查完后 `cad_prepare_review`；改版时用 `change_note` 写清本版改了什么，工程师签署后印到图纸更改记录（不写只印“更改：模型名”；说明只管当前这次修改，下一版要重新写）。返回的 `signoff` 给出 `project`、`files`（待审图纸）、`problems` 和签署办法。

- `problems` 非空（没查干涉、干涉没处理、方案展开出的图纸还没建、图纸没有可查看的 PDF）：逐项处理后重新 `cad_prepare_review`。
- 把图纸、干涉结果和豁免原因、未决项和未检查项讲给工程师，请其在桌面程序“设计审核”页或命令行 `cadmcp design approve <signoff 里的 project> drawings --by <姓名> --open` 逐张审查签署。停在这里等答复。
- 工程师退回某项：改完回第 9 步，重新生成签审包。
- 签署后改了模型、图纸或干涉结论，签署作废，要重新生成签审包并重签。

## 11 发布

工程师签完并明确同意后 `cad_change_commit(revision)`。设计项目件三道门都有效才能发布；真实 CAD 上任何带图纸的发布都要图纸门签署（没有设计项目的签 `release-<项目>` 签审包）；未签或签署失效会被拒绝：按 `error.message` 和 `hint` 处理（通常是重跑第 9、10 步），不要绕过。
返回里的 `release_warnings`（如“干涉未检查，须人工确认”）和 `unsigned_description`（`cad_change_commit` 里给的说明和更改人不写进图纸，只进清单）要原样告诉工程师。AI 不填校对、审核、批准栏。
交付包打包和接收需要“全部工具”模式。

## 分步实现

开始画之前先拆解，单个零件也要（只是单个零件不用分步，计划写一步）。拆解表填进 `cad_change_begin` 的 `breakdown`：`needs` 每条需求靠什么实现，`items` 零件表，`steps` 分步计划，`priorities` 四项原则（安全第一、成本第二、易于制造、易于安装）逐条写本设计怎么做到，没核实的写未核，`assumptions` 你假定的值。返回的 `show_user` 先原样发给用户，再开始建模；同一份存在项目文件夹的 `拆解表.md`，桌面程序首页显示完成情况。画的过程中拆解有变，用 `existing="continue"` 加新的 `breakdown` 更新，并告诉用户改了什么。

分步计划写：编号、每步做什么（一般一个子装配一步，最后一步总装）、完成标准（本步有哪些零件和装配，要过哪些检查）。

按步做，一次只做一步：

1. 建本步零件（`cad_build_part` 或 `cad_build_checked`）。
2. 建本步装配（`cad_build_assembly`）。出装配图时填 `assembly_steps`：按装配先后写每步装哪几件、装到哪、靠什么定位和固定；件号取明细表序号，所以明细表和序号不要关。同时填 `acceptance`（装好后怎么检查算合格，承载值写明依据）；焊接、涂油、攻牙这类就地要求用 `place_notes` 引线指到件上；替代材料、参考件写 `bom_remarks`；与外部对接或装配时要量的位置用 `location_dims` 标尺寸。每个自制零件都用 `cad_build_drawing` 出零件图，安装版缺一张就不能发布。图上的安装位置、凹槽坐标和槽尺寸是按规格写的文字，不随模型变：改尺寸要改规格或参数后重建并重新出图；用户在 CAD 里手动改过的，先问清改了什么，写进规格再重出。
3. `cad_validate` 和 `cad_check_interference`（查本步装配）。此时后面步骤的内容还没做，对应的门未过是正常的；本步模型的规则错误和干涉不能放过。
4. `cad_checkpoint`，说明里写步号。
5. 向用户报告：完成了什么、检查结果（没能检查的照实说未检查）、遗留问题、下一步。

- 本步有 error 先修好再往下，不带着错误进下一步。不要一次把所有零件都建完再检查。
- 每步报告后接着做下一步，不必等确认；用户要求逐步确认时才停。需求门、方案门、图纸门仍按上文停下等工程师签署。
- 新对话或中断后先 `cad_change_status`，接着原来的画：没有打开的会话时它列出 `unfinished`，用 `cad_change_begin`（`project`、`output_dir` 与原来一致）加 `existing="continue"` 接回，再从没完成的那一步继续，不重建已完成的。
- `cad_change_begin` 报“还有没提交的会话”时照提示接着画；`existing="new"` 会另建一个文件夹，只在用户确实要另起一份时用。
- 接回后返回 `changed_files`（文件被手改、丢失或占用）时，原样告诉用户，按每项 `action` 处理，不要覆盖用户改过的文件。审图、签署和检查状态不沿用，提交前重新做。

