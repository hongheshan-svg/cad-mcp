# 修改原有模型与替换组件

- 修改共用件：先 `cad_edit_existing(dry_run=true)` 看 `dependents`。E017（已定版目录引用）→ 用 `save_as="新文件名"`
  另存为新图号再改，`set_property` 改图号，再在本项目装配里 `replace_component` 换成新件；
  E018（只报告目录）→ 修改照常进行，但要把受影响文件清单告诉用户，由相关项目负责人复核。
- 修改公司现有模型（不是平台建的）：
  1. `cad_change_begin(project, sources=[原文件或目录])` 把零件和图纸一起复制进工作区（原文件不会被改）；
  2. `cad_inspect_existing(file)` 读特征树、尺寸全名、方程式/全局变量、used_by；`used_by_outside` 是共享盘上
     其他引用它的装配/工程图（含间接引用），修改时会自动纳入并一起更新、检查、回写——改共用件前把这个列表告诉用户；
     SolidWorks 零件涉及普通圆孔、长圆沉孔、锥形沉头孔、柱形沉孔或螺纹孔时，在改版前后按[孔向导定义核对](project-workflow.md#孔向导定义核对)传 `hole_check`。未核实的孔单列，禁止根据特征显示名套标注。
     普通圆孔和直线长圆沉孔出图前，按[成品孔壁复核](project-workflow.md#成品孔壁复核)传 `wall_sites`，验证后续切除对孔径、位置和台阶的影响。不能从模型定义的深度直接得到成品孔壁长度。
  3. `cad_edit_existing(file, edits)`：尺寸由方程式驱动时改全局变量（set_variable），不要直接改尺寸；
     不确定时先 `dry_run=true`；结果里看 diff（质量/包围盒变化）和 refreshed（图纸是否更新、悬空标注）；
  4. 有 E010 悬空标注先处理（回滚或改图）再发布；`cad_change_commit` 的更改说明会自动生成；
     SolidWorks 简单线性尺寸图按[按视图复核尺寸](project-workflow.md#按视图复核尺寸)读取 `view_layout`，从设计规格独立确定尺寸及标注位置，传 `view_dimensions` 导出 PDF。检查范围只含列明的视图。
     坐标尺寸图按[核对零点和测量方向](project-workflow.md#核对零点和测量方向)逐轴列全坐标。混合视图的专项检查需另核 `excluded_dimensions`，不得将通过专项检查当作整图合格。
     发现悬空坐标时，查看 `view_layout.ordinate_review` 并按[坐标重关联](historical-drawings.md#solidworks-坐标重关联)核对同版证据。保存后用 `view_dimensions.title_cells` 检查动态日期及相邻栏的印字。
  5. 需要放回原处时 `cad_change_writeback()` 先看计划，再 `confirm=true`；只读文件提示用户在 PDM 检出。
- 替换装配中的零部件（换气缸缸径/行程、换电机）：`cad_edit_existing(装配文件, [{"op":"replace_component",
  "instance":"<实例名>","source":"lib:<编码>"}])`。先 `dry_run=true` 看 E012（安装接口变了：要同步改安装板孔位）、
  E013（配合基准不存在，会断开）、E014（外形变大，查干涉）；替换前先用 `cad_calc` 确认新规格够用。
