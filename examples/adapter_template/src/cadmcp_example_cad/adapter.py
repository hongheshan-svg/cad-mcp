"""CAD-MCP 适配器模板。

用法：复制 examples/adapter_template 整个目录 → 改包名、入口点名和类名 → 按下面的“第 N 步”逐项接上你的 CAD API。
每接通一项能力，就把 capabilities() 里对应项从 none 改成 partial/full；契约测试套件（tests/test_contract.py，
或命令行 `cadmcp adapter check example-cad --version 1.0`）会自动开始检查这一项。

原则（详见 docs/ADAPTER_SDK.md）：
- 适配器只做“翻译”：平台已经把 spec 解析成 ResolvedPart（几何全部求值、单位 mm/deg/kg）和 DrawingPlan（视图、尺寸、
  标注都已排好），适配器把它们翻译成原生 API 调用，不要在这里加工程规则；
- 只从 cadmcp.sdk 导入；
- 不支持的就抛 CadError(CAPABILITY_UNSUPPORTED)，并在 capabilities() 里写 none——不要静默跳过或返回假结果。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from cadmcp.sdk import CAPABILITIES, CAPABILITY_UNSUPPORTED, BuildResult, CadAdapter, CadError


class ExampleCadAdapter(CadAdapter):
    def __init__(self, version: str, **options: Any):
        # 第 1 步：连接 CAD（COM / SDK / 子进程），检查版本与授权；连不上抛 CadError(TARGET_UNAVAILABLE, ..., hint=...)
        self.cad, self.version = "example-cad", version
        self.ext = {"part": ".expt", "assembly": ".exas", "drawing": ".exdr"}
        self.options = options

    def info(self) -> dict[str, Any]:
        return {"cad": self.cad, "version": self.version, "adapter": "example-cad"}

    def capabilities(self) -> dict[str, str]:
        caps = {c: "none" for c in CAPABILITIES}
        # 接通一项改一项，例如：caps["build_part.extrude"] = "partial"
        return caps

    def file_version(self, path: Path) -> tuple[str, str | None] | None:
        # 第 2 步：从文件头读出 (cad, 版本)；不是本 CAD 的文件返回 None（平台据此做降版/升版保护）
        return None

    # 第 3 步：零件。resolved.base / resolved.features 是求值后的几何（mm），resolved.bbox / mass_kg 是平台估算值；
    # 返回 BuildResult(文件, {"status": "ok"|"warnings"|"errors", "errors": [...], "warnings": [...]}, 实测 {mass_kg, bbox_mm})
    def build_part(self, spec, resolved, out_dir: Path) -> BuildResult:
        raise CadError(CAPABILITY_UNSUPPORTED, f"{self.cad}: build_part 尚未实现")

    # 第 4 步：装配。组件按命名坐标系 CS_* 定位，resolved.instances[i].transform 是 4x4 变换（mm）
    def build_assembly(self, spec, resolved, out_dir: Path, component_files: dict[str, Path]) -> BuildResult:
        raise CadError(CAPABILITY_UNSUPPORTED, f"{self.cad}: build_assembly 尚未实现")

    # 第 5 步：工程图。plan 里视图、比例、尺寸、公差、粗糙度、技术要求、标题栏都已规划好，照着放
    def build_drawing(self, plan, model_file: Path, out_dir: Path, model) -> BuildResult:
        raise CadError(CAPABILITY_UNSUPPORTED, f"{self.cad}: build_drawing 尚未实现")

    def open(self, path: Path, readonly: bool) -> dict[str, Any]:
        raise CadError(CAPABILITY_UNSUPPORTED, f"{self.cad}: open 尚未实现")

    def regenerate(self, path: Path) -> dict[str, Any]:
        raise CadError(CAPABILITY_UNSUPPORTED, f"{self.cad}: regenerate 尚未实现")

    # 第 6 步：导出 step / pdf / dxf；返回实际写出的文件
    def export(self, path: Path, fmt: str, out: Path) -> Path:
        raise CadError(CAPABILITY_UNSUPPORTED, f"{self.cad}: 导出 {fmt} 尚未实现")

    # 第 7 步（可选）：读现有文件，返回统一文档模型 cadmcp.sdk.DocumentInfo 的结构
    # （kind、features、dimensions、variables、equations、properties、material、mass_kg、bbox_mm、components）；
    # 实现后把 set_parameters_existing / open_existing 声明出来，并实现 apply_edits，平台的 cad_doc_read/cad_doc_set 即可用。
