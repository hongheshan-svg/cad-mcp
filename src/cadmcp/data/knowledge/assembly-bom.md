---
id: card/assembly-bom
title: 装配图与明细表
summary: 总装图带外形接口尺寸、明细和序号；按实例、图号、构型核对，单机用量与采购量分开。
applies_when: ["drawing_type == 'assembly'"]
stages: [build, review]
tags: [装配图, 明细表, 序号, BOM]
related: [card/interference-access, card/drawing-review, card/change-impact]
rules: [A010, A011, D007, D011, D012, D028]
source: "skills/mechanical-drawing/references/bom.md#装配图复核; skills/mechanical-drawing/references/assembly.md#装配定位与检查; skills/mechanical-drawing/references/design-priorities.md#4. 易于安装; skills/mechanical-drawing/references/project-workflow.md#单实例项目出图"
---
## 什么时候用
出总装图、子装配图和明细表时。

## 怎么做
1. 组件用坐标系定位，紧固件可只进 BOM。
2. 总装图给出外形、接口、定位尺寸和装配步骤（`assembly_steps`，每个件都要安排到某一步），写整体验收要求（`acceptance`）、就地说明（`place_notes`）、备注（`bom_remarks`）和局部安装尺寸（`location_dims`）。
3. 序号由平台沿主视图排布并重排明细表序号，不手工指定。
4. 按图号、来源、名称、材料、实例和数量核对装配清单，再核原生视图和打印引线。
5. 单件用量、整机安装数、订单数量分列；相同装配的不同姿态只计一套。
6. 同号异件分别取证；外购件缺图号时保留原生名称和缺项。
7. 按本版交付要求补齐缺失的装配图。

## 容易错在哪
- 按同号直接汇总采购（同名气缸、滑轨、接头可能规格不同）。
- 顶层明细代替展开用量。
- 漏画或漏装一件时图纸总数不变而未发现。
- 序号圆越框、相互重叠、引线压字。

## 怎样验证
明细序号唯一、数量正整数且与实例一致（D011、D012）；逐项对配套零件图的图号和名称；复开后查 PDF 的表格内容、序号和图框。
