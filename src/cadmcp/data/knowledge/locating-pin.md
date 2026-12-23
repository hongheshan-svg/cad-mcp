---
id: card/locating-pin
title: 定位销与销孔
summary: 销孔按定位、滑动或压入要求给配合；圆销配对要防反装，浮动量按极限尺寸算，不凭名义值。
stages: [concept, detail]
functions: [locate]
tags: [定位销, 销孔, 配合, 防反]
related: [card/datum-keepout, card/tolerance-fit, card/screw-counterbore]
rules: [G004]
source: "skills/mechanical-drawing/references/precision.md#多支点与长槽; skills/mechanical-drawing/references/precision.md#销长与工装刻度; skills/mechanical-drawing/references/precision.md#厚度变化后的安装件; skills/mechanical-drawing/references/precision.md#双圆销定位; skills/mechanical-drawing/references/precision.md#侧靠定位销; skills/mechanical-drawing/references/holes.md#机加工孔与孔表; skills/mechanical-drawing/references/assembly-interface-checks.md#安装面孔轴配对"
---
## 什么时候用
两件需要定位后紧固、复装要求回到原位，安装孔位要反求朝向或防反装，或盲孔疑似用于侧靠时。

## 怎么做
1. 销孔用普通孔，按定位、滑动或压入要求选配合，有依据才填公差带。
2. 安装位先从确认的接口要求冻结应验清单（版本、实例、姿态），再用 `cad_check_mounting_coverage(assembly, required)` 核对；不用待验规格自己的 `mounting_sites` 当基线。缺清单标为范围待核。
3. 和外购件对接的孔用 `mount` 特征，不手抄孔位（A003 必须修，A004 提示没用）。底孔对沉孔板或通孔板时填装配的 `mounting_sites`，A008 错孔先修正；圆柱件要求贴底时声明 `insert_sites`（A009）。零干涉不能推断孔位正确或已贴底。
4. 由两侧孔位反求朝向：用 `cad_run('method/hole-pattern-pose')`（只在安装面内平移旋转、名义尺寸）。用原始坐标算，不先用装配姿态对齐再验证同一姿态。多解时只有独立基准或实测才能指定配对。
5. 防反装：保留实际占用的轴、去掉人为配对后再搜一次；有多个姿态时优先不对称配合或偏置定位，标记只是辅助。
6. 间隙浮动：多孔装入余量和复装偏移用 `cad_run('method/mount-play')`（两处以上圆孔，含孔心和轴心误差）。不按螺纹公称直径推断导向圆柱直径。
7. 一面两销用 `cad_run('method/two-pin-locating')`。同一销径要底板过盈、活动板间隙时，销径须大于底孔上限且小于活动孔下限，区间为空先改销型或固持方式。
8. 固定销上浮动找正时，单孔最坏径向余量 = (活动孔最小直径 − 销最大直径 − 两项中心距误差界之和) / 2，零余量也要复核。
9. 销孔建议加孔口倒角便于压入。

## 容易错在哪
- 盲孔正对空处就自动在邻件补孔或猜销长。
- 孔销同径当作有间隙；仅装入定位销就认定密封。
- 只比孔中心点，漏掉槽向；把槽总长当行程，或把圆孔公差移给短槽。
- 投影长度当有效承载长度。
- 静态试装零干涉就认定方向唯一。
- 按过盈、阶梯销或倾斜情况套用直销浮动公式。

## 怎样验证
多支点长槽、销长刻度和改板厚后的复核见 precision.md。
另查螺钉通孔余量、孔轴倾斜、有效深度、表面处理后极限、固持力和拆装路径；复开按独立接口基准回读孔轴；实测拆装重复偏移和错装。
