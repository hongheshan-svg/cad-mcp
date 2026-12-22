---
id: card/locating-pin
title: 定位销与销孔
summary: 销孔按定位、滑动或压入要求给配合；圆销配对要防反装，浮动量按极限尺寸算，不凭名义值。
stages: [concept, detail]
functions: [locate]
tags: [定位销, 销孔, 配合, 防反]
related: [card/datum-keepout, card/tolerance-fit, card/screw-counterbore]
rules: [G004]
source: "skills/mechanical-drawing/references/precision.md#双圆销定位; skills/mechanical-drawing/references/precision.md#侧靠定位销; skills/mechanical-drawing/references/holes.md#机加工孔与孔表"
---
## 什么时候用
两件需要定位后紧固、复装要求回到原位，或盲孔疑似用于侧靠时。

## 怎么做
1. 销孔用普通孔，按实际定位、滑动或压入要求选配合，有依据才填公差带。
2. 双圆销定位：逐个核对候选装配方向，用不对称特征、装配约束或现场基准排除反装。
3. 同一销径要求底板过盈、活动板间隙时，销径须大于底孔上限且小于活动孔下限；区间为空先复核销型和固持方式，不套旧图改孔。
4. 固定销上浮动找正时，每孔最坏径向余量 = (活动孔最小直径 − 销最大直径 − 两项中心距误差界之和) / 2，零余量也要复核。
5. 一圆孔配一短槽时确认防反装基准和槽向。
6. 销孔建议加孔口倒角便于压入。

## 容易错在哪
- 盲孔正对空处就自动在邻件补孔或猜销长。
- 孔销同径当作有间隙。
- 仅装入定位销就认定密封；孔道可能用于排气或拆销。
- 投影长度当有效承载长度。

## 怎样验证
另查螺钉通孔余量、孔轴倾斜、有效深度、表面处理后极限、固持能力和拆装路径；对装配按独立接口基准回读孔轴。
