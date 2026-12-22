---
id: card/weldment
title: 焊接件与型材机架
summary: 焊接件按型钢杆件和焊接板表达，杆件端面贴合不穿入，敞口管端加封，安装基准面焊后加工。
applies_when: ["part_type == 'weldment'"]
stages: [detail]
functions: [support]
tags: [焊接件, 机架, 型钢, 下料]
related: [card/support-spacer, card/plate-design]
rules: [W001, W002, W003, W004, W005]
source: "skills/mechanical-drawing/references/frame.md#型材与孔位复核; skills/mechanical-drawing/references/frame.md#矩形管分壁开孔; skills/mechanical-drawing/references/frame.md#跨实体钻尖"
---
## 什么时候用
方管、角钢、槽钢机架、底座、支架。

## 怎么做
1. 底座类型用 weldment：members 写型钢截面和两端中心坐标（只沿 X/Y/Z），plates 写地脚板、安装板、封板，孔写在板上，安装基准板设 machined。
2. 杆件端面贴在别的件上，不穿入；焊缝、焊脚和切割清单由平台计算。
3. 敞口管端加封板或设封口。
4. 铝型材机架用机架生成工具，不逐根手写组件。
5. 管壁开孔按局部四个面分别登记，对侧同轴开口分别标注，不能由孔径推测螺纹或配合。
6. 方案比较先核载荷、孔边净距、焊缝与连接安全，再比材料和工时。

## 容易错在哪
- 相同外形当相同截面；型材长度总和当下料指令（未含锯缝、余量、损耗）。
- 端板单体匹配结果代替焊件核查：钻尖可能跨实体或被外圆角截断。
- 焊后孔位要求未区分焊前制孔与焊后加工。

## 怎样验证
W 系列规则处理完；核对型材切割清单、材质和接口；焊接变形、强度和实际螺纹另行验证。
