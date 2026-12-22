---
id: card/gripping
title: 夹持与取放保持
summary: 定心与起吊分开核算；按偏载、力矩、摩擦下界和限力求夹持力区间，并单列失压失电保持。
stages: [concept, detail]
functions: [clamp, grip]
tags: [夹爪, 夹持力, 吸盘, 防坠, 偏载]
related: [card/pneumatic-cylinder, card/datum-keepout, card/interference-access]
source: "skills/mechanical-drawing/references/grip-drive.md#从工件与工艺取数; skills/mechanical-drawing/references/grip-drive.md#失压与失电后能保持多久; skills/mechanical-drawing/references/grip-drive.md#力与力矩的分配假设; skills/mechanical-drawing/references/design-transfer.md#双吸盘偏载与候选比较"
---
## 什么时候用
夹爪或吸盘抓取、搬运、保持工件时。

## 怎么做
1. 先按工艺原文确定抓取时的产品状态；上料散件和装配成品分开算。
2. 分别取工件和单指（或附件）质量与重心，重心偏移上界覆盖定心残差和制造装料偏差。
3. 加速度含计划工况，另核最不利制停。
4. 确认界面状态、摩擦下界、工况系数、薄壁许用单指力、指长和压力范围。夹紧力下界要防滑，上界不能超过许用力；两者无交集先改接触方案。
5. 失压、失电、阀切换、共因故障分别核保持力和持续时间，独立支承完成前必须保持。

## 容易错在哪
- 能对中就认为能悬持。
- 故障后保持力按正常气压线性外推。
- 按直径推算吸力，或把不同厂家、材质、真空度的额定值拼在一起。
- 装配总重代替搬运件质量。
- 抓取不稳只换大吸盘：应先区分漏气、接触面不足、偏心、姿态和节拍。

## 怎样验证
斜面、接触高度不同、形锁、转动冲击等超出简化模型时另建接触与载荷模型；实物复核贴合、保持时间、防坠和动态试验。
