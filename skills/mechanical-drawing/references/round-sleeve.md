# 直套筒与平垫片

适用于两平端、同轴、等截面、全长通孔的单件。台阶、螺纹、焊接组合、斜切、倒角或其他缺口另行建模。局部截面一致不足以认定整件轮廓，毛坯形态和加工路线也不能由成品倒推。

## 输入和复核

在授权目录准备 SleeveRequest JSON，保留来源。以下是模拟新设计，数值不作推荐。长度和直径均用 mm，间隙按直径差，半宽按单边偏差绝对值。

```json
{
  "name": "Spacer", "number": "DEMO-01", "title": "试验隔圈",
  "mode": "design", "material": "S45C", "material_basis": "仅为演示指定的材料",
  "fit": {
    "basis": "模拟轴和座孔的极限尺寸",
    "shaft": {"low": 17.01, "high": 17.03},
    "housing": {"low": 32.06, "high": 32.08},
    "bore_clearance": {"low": 0.05, "high": 0.13},
    "seat_clearance": {"low": 0.04, "high": 0.10},
    "bore_pm": 0.01, "outside_pm": 0.01,
    "length_mm": 4, "length_pm": 0.05,
    "min_wall": 7.2, "axis_offset_max": 0.03, "nominal_grid_mm": 0.01
  }
}
```

- `design` 从配合反算，不提供旧件。先对轴、座孔和零件公差取最坏组合，反算名义直径，按步距向窗口内取整。保留最小壁厚后尽量增加两处配合的共同余量。上例得到外径 32、内径 17.11，最薄处为 (31.99 − 17.12) / 2 − 0.03 = 7.405。
- `reproduce` 和 `redesign` 另填 `source.step.file` 绝对路径、`source.step.sha256` 和从零开始的 `source.solid_index`。核对完整实体与独立构造体的双向差异。重建标准化到局部 Z 轴正向，起点为原点，不还原装配位姿。复刻缺 fit 时只核名义几何，有 fit 时冲突阻止试建。改型必须提供 fit，保留原件冲突，单独计算新尺寸。
- 调用 `cad_plan_round_sleeve(file, sha256)`，传 JSON 的绝对路径及内容摘要。默认返回尺寸、问题和计划摘要。有争议再单独取 `section="evidence"` 查极限值和选型，或 `section="steps"` 查两份规格。无需把 STEP 或完整操作记录传入对话。
- 试建前确认目标及变更，用 `cad_build_round_sleeve(file, sha256, plan_sha256, change_id)` 预检。实建须显式提供 pid 和 dry_run=false，使用已连接、空闲、已解锁的单一 SW 2024 实例。rehearse=true 在实建验证后恢复检查点。检查内存、工作区、保存件几何、图纸尺寸关联、PDF 和设计栏。失败查看回滚结果，勿覆盖旧件。提供预览时明确区分离线示意和实机图纸。

## 可选的批量选材比较

有 fit 时可加 batch，给出 quantity、统一风险口径 basis 和计价口径 cost_basis。routes 逐个提供 code、basis、material、form（bar 或 tube）、outside_min、inside_max、outside_offset_max、bore_offset_max、outside_cleanup_radial、bore_cleanup_radial、usable_length、facing_each_end、kerf。偏移分别相对对应的成品轴线，清根余量按径向。实棒的原孔、孔偏移和孔清根均填零。按长度上限、两端余量、每件一刀保守估算，整根计价，余料不抵扣。

按最小货币单位填写整根 bar_minor、整批 setup_minor、单件 processing_each_minor、installation_each_minor、service_each_minor。按[选型原则](design-priorities.md)记录 checks 的 function、interface、manufacturable、installable、safety，各给出 status 和 evidence。residual_risk、manufacturing_difficulty、installation_difficulty 分别提供 value 和 evidence。缺证据保留待核，先安全，再成本、制造和安装。毛坯比较独立于名义几何试建。试算半宽仅作图面说明，未验证载荷、形位、温升、涂层、磨损、供应商与工艺能力，禁止据此采购或投产。
