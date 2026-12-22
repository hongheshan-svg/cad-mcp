---
id: card/hole-callout
title: 孔标注与孔表
summary: 孔按类型和规格建模后自动查标准标注，复核起面、孔数、深度、偏差与引线指向的圆边。
stages: [detail, review]
tags: [孔标注, 孔表, 螺纹孔, 沉孔, 引线]
related: [card/screw-counterbore, card/plate-design, card/drawing-review]
rules: [R004, R005, R009, R010, D029]
source: "skills/mechanical-drawing/references/holes.md#机加工孔与孔表; skills/mechanical-drawing/references/holes.md#孔表投影视图与建模起面; skills/mechanical-drawing/references/holes.md#沉孔和盲孔复核; skills/mechanical-drawing/references/counterbore-joint.md#反面有槽的沉孔"
---
## 什么时候用
标注螺纹孔、沉孔、销孔、长圆孔、盲孔和孔组时。

## 怎么做
1. 螺纹孔写深度和螺纹深度，铝件螺纹深不小于 1.5 倍公称直径；盲孔按原模型给钻尖角，深度写圆柱段。
2. 公差带代号与数值偏差二选一。
3. 阵列孔用节距尺寸或孔表；保留孔组真实起面，翻面读孔表仅限直通等径通孔。
4. 加工面不同（背面、反面）要在标注里写清。
5. 引线指到唯一圆边，避开同径邻孔和同轴隐藏边；出口落在槽底时按槽底面选圆边。
6. 孔位固定后标注放不下，先调引线和视图间距，不改孔位。

## 容易错在哪
- 漏印"背面"、± 变单边偏差、上下偏差颠倒。
- 由底孔直径猜螺纹规格。
- 钻尖深度当有效螺纹长。
- 孔注文字正确但引线指错孔。

## 怎样验证
按孔组对照规格、重开后的原生引线文字、实际显示文字和同位置 PDF：孔数、直径、深度、偏差、加工面全部一致；对不上时保留待核。
