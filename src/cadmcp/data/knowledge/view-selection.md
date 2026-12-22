---
id: card/view-selection
title: 视图与剖视选择
summary: 按加工检验需要选视图和剖视，内部孔腔用全剖或阶梯剖，细长件断开，打印件逐页核对。
stages: [detail, build]
tags: [视图, 剖视, 图幅, 图框, 粗糙度]
related: [card/hole-callout, card/tolerance-fit, card/drawing-review]
rules: [D010, D015]
scope: company
source: "skills/mechanical-drawing/references/drawing.md#剖视图; skills/mechanical-drawing/references/shaft.md#长度、倒角与断开视图; skills/mechanical-drawing/references/sheet-metal.md#建模与展开; src/cadmcp/detailing/views.py"
---
## 什么时候用
确定零件图视图、剖视、图幅和比例时。

## 怎么做
1. 按本项目要求定图幅、方向、投影法和图框，按加工与检验需要选视图。
2. 有沉孔、螺纹孔、盲孔、型腔、配合孔时主视图默认全剖或阶梯剖（最多三个剖切位置），核对剖切路径过关键孔轴线。
3. 内部结构只占一小段时用局部剖；对称件内外都要表达用半剖。
4. 轴类主视图轴线水平、键槽朝前配移出断面；细长轴自动断开，尺寸注实长。
5. 钣金加展开图。
6. "其余"表面粗糙度放在标题栏附近；放不下就缩视图或换大图幅，不挪到图纸左侧。
7. 图面过密时换大图幅或调整视图，保持功能尺寸和孔位不变。

## 容易错在哪
- 剖切线穿过孔口不等于看得见台阶：偏轴弦和穿过台肩的转折不能代替完整轴剖。
- 剖切面丢掉毛坯顶底边后仍在剖视上标外形。
- 所在面缺视图（D010）、内部结构未剖开（D015）。

## 怎样验证
复开原生图并查最终 PDF：剖切线位置、剖面线边界、台肩与两侧孔壁、标注是否压线。
