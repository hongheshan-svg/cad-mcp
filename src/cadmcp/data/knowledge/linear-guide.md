---
id: card/linear-guide
title: 直线导向与导轨复核
summary: 直线滑移要核行程端余量、干涉、支承范围和偏载力矩；换轨按同一行程比较，不削改导轨消除重叠。
applies_when: ["motion == 'linear'"]
stages: [concept, detail]
functions: [guide, support]
tags: [导轨, 滑块, 行程, 偏载]
related: [card/support-spacer, card/interference-access, module/pneumatic-push]
source: "skills/mechanical-drawing/references/station-plan.md#单导轨驱动线与压紧增量; skills/mechanical-drawing/references/motion.md#等高滑移与支承交接; skills/mechanical-drawing/references/mounting.md#安装位与紧固"
---
## 什么时候用
滑台、托盘、座板沿直线导轨或支承面平移时。

## 怎么做
1. 按装配记录核对滑块位姿和轨向，给出两端位置；单端余量要计入止挡和位置误差。
2. 先看两端余量和行程采样干涉；两端通过不代表中间无凸台，需核连续段。
3. 偏载：把重力、加速度和外力转到随动系，求驱动力，再求传给导轨的力矩；驱动线位置会影响力矩，绕行程轴的力矩无法靠移动驱动线消除。
4. 水平支承滑移时，核合重心投影是否全程落在接触凸包内，查接触切换点和最早失效位置。
5. 换轨时用同一行程比较组合高度、轨长、孔列和端距。
6. 轨条、滑块和支座的螺钉分开核对；导轨安装孔用 mount 特征，不手抄孔位。

## 容易错在哪
- 缺质量或重心时用目录质量配包围盒中心代替。
- 为消除重叠而削改导轨、忽略重叠；简化滚道和密封件可能造成假重叠，须向供应商或实物确认。
- 几何有间隙就认为通过：可能省略了滚动体。

## 怎样验证
复开原生装配回读结构和精确干涉；额定载荷、寿命、刚度和挠度另按样本和工况核对。
