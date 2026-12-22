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

## 容易错在哪
- 直接取最近的现货长度。
- 把低价方案的报价与高精度方案的公差拼在一起。
- 用文件名后缀解释长度；STEP 名义尺寸当采购公差。
- 支承面积当作承载能力证明。

## 怎样验证
复开实测高度、对角差和孔口；承载、压紧变形、端面形位、材料和处理另行验收。
