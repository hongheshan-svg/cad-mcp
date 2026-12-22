# 安装位与紧固

- 和外购件对接的孔（气缸法兰、电机止口+螺钉孔、导轨安装孔、型材端面）一律用 `mount` 特征，不要手抄孔位：
  `{"feature": "mount", "name": "Motor", "item": "SRV-60-400W", "center": [x, y]}` 自动开孔并生成 `CS_Motor`，
  装配时外购件用库里登记的接口坐标系（结果里的 frame，如 CS_Flange）对齐到 `plate.CS_Motor`。A003（装错件/对齐错）必须修，A004 提示还没用 mount。
- 安装位先从确认的接口要求或原档冻结应验清单，注明版本、配置、实例和姿态。调用 `cad_check_mounting_coverage(assembly, required)`，按 `passed` 和逐孔结果判定，保存清单与原生哈希。禁止用待验规格自己的 `mounting_sites` 生成验收基线。缺清单时标为范围待核。
- 需要强制执行的装配清单由项目负责人在节点策略 `mounting_baselines` 登记。核查 `cad_validate` 的 `gates.mounting_coverage` 和审图包的 `pending_mounting_coverage`。若没有该项检查记录，先核实项目和适用范围，不能按通过计。
- 多支点和长槽复装时，先复核各实例的坐标变换和三段孔壁，再查静态干涉。对平行长槽调用 `cad_calc(kind="slot_travel", params={"slots": [...]})` 求共同位移，按实际移动件确定正负方向。另核承载、夹紧和工具空间。
- 轨条、滑块与支座的螺钉分开核对。用 `cad_calc(kind="blind_screw")` 比较头下长、肩至攻牙件入口距离、螺纹深及底孔直段。退让槽导致的短孔壁不能直接代替夹持厚度。伸入量不能当有效旋合。历史型号与现货有差异时保留待确认项。
- 发生轴向冲突时，先取得独立的最小伸入要求，再填 `min_projection_mm` 及所需的 `min_thread_margin_mm`。在偏差不变时，`length_window` 固定夹持厚度只改头下长，`grip_window` 固定螺钉只改夹持厚度。两者不能同时套用。检查 `min_inclusive` 和 `max_inclusive`，底钻直段末端不可取。两者均无解时复核加工深度和公差。先排除不合格方案，再在满足要求的现货中比较成本、加工与装配。更改垫片还须核对支承面、头部突出和工具空间。最终规格按实际公差重新正算，不得用试算区间解除原冲突。
- 相邻件相互挡住紧固工具时，按[分组预装与直线装入](station-plan.md#分组预装与直线装入)试排独立预装组，用 `cad_plan_assembly_order` 检查每步已装的阻挡件及装入行程。实测工具、接触面和维护姿态单独核验。
- 螺纹底孔对接沉孔板或普通通孔板时，从独立接口基准填写装配的 `mounting_sites`。确认无沉孔才填 `hole_type="plain"` 和通孔全长。SolidWorks 建装配后检查 `rules.passed` 和 `measured.mounting`，A008 错孔须先修正，再重建和复验。缺基准时列为待核，不得用零干涉推断孔位正确。离线复查用 [check_stepped_joint.py](../scripts/check_stepped_joint.py)。
SolidWorks 装配中要求贴底的圆柱件，按独立接口基准声明 `insert_sites`，在 `measured.insert` 核对间隙及凸出量。A009 时先确认轴向、孔底和端面，重建后复测。贴底与零干涉须分别核验。
- 门框配拉手和合页时，按[安装面孔轴配对](assembly-interface-checks.md#安装面孔轴配对)逐扇核对。图上分清沉头朝向和安装面，未匹配的位置保留复核记录，禁止套用相似门框补孔。
