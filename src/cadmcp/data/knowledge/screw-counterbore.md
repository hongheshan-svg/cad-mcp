---
id: card/screw-counterbore
title: 螺钉连接与沉孔
summary: 沉头螺钉按夹持厚度和完整牙段选长，核底部余量、头部下沉、工具通道和支承面，避免混长误装。
stages: [concept, detail]
functions: [fasten, clamp]
tags: [螺钉, 沉孔, 螺纹, 预紧, 防错]
related: [card/hole-callout, card/interference-access, card/support-spacer]
rules: [A003, A004, A008, R005, R010, R016, R017]
source: "skills/mechanical-drawing/references/counterbore-joint.md#受力前提与判据; skills/mechanical-drawing/references/counterbore-joint.md#输入依据; skills/mechanical-drawing/references/counterbore-joint.md#读数和回验; skills/mechanical-drawing/references/counterbore-joint.md#螺钉长度防错"
---
## 什么时候用
用内六角螺钉经沉孔或通孔压紧到螺纹孔时；偏载、预紧、防松和混长误装也看这里。受力前提与预紧判据见 counterbore-joint.md。

## 怎么做
1. 逐孔核对底孔、通孔、沉孔三段及螺纹直径、螺距、深度，不能由底孔直径推断螺纹。
2. 伸入量 = 头下长 − 夹持厚度。完整牙交集按内外牙两端扣除不完整牙、倒角、退刀后求得。盲孔分别记攻牙深度、直孔段末端和钻尖，钻尖不计牙长。
3. 盲孔选长用 `cad_run('method/screw-length')`。
4. 检查头部沉入量、头下圆角、支承环、薄壁、杆部净距和工具空间。
5. 受力：有偏心、倾覆或运动时用 `cad_run('method/bolt-group')` 分配到单钉，不按总载荷除钉数，电机扭矩和节拍不能直接当螺钉载荷。
6. 预紧与防松用 `cad_run('method/joint-preload')`；没有依据的许用值留空。
7. 与外购件对接的孔用 mount 特征。同杆径多种长度时做防错（分料、量规、装配顺序、标识）。

## 容易错在哪
- 把伸入量当有效旋合长度。
- 短了就直接换最接近的库存长度。
- 只靠干涉数量减少证明连接有效。
- 由清单同规格条目推定它用在这个孔位。
- 通孔过长螺钉只看名义值，极限组合伸出背面。

## 怎样验证
公差两个极限下重算完整牙和底部余量；复开装配回读安装孔（A008 须先修正），整套干涉用 `cad_audit_tap_overlaps` 逐条归因；混装风险做单处错装试验。结果仅供复核，不放行生产。
