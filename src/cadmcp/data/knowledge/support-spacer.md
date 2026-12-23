---
id: card/support-spacer
title: 支承与隔套
summary: 支点高度按最坏偏差分别校核，隔套长度从总高扣串联叠层反算，端面承托用实际相交面积判断。
stages: [concept, detail]
functions: [support]
tags: [支承, 隔套, 立柱, 尺寸链]
related: [module/four-post-support, card/screw-counterbore, card/linear-guide]
source: "skills/mechanical-drawing/references/sleeve.md#轴套、隔套与盘盖; skills/mechanical-drawing/references/historical-drawings.md#直通隔套; skills/mechanical-drawing/references/design-priorities.md#1. 安全第一"
---
## 什么时候用
用隔套、立柱或垫套把板件支承在指定高度时。

## 怎么做
1. 先分清是自制件、外购件还是外购组件内部实体，不把电机内部圆环拆成自制图。
2. 自制隔套从安装总高扣除串联叠层，按最坏偏差、偏心、间隙和端面支承面积筛选；有预压弹性件时另核工作态。
3. 多个并排支点分别校核高度，数量不会增加串联厚度。
4. 两端承托取实际接触区的交集，扣除孔、倒角和退让；两侧面积相等也可能完全错开。
5. 倒角按最大退让量保守扣减：薄壁件通用倒角可能使端面无平环。
6. 多点支承设备分开核落脚调平、移运、偏载和失去接触工况，反力不默认均分。

## 直套筒与平垫片
适用两平端、同轴、等截面、全长通孔的单件；台阶、螺纹、焊接组合、倒角件另行建模。用 `cad_plan_round_sleeve`（传源文件和摘要，默认只回摘要），试建用 `cad_build_round_sleeve`。
- 复刻、仿制时核完整实体与独立构造体的双向差异；缺配合要求只核名义几何。新设计按轴、座孔和零件公差最坏组合反算直径，保留最小壁厚。
- 最薄壁 = (外径下限 − 内径上限)/2 − 最大偏心。
- 毛坯比较按整根计价、余料不抵扣；风险先于成本。名义几何试建不验证形位、温升、磨损和工艺能力。
- 隔套选型也可用 `cad_run('method/spacer-select')`。

## 容易错在哪
- 直接取最近的现货长度。
- 把低价方案的报价与高精度方案的公差拼在一起。
- 用文件名后缀解释长度；STEP 名义尺寸当采购公差。
- 支承面积当作承载能力证明。

## 怎样验证
复开实测高度、对角差和孔口；承载、压紧变形、端面形位、材料和处理另行验收。
