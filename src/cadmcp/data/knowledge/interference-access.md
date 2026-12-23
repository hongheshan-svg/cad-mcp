---
id: card/interference-access
title: 干涉与装拆检查
summary: 分别查静态干涉、运动全程和工具装拆通道；静态零干涉或离散姿态通过都不代表能装能动。
stages: [detail, build, review]
tags: [干涉, 装拆, 工具空间, 扫掠]
related: [card/screw-counterbore, card/assembly-bom, card/linear-guide]
rules: [A008, A009, A012, R017]
source: "skills/mechanical-drawing/references/assembly-interface-checks.md#核对行程和工件表面; skills/mechanical-drawing/references/socket-access.md#核定输入; skills/mechanical-drawing/references/socket-access.md#解读结果; skills/mechanical-drawing/references/socket-access.md#螺钉随工具直抽和横移; skills/mechanical-drawing/references/station-plan.md#分组预装与直线装入; skills/mechanical-drawing/references/assembly.md#装配定位与检查"
---
## 什么时候用
装配建好后，或有运动、紧固和维护要求时。

## 怎么做
1. 查静态干涉；包围盒法会误报，结合实体判断。螺纹啮合等预期重叠单列，不删记录。
2. 运动件按实际位置取两端和中途姿态，或连续扫掠；核对转角。
3. 按紧固顺序查工具能否插入、转动、退出，螺钉能否带着工具抽出；分预装和装完两阶段。
4. 原位够不到时先复核拆出子组路线和复装条件，不自动给承载件开孔。区分原位拧动、原位取出、移开子组后取出；只有允许拆开检修时才试拆组。
5. 拆出路线用 `cad_run('method/service-path')`：包络按装配坐标给，移动组按实际联动分组，逐段单轴移动，另给工具作业圆柱（半径含偏心和净距，长度含退出行程）。它只核给定路线，不搜索路线，也不代替解除连接、支承和吊装审核。
6. 换移动组（分阶段拆）时用上段终位重建场景；组内和固定件间的干涉另查。
7. 安装位按独立接口基准核对孔轴，不由零干涉推断孔位正确。

## 容易错在哪
- 把求交失败、无结果当作无干涉。
- 离散姿态通过代替全程验证；包围盒相交直接判实体相撞。
- 接触或相切当作有装入余量；缩小零件包络换取通过；连接关系和支承不明就放行。
- 为消除警告倒推终点贴合或放宽阈值。

## 怎样验证
记录姿态、构型和版本；关键位置回到原生装配复测；公差、变形、手部空间和实际工具另行实物确认。
