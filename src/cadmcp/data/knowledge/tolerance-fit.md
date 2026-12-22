---
id: card/tolerance-fit
title: 尺寸与配合公差标注
summary: 配合尺寸在图上写全极限偏差；尺寸链控制项与参考项分清；历史公差不直接套用。
stages: [detail]
tags: [公差, 配合, 尺寸链, 偏差, 形位公差]
related: [card/datum-keepout, card/hole-callout, card/locating-pin]
rules: [G001, G002, G003, G004, G005, G006, A005]
scope: company
source: "skills/mechanical-drawing/references/precision.md#配合、基准与表面要求; skills/mechanical-drawing/references/linear-chain.md#共线尺寸链; skills/mechanical-drawing/references/assembly.md#配合和装配剖视; src/cadmcp/detailing/precision.py"
---
## 什么时候用
给配合、定位、运动相关尺寸定公差和标注时。

## 怎么做
1. 配合尺寸图上必须写全极限偏差，不能只注公差带代号（车间按数值加工检验）。规格里写代号由平台查 GB/T 1800.2 展开，不要关闭偏差展开；超出查表范围（IT5–IT11、0–500 mm 等）时另给有依据的数值偏差。
2. 有配合、定位、运动的零件必须写精度要求，不能只靠"未注公差"。
3. IT6、IT7 配合轴段标 Ra0.8 或 1.6。
4. 尺寸链：区分控制项和参考项，全链最多一个参考项；参考尺寸不套一般公差。
5. 一般公差仅在确认采用 GB/T 1804 时按等级查表，不套到倒角、圆角、形位公差。
6. 装配图想显示配合，零件里孔和轴都要写公差带；与轴承配合只注零件一侧。装配图配合代号是否也要带偏差，按项目确认。

## 容易错在哪
- 原件公差声明当作新特征精度或设备能力依据。
- 从历史图和重复做法推定公差。
- 同轴同径只有一边写公差带（A005）。

## 怎样验证
复开查原生公称值、上下偏差和显示精度，再在 PDF 上确认偏差字样印在对应尺寸旁；闭合链的极值与检验方案一致。
