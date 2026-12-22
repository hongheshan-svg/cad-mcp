"""学习现有 SolidWorks / Creo 项目（CAD 无关层）。

流程：scan（逐个文件出一条记录：原生文件用真 CAD 只读打开回读，PDF/DXF/STEP 离线解析）
→ draft（统计成“本公司习惯”草案 draft.yaml + 报告 report.md，每条 enabled: false）
→ approve（人工勾选后写入 conventions.yaml，才在平台生效）。
生效内容：工程图默认值（未注公差、标题栏固定字段）、设计惯例与技术要求（供 AI 查阅）、
学到的标准件/外购件（并入 cad_search_library）、相似件检索（cad_find_similar，不需审批）。"""
