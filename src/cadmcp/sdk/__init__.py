"""CAD-MCP 适配器 SDK（公开接口，随标准接口 v1 语义化版本管理；真机验证前整体是实验性，见 docs/INTERFACE.md“稳定性”）。

第三方/国产 CAD 接入只需：
1. 继承 `CadAdapter`，实现必需方法（REQUIRED_METHODS），按需覆盖可选方法；不支持的能力抛
   `CadError(CAPABILITY_UNSUPPORTED, ...)`，并在 `capabilities()` 里如实声明 full / partial / none；
2. `inspect()` 返回符合 `DocumentInfo` 的结构（统一文档模型）；
3. 在自己包的 pyproject.toml 里登记入口点（组名 ENTRY_POINT_GROUP），节点配置写 `adapter: <入口名>`
   （或直接写 `adapter: 包.模块:类名`）；
4. 用契约测试套件自检：`check_adapter(工厂, 工作目录).ok`，或命令行 `cadmcp adapter check <入口名或 包.模块:类名>`。

只从本模块导入；未在 __all__ 中列出的平台内部模块随时可能变动。登记为稳定后 v1 内本模块只加不删，
也不会给 CadAdapter 新增必需方法（tests/test_interface.py 拦截）；实验性期间的调整会升次版本并记入 interface/v1/CHANGELOG.md。
模板见 examples/adapter_template/，说明见 docs/ADAPTER_SDK.md。"""
from __future__ import annotations

import inspect as _inspect
from typing import Any

from ..adapters.base import CAPABILITIES, BuildResult, CadAdapter
from ..detailing import DrawingPlan
from ..errors import (CAD_CRASHED, CAD_MISMATCH, CAD_TIMEOUT, CAPABILITY_UNSUPPORTED, DOC_NOT_FOUND, NATIVE_ERROR,
                      PARAM_NOT_FOUND, REF_NOT_FOUND, REGEN_FAILED, SPEC_INVALID, TARGET_UNAVAILABLE, CadError)
from ..ir import AssemblySpec, DrawingSpec, PartSpec
from ..ir.assembly_resolve import ResolvedAssembly
from ..ir.resolve import ResolvedPart
from ..primitives import Component, Dimension, DocumentInfo, Equation, Feature, Property, Variable, contract_violations
from .contract import ContractReport, check_adapter
from .plugins import ENTRY_POINT_GROUP, load_adapter

LEVELS = ("full", "partial", "none")

__all__ = [
    "CadAdapter", "BuildResult", "CAPABILITIES", "LEVELS",
    "PartSpec", "AssemblySpec", "DrawingSpec", "DrawingPlan", "ResolvedPart", "ResolvedAssembly",
    "DocumentInfo", "Feature", "Dimension", "Variable", "Equation", "Property", "Component", "contract_violations",
    "CadError", "CAPABILITY_UNSUPPORTED", "TARGET_UNAVAILABLE", "DOC_NOT_FOUND", "PARAM_NOT_FOUND", "REF_NOT_FOUND",
    "SPEC_INVALID", "REGEN_FAILED", "CAD_MISMATCH", "CAD_TIMEOUT", "CAD_CRASHED", "NATIVE_ERROR",
    "check_adapter", "ContractReport", "load_adapter", "ENTRY_POINT_GROUP",
    "REQUIRED_METHODS", "OPTIONAL_METHODS", "describe",
]

REQUIRED_METHODS = tuple(sorted(CadAdapter.__abstractmethods__))
OPTIONAL_METHODS = tuple(sorted(n for n, f in vars(CadAdapter).items()
                                if not n.startswith("_") and callable(f) and n not in CadAdapter.__abstractmethods__))


def describe() -> dict[str, Any]:
    """SDK 的机器可读描述（并入标准接口 interface.json 的 sdk 段）。"""
    def sig(name):
        return str(_inspect.signature(getattr(CadAdapter, name)))
    return {"module": "cadmcp.sdk", "entry_point_group": ENTRY_POINT_GROUP, "exports": sorted(__all__),
            "required_methods": {n: sig(n) for n in REQUIRED_METHODS},
            "optional_methods": {n: sig(n) for n in OPTIONAL_METHODS},
            "ext_kinds": ["part", "assembly", "drawing"],
            "unsupported": "不支持的能力抛 CadError(CAPABILITY_UNSUPPORTED)，capabilities() 声明为 none"}
