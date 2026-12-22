---
id: card/plate-design
title: 板类零件设计
summary: 板件先定基准与安装接口，孔用类型加规格表达，复核孔边距、深孔、型腔内角、凸台起算面与改参影响。
applies_when: ["part_type == 'plate'"]
stages: [detail]
tags: [板件, 型腔, 长圆孔, 孔边距]
related: [card/hole-callout, card/tolerance-fit, card/screw-counterbore]
rules: [R002, R003, R006, R009, R011, R012, R014, R019]
source: "skills/mechanical-drawing/references/holes.md#机加工孔与孔表; skills/mechanical-drawing/references/edge-stock.md#孔边余壁试改; skills/mechanical-drawing/references/plate.md#平行直槽与插入件配合"
---
## 什么时候用
机加工板、座板、带型腔或槽的矩形件。

## 怎么做
1. 从配作件确定安装孔和基准；与外购件对接的孔用 mount 特征。
2. 孔按类型和公制规格写：螺纹孔、过孔、沉孔、销孔；阵列用 pattern，长圆孔用 slot。
3. 矩形型腔给内圆角，立铣刀加工不出直角内角。
4. 有凸台时区分各孔起算面；同一组孔分属不同表面要拆组。
5. 孔口遇横向开槽或斜面时，单独复核开口到切口起点的距离，按同一基准叠加偏差。
6. 改外形时保持独立安装接口位置不变，重查缺口、切口和镀层后的余量。

## 容易错在哪
- 孔破边、孔间壁太薄、孔骑在型腔侧壁或凸台边上。
- 型腔底面内的孔没写起算高度，深度从原表面算起导致落空。
- 深孔（孔深/钻径 > 10）不易钻。
- 把 R002 预筛值当承载能力证明。

## 怎样验证
处理全部规则错误、逐条评估警告；槽类配合另用最窄槽和最宽件校核居中与偏移；复开核对孔边距和体积。
