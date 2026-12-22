# 复核与发布

- 发布前用 `cad_verify_drawing` 重开 SolidWorks 或 Creo 工作图纸，核对纸幅、投影法和总体尺寸、轴段长度的原生关联。SolidWorks 正投影视图里的数值孔径偏差会同时核对圆边所属孔组、直径、孔数、上下偏差和显示精度。结果见 `hole_diameters` 或复核包的「原生孔径与极限偏差」。
- 发布含上述尺寸的登记图纸时，启用 `verify_drawing_dimensions=true`，在最终归档重新核对尺寸并保存证据。检查 PDF 中的极限偏差确实印在对应孔组旁。
- 用 `cad_prepare_review(background=true)` 生成当前会话的自动核对结果和人工复核资料。把 HTML、同目录 PDF 和 JSON 一起交付。登记图按出图规格核对；导入、改版和续用的 SolidWorks 或 Creo 原生图按当前保存的引用、可回读的标注和 PDF 分页核对。复核清单会标出悬空标注的位置、未核实的引用及纸幅。
- `cad_validate` 全部通过后 `cad_change_commit(revision)`；发布后的版本不可覆盖。
- 不满意随时 `cad_checkpoint` / `cad_change_rollback`。
- 发布：`cad_change_commit(revision, description, by)`。改版时 description 写清楚改了什么（如"立柱间距 160→180"），
  平台把版本号写进标题栏、把更改记录写进每张图纸，并在发布目录保存 revisions.json。
