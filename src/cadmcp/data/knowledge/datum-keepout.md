---
id: card/datum-keepout
title: 基准与禁入区
summary: 定位基准、夹紧区、作用点和禁入区都要有原模型位置与依据；公差引用的基准必须已定义。
stages: [requirements, concept, detail]
functions: [locate]
tags: [基准, 禁入区, 定位, 坐标系]
related: [card/locating-pin, card/tolerance-fit, card/gripping]
rules: [G001, G002, G005]
source: "skills/mechanical-drawing/references/station-plan.md#产品三维和工艺流程作为起点; skills/mechanical-drawing/references/design-transfer.md#从产品与工艺开始设计; skills/mechanical-drawing/references/precision.md#配合、基准与表面要求"
---
## 什么时候用
确定产品怎样定位、设备哪里不能碰、零件图标哪些基准时。

## 怎么做
1. 候选定位面、夹紧区、工艺作用点和禁入区分别给出原模型、实例路径、局部坐标与方向。
2. 按工艺动作逐项回答：产品从哪里来、由什么保持姿态、要改变什么、何时交给谁、异常如何退出。
3. 从功能推出约束：定位要查重复定位和欠约束。
4. 不可变化的基准、安装孔和空间先单独保存，后续用它们检验候选方案。
5. 零件图用 datums 定义基准字母和目标面；方向、位置、跳动公差必须带基准，形状公差不带。典型做法是安装底面作 A、侧面作 B；轴以两轴承位为 A、B。

## 容易错在哪
- 仅凭可见平面或孔形认定定位基准。
- 用孔到板边的名义距离代替功能上要求的中分面定位公差。
- 用待验规格自己反推验收基准；验收清单要独立留存。
- 基准字母重复、引用未定义基准、公差以自身为基准。

## 怎样验证
每个基准和禁入区能回到原模型位置和依据；出图规则 G001、G002、G005 无错误；复开后核对尺寸实际附着在所指的面或边上。
