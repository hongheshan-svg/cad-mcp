# 沿用原档与历史版次

核对外发装配时按[装配树和位姿](historical-drawings.md#装配树和位姿)读回 `cad_read_assembly_structure`，与 `cadmcp learn step-structure 组装.stp --poses` 的记录逐层比对。用 `cad_compare_structures` 定位上级数量变化，用 `cad_check_occurrence_poses` 查同位引用和无法对应的实例。复核 A012 警告，不自动扣减采购数。
- 历史模型无法独立放入新装配时，按 [外部设计引用工作流](project-workflow.md#历史模型有外部设计引用时) 定位受影响的特征和配作件，核对恢复的引用或独立重建的几何，再继续出图。
- 复用旧图时，`material` 按同版原图和模型的完整牌号取值。SolidWorks 默认节点支持按 `S45C` 原牌号建模，并采用名义密度 7,850 kg/m³ 进行质量计算。材料目录已有项目专用映射时，按节点材料卡回读实际牌号和密度。 [S45C 材料数据](https://www.makerz.co.jp/material_database/materials/s45c.html)
- 历史件改版要求沿用已核实的单一材料密度时，将 kg/m³ 数值写入 `PartSpec.material_density_kg_m3`，牌号继续写入 `material`。先通过 `cad_get_capabilities` 确认目标支持 `build_part.material_density`。保存重开核对材料与密度，按本版实体体积计算质量，再核对最终 PDF 重量栏。同一牌号可在不同零件上各自指定密度。有多个材料的模型按实体或零件逐项核对。
- 从历史图复用局部工艺时，分别核对原图引线、实际模型视图与同版印字。仅适用于某一面的镀层或加工要求用 `face_notes`，标题栏表面处理保留全件说明。新图重开后在 `cad_verify_drawing.face_notes` 核对引线附着和面内点，再在 `technical_note_print_checks` 按图页和视图核对印刷字样。
- 复刻或修订有原图的零件时，从 `cad_find_similar` 的 `drawing_tolerance_references` 选同一图号、版次的记录填入 `tolerance_reference`。平台分别沿用有效的尺寸和形位公差。D026 提示原图缺失、混写或等级有歧义时，先审定等级，再在对应规格字段中明确填写。
- 沿用有采购对照的历史图时，将其原生图和实际引用的零件导入会话。审图包按来源路径和文件信息带入「历史采购图差异」，列出有差异的材料、表面处理和重量栏，并附对应采购 PDF。材料和工艺取值按已确认版次及变更单核定。
- 在「历史采购与变更记录」核对 ECN 原工作表、行号、图号与版本栏、动作和备注。历史总装的启用实例可核对当时的使用状态，压缩记录按保存的文件名提示。准备放行时结合当前总装和已确认变更单选择版次。
- SolidWorks 旧生产图可用 `cad_open_existing(native_readback=true)` 查看 `dangling_annotations`。已登记的工作图用 `cad_verify_drawing` 复核可见悬空标注，按返回的图页、视图、标注名和页坐标定位。`cad_prepare_review` 将可见但无法定位的悬空标注计入待审图纸，按对应视图检查 PDF 与实际引用。
