# 参数改版与配套验证

## 多实例换件试装

已有装配规格且需要将同一来源的直接引用全部替换时，用 `cad_plan_assembly_revision`。按原生回读、安装清单或独立 BOM 核实 `expected_instances`。填写规格实例 ID，线性阵列多件时按 `Pad#1`、`Pad#2` 展开。实例和来源分别核对，不能用总数代替。嵌套装配逐级复核，另查不同路径、不同构型和别名。局部换件要先拆分规格并核实范围。

- 指定 `original` 和 `replacement`，使用已登记的 part: 来源或工作区相对 file: 原生零件路径。给新装配名称、图号、标题及依据。工具保留定位关系、阵列和安装要求，重定向登记的参数引用。重新确认新件有对应的参数、单位和定位基准。旧装配属性按 `properties_to_review` 逐项复核后补入，禁止复制历史签批。
- 在独立目录核对原件与备选件的文件摘要和构型，使用返回的 assembly 调用 cad_build_assembly。复开核对逐实例引用、变换、干涉、载荷及图上明细。保存索引只能核实保存的文字。独立 STEP 复合体用于核实几何，不能据此签认 SW 装配引用。内存暂停时保留已保存文件和摘要，满足预算后再复核。

先区分两种交付要求。必须保留原生标注身份时使用 `preserve_native=true`，遇到 E010 查出具体视图、尺寸和附着对象。比如实心销改长时，即使总长的两端仍关联，直径标注的轮廓引用也可能发生变化。保留回滚和失败证据，不按显示数字放行。

允许从登记规格重建，且没有需保留的规格外修改时，可在隔离副本用 `cad_set_project_parameters` 预演后重建，启用 `verify_drawing_dimensions=true` 和 `verify_drawing_pdfs=true`。两版分别核对模型和工程图。新图的标注编号与旧图相同也不能证明沿用了原生引用。

- 单个模型改尺寸用 `cad_set_parameters`。多个模型需要协调改尺寸时用 `cad_set_project_parameters(dry_run=true)` 预检合并后的规格，然后一次提交，只重建受影响的模型和图纸。
- 有 `parameter_links` 时只改源参数，预演和执行都开启 `recalculate_bound=true`。逐项核对受影响清单、配合极限和计算书绑定。预演通过后仍需实测，不能凭 `planned` 或零干涉放行。发布前清点过期计算书。
- 要求批次中的 SolidWorks 或 Creo 装配无实体干涉时，提交时设 `require_clear_assemblies=true`。检查结果和原生文件校验和见 `assembly_verification`。
- 同批次需要交付校验后的 SolidWorks 或 Creo 工作 PDF 时，启用 `verify_drawing_pdfs=true`。按 `drawing_pdfs` 取得输出，按 `drawing_pdf_inspection` 核对视图和文件校验和。
- 改图前留存一份审图包。改后用 `cad_prepare_review(compare_to=改前返回的 evidence)`，把两版 PDF、尺寸与关联的变化、已读注释差异一起交审。SolidWorks 的材料、表面处理、重量、图号与版本等字段还要查看改前改后的显示和属性链接。即使显示相同，也复核报出的属性来源变化。链接到上次保存日期的栏位保留两版读数，审图时结合同版图和变更记录确认日期用途。
- 在改版对照的「改前读数」「改后读数」核对已回读的孔径、轴径和槽底厚度。即使标称尺寸不变，也检查上下偏差、公差形式及标注小数位。用对应图页的最终 PDF 核对实际印刷的标注。
