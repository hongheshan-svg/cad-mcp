# 机械制图验收工单

三种自制零件，另出一张夹具总装图。交付可修改的原生模型和关联工程图，以及 PDF、装配及空心轴 STEP 和明细表。所有尺寸以 mm 为单位。提交初始设计规格，验收程序随后发起改版。

## 零件

| 图号 | 名称 | 材料与处理 | 初始要求 |
| --- | --- | --- | --- |
| ACP-01 | 验收安装板 | AL6061-T6，阳极氧化 | 80 × 50 × 8 矩形板，XY 中心为原点，底面 Z=0。两只 Φ7 普通圆通孔位于 X=±25、Y=0，同属孔组 `Mount`。板厚用参数 `Thickness` 驱动。 |
| ACP-02 | 验收垫块 | AL6061-T6，阳极氧化 | 20 × 18 × 6 实心矩形垫块，XY 中心为原点，底面 Z=0。 |
| ACP-03 | 验收空心阶梯轴 | 45#，发黑 | 沿 +Z 从原点开始，三段长度依次为 20、38、24，外径依次为 Φ25、Φ36、Φ20。初段长度由 `SeatLength` 驱动。单一同轴 Φ10 H7 通孔贯穿全长。 |

## 装配与工程图

装配图号 ACP-00。安装板实例 `base` 固定在原点，垫块实例 `pad` 按同一坐标系装在安装板下方。垫块 Z 位移由参数 `Seat` 驱动，初值 −8。Siemens NX 和 Solid Edge 使用两个同图号垫块，X 分别为 0 和 22。SolidWorks、Creo 和 Inventor 使用 X=0 的一个垫块。垫块的 Y 位移及旋转均为零。

四张工程图采用第一角投影并填写设计者。安装板图需表达宽、高、板厚及孔中心位置，直径标注同时表达两孔和贯通。垫块图需表达外形尺寸。总装图含关联总体尺寸、明细表和序号引线。Solid Edge 总装图另需 Y=3 的 B-B 主视全剖。轴使用不折断的全长纵剖，图上表达轴段尺寸、总长、中心线及关联 Φ10 H7 孔径和极限偏差。

## 提交规格

提交一个 JSON 文件。顶层字段为 `plate`、`pad`、`assembly`、`shaft` 和 `drawings`。前四项分别填写平台的 PartSpec 或 AssemblySpec。`drawings` 内使用同样的四个角色键，每项为 DrawingSpec，通过 `model` 指向对应模型。模型和图纸可自行命名，使用不超过 31 个字母、数字、连字符或下划线的文件名，八个名称忽略大小写后各不相同。

在仓库根目录可以导出 JSON Schema，供规格编写端使用。

```powershell
uv run python -c "import json; from pathlib import Path; from cadmcp.acceptance_case import CommercialSubmission; Path('submission.schema.json').write_text(json.dumps(CommercialSubmission.model_json_schema(), ensure_ascii=False, indent=2), encoding='utf-8')"
```

首次改版将板厚改至 12，轴首段改至 22。装配用 `Seat=-4` 检查干涉，然后以 `Seat=-6` 的贴合状态发布 A 版。验收对原生副本做修改和回读，并核对 PDF。正式续版恢复 A 版规格及原生文件，SolidWorks 和 Creo 从接收的 A 版交付包恢复。将安装板右孔移到 (25, 5) mm 后发布 B 版。B 版图纸须保留左孔的关联位置标注，增加右孔的 Y 位置标注，并引用同包原生模型。SolidWorks 和 Creo 的安装板俯视或仰视 PDF 须清楚显示实际移动后的圆孔轮廓。 [Windows 验收](WINDOWS_TEST.md#完整工作流验收)

## 自动生成规格

`author_commercial.py` 可连接支持 JSON 对象输出的 Chat Completions 接口。以下命令使用已经启动的本地模型服务，`--model` 填该服务提供的模型名。鉴权时可用 `--api-key-env` 指定持有密钥的环境变量。

```powershell
uv run python scripts/author_commercial.py --cad solidworks --base-url http://127.0.0.1:18153/v1 --model qwen3-4b-local --json-schema --output author-evidence
```

模型接收目标 CAD、公开工单和工单涉及的 JSON Schema 字段。安装板厚度引用 `Thickness`，轴首段长度引用 `SeatLength`。装配生成约束按角色定义 `base` 和 `pad`，要求垫块用 `Seat` 作为 Z 偏移。双垫块工单要求一个沿 X 展开的阵列。模型从工单取得初始数值、阵列节距和剖切位置，并填写实际零件引用。接口支持 Schema 约束时可使用 `--json-schema`，默认使用 JSON 对象模式。程序独立校核实际几何、引用、参数驱动关系和总装出图规划。校核反馈用于后续尝试，`--attempts` 默认允许三次提交。证据目录保留原始回复和 `authoring.json`，记录模型、首次通过、返工次数、耗时和令牌用量（由接口提供时）。通过工单校核的原始回复写入 `submission.json`。 [Chat Completions 的结构化输出](https://developers.openai.com/api/docs/guides/structured-outputs?api-mode=chat)

将整个 `author-evidence` 目录交给 Windows 验收的 `--author-evidence` 参数。验收端核对工单提示、目标 CAD 和每次回复的 SHA-256，确认 `submission.json` 与获准的原始回复逐字节一致。随后从 CAD 注册表和工作区读回初始的八份规格。验收输出的 `authoring/` 保存生成证据，`submitted-builds/` 保存改版前的规格副本。`--submission` 可单独导入手工或外部编写的 JSON。 [Windows 验收](WINDOWS_TEST.md#完整工作流验收)
