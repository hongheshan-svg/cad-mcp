---
id: card/rotary-drive
title: 回转驱动力矩复核
summary: 绕空间固定轴刚性同转的负载按实际随动件算惯量、重力矩和峰值力矩，未取得运动规律时不给峰值。
stages: [concept, detail]
functions: [rotate, index]
tags: [转台, 分度, 惯量, 力矩, 电机, 摆缸]
related: [card/pneumatic-cylinder, card/station-takt, module/rotary-table, module/rotary-gripper-arm]
source: "skills/mechanical-drawing/references/motion.md#回转布局与分度; skills/mechanical-drawing/references/motion.md#回转件减重"
---
## 什么时候用
转盘、摆臂、分度台等定轴负载的惯量与输出轴力矩复核。滑移、柔性传动、变轴、相对运动或基座加速另建模。

## 怎么做
1. 按装配树和传力路径独立列随动实例，一件装四次计四个；固定座、试装量规不计。工件、螺钉、夹具未齐时标出缺项。
2. 质量和重心用 `cad_measure_mass_frame` 回读，轴线和重力按实际安装方向给，不默认竖轴。
3. `cad_run('method/rotary-drive')`：部件给质量上界、垂直轴平面内质心、自身惯量和是否可缺席，另给传动惯量、倾角、转角、时间、运动规律、外力矩与摩擦上界、安全系数。输出惯量、重力矩、峰值与需求力矩、保持力矩和动能。
4. 外力矩不重复计重力和惯性；负功率表示回能，另核制动。
5. 输出轴结果不直接订电机：传动比随姿态变化、传动惯量效率、热负荷、制动和厂家许用载荷另核。

## 容易错在哪
- 用节拍、样本最高转速或电机功率补造加速度。
- 分割器停歇段按固定速比反推电机；凸轮轴转速用电机转速代替。
- 重复件只计一次，或两边清单同时漏件。
- 惯量差抵消后当作达标，重心位移当作动平衡合格。

## 怎样验证
对照原生装配树和 BOM 查漏件；断电保持、到位冲击、轴承倾覆力矩和强度方法未覆盖，须另核。
