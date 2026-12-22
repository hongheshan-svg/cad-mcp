---
id: card/change-impact
title: 设计变更影响分析
summary: 改动后沿引用向上查装配和配套图，核对尺寸关联、计算书和干涉变化，旧版保留不覆盖。
stages: [detail, build, review]
tags: [改版, 变更, 影响范围, 版本]
related: [card/drawing-review, card/assembly-bom, card/four-priorities]
rules: [E010, A010]
source: "skills/mechanical-drawing/references/revision.md#参数改版与配套验证; skills/mechanical-drawing/references/station-plan.md#防止改版时漏件; skills/mechanical-drawing/references/release.md#复核与发布; skills/mechanical-drawing/SKILL.md#按任务选用"
---
## 什么时候用
改参数、换件、改工艺要求或收到变更单时。

## 怎么做
1. 改动后重新判断影响范围；共用件要另查上级装配和配套图。
2. 单模型改尺寸直接改参数；多模型协调改动先预演合并规格，再一次提交。
3. 改版前留审图包，改后对比两版 PDF、尺寸、关联、材料和属性变化。
4. 行程、载荷、速度改变时重算受影响的计算书，复核型号和安装接口。
5. 用独立留存的要求作基线，逐实例确认增删、换型、外购分类和动作分配；获批后另存新基线。
6. 发布后版本不覆盖；改版说明写清改了什么。

## 容易错在哪
- 按显示数字相同认定原生关联沿用（E010）。
- 单件漏装不改变图纸数量而漏查。
- 按文件名选新版本，或用本次候选重写基线。
- 只改图不更新补图和技术要求。

## 怎样验证
复开模型和工程图，核对标称、偏差和附着对象；干涉按组件对比较新增、消失和体积变化；缺证据的状态不当作零干涉。
