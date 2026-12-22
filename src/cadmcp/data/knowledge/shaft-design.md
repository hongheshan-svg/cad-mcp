---
id: card/shaft-design
title: 轴类零件设计
summary: 阶梯轴按段写直径长度与配合，键槽挡圈槽按标准取值，定位轴肩、退刀与越程要核对。
applies_when: ["part_type == 'shaft'"]
stages: [detail]
functions: [rotate, support]
tags: [轴, 销轴, 键槽, 轴肩, 越程槽]
related: [card/tolerance-fit, card/view-selection]
rules: [S001, S002, S003, S004, S006, S007, S008, S009, S010, S011]
source: "skills/mechanical-drawing/references/shaft.md#台阶与附加特征; skills/mechanical-drawing/references/shaft.md#轴肩与精度; skills/mechanical-drawing/references/shaft.md#结构审查; skills/mechanical-drawing/references/shaft.md#单段实心销; skills/mechanical-drawing/references/shaft.md#轴端螺纹配作"
---
## 什么时候用
阶梯轴、实心销、带键槽或螺纹的回转件。

## 怎么做
1. 按从左到右写每段长度和直径，配合段写公差带。
2. 键槽宽深按 GB/T 1095、长度按 GB/T 1096 系列；挡圈槽按 GB/T 894，非标挡圈时直接给槽宽槽深。
3. 外螺纹段直径等于公称直径，收尾配退刀槽。
4. 磨削配合面靠轴肩时加越程槽（GB/T 6403.5）。
5. 轴肩圆角不得超过台阶高；装滚动轴承处的圆角小于轴承内圈倒角。
6. 两轴承位作基准 A、B，其余配合段注跳动。
7. 改销长先确认轴向定位：中面对齐时两端均分伸出量，固定一端时增量全到另一端。

## 容易错在哪
- 孔销同径当作有间隙；用插入深度除螺距推断承载牙数。
- 轴承定位轴肩过低、横孔开在配合面、键槽段没配合公差、相邻段同径同公差未合并。
- 长度链全部标成封闭链：最不重要的一段应注成参考尺寸。

## 怎样验证
出图前处理 S 系列警告或说明理由；复开后按视图和两端附着核对总长与直径，直径和线性尺寸可能同值不能只按数字配对。
