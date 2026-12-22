---
id: card/process-branches
title: 工序依赖与良品、NG 分支
summary: 工序先后按流程图箭头和原文确认，良品与 NG 分支分别建场景，不能按文件行序或串成一条线。
stages: [requirements, stations]
tags: [工序, 依赖, 分支, NG, 混流]
related: [card/requirements-intake, card/station-takt]
source: "skills/mechanical-drawing/references/station-plan.md#只读接入 SW 产品与 PPTX 流程; skills/mechanical-drawing/references/station-plan.md#从流程图试排工序并比对指定路径; skills/mechanical-drawing/references/station-plan.md#混流检测、结果锁存与末件排空"
---
## 什么时候用
从 PPT 流程图或工艺文字排工序、拆工位之前，特别是有检测分流、返修或换型时。

## 怎么做
1. 每一步写清来源位置和显式前置关系；核对形状编号、箭头方向和原文。
2. 良品和 NG 是互斥分支，各建一个场景，不能当成同一件产品的连续工序。
3. 大括号或分叉只给出候选路径，另查文字确认是互斥、并行还是仅为列举。
4. 产品翻转、平行工序、分支和换型分别记录。
5. 检测结果决定去向时，保持逐件身份和结果；分支工位开拍前结果必须已可读，并考虑空拍、复位、断电、重复或丢失信号、未判定件隔离。

## 容易错在哪
- 用 XML 顺序、图上工位编号或文件行序推断时序。
- 把指图引线当工序箭头，把标签重复次数当 BOM 数量。
- 没有候选路径就当作没有工序：图片、歧义或不支持的连接要人工复核。
- 把两条互斥路径的动作时间相加。
- 同拍卸入不同结果的两件时，新件覆盖旧件记录。

## 怎样验证
把各路径的原文位置和直接前置关系与指定路径逐项对照；次数相同也要查分组、起点、终点和判定条件。比对一致仍需工程师核实时序。
