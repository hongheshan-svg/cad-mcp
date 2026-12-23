---
id: card/pneumatic-cylinder
title: 气缸选型初筛
summary: 按实际工况分别核推向、拉向出力和行程，缺压力、面积等依据时暂停，不用默认值充当现场数据。
applies_when: ["actuator == 'pneumatic'"]
stages: [concept, detail]
functions: [push, pull]
tags: [气缸, 出力, 行程, 气动]
related: [module/pneumatic-push, card/four-priorities, card/station-takt]
source: "skills/mechanical-drawing/references/pneumatic.md#按工序分段核对气缸; skills/mechanical-drawing/references/pneumatic.md#工位气缸比选"
---
## 什么时候用
直线动作由气缸执行，需要确定或复核缸径与行程时。

## 怎么做
1. 同一型号不同工位分别核算，每个实例一种工况一次；总载荷不能按采购数量平分。
2. 明确两个方向的有效面积。只有确认是单活塞单杆双作用，才用 πD²/4 和 π(D²−d²)/4。
3. 供气取缸口最低表压，排气取最高背压。
4. 需求力包含峰值外载、重力分量、惯性、导向摩擦、传动和项目余量，避免同一损失计两次。
5. 推向可用力 = 供压×推向面积 − 背压×拉向面积 − 推向损失；拉向交换面积。可用值减需求值为负即不足。
6. 有效行程与需求行程按同一轴向、起止基准和实际止挡核对。
7. 节拍分段里响应、稳定、检测时间单独计入。
8. 按清单逐实例核对用 `cad_run('method/pneumatic-duties')`（入参为启用实例与型号、每实例工况），缺工况或出力不足返回暂停，不选型；缸径初算用 `method/calc-cylinder`。

## 容易错在哪
- 用默认压力、负载率或通用杆径当现场数据。
- 只核推力不核拉力。
- 用型号数字代替有效面积和实际行程；气动手指按气缸公式推夹持力。
- 同型号两缸按采购数量均分载荷；工具默认值当现场数据。

## 怎样验证
记录厂家样本版本页码和工况依据。初筛未覆盖失压、停机保持、侧向载荷、杆稳定、冲击、缓冲能量、流量和寿命，需另行复核；垂直轴缺防坠依据时待核。
