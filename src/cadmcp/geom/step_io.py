"""读 STEP（XDE：保留装配结构、名称、实例位姿）。单位统一为 mm。

位姿用 3×4 行优先矩阵（12 个数）：每行前 3 个为旋转，第 4 个为平移 (mm)。
位姿都相对父装配；实例在总装里的位姿 = compose(父位姿, 子位姿)，从根一路乘到叶子。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..errors import DOC_NOT_FOUND, SPEC_INVALID, CadError
from . import require

IDENTITY: tuple[float, ...] = (1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0)


@dataclass
class StepNode:
    """装配树节点 = 一个实例。叶子（零件）带 shape；装配带 children。

    name 是实例名（根节点没有实例，等于定义名）；part 是零件 / 子装配的定义名（STEP 的 PRODUCT 名），空 = 同 name。
    同一零件的多个实例：每个实例一个 StepNode（各自的 name、location），共用同一个 shape 对象；
    同一子装配的多个实例：共用同一个 children 列表对象。
    """

    name: str
    shape: Any = None  # OCP TopoDS_Shape（叶子零件）
    location: tuple[float, ...] = IDENTITY  # 相对父装配的位姿
    children: list[StepNode] = field(default_factory=list)
    part: str = ""  # 定义名（PRODUCT 名）
    ref: str = ""  # read_step 填：定义标识，同一次读入内相同 = 同一零件 / 子装配的多个实例

    @property
    def is_assembly(self) -> bool:
        return bool(self.children)


@dataclass
class StepModel:
    roots: list[StepNode]
    shape: Any  # 合并后的整体形体（装配位姿已作用）


def compose(parent: tuple[float, ...], child: tuple[float, ...]) -> tuple[float, ...]:
    """两级位姿相乘：先作用 child（相对父装配），再作用 parent。"""
    out = []
    for r in range(3):
        row = parent[4 * r:4 * r + 3]
        out += [sum(row[k] * child[4 * k + c] for k in range(3)) for c in range(3)]
        out.append(sum(row[k] * child[4 * k + 3] for k in range(3)) + parent[4 * r + 3])
    return tuple(out)


def _name_of(label: Any) -> str:
    from OCP.TDataStd import TDataStd_Name

    attr = TDataStd_Name()
    if label.FindAttribute(TDataStd_Name.GetID_s(), attr):
        return attr.Get().ToExtString()
    return ""


def _entry(label: Any) -> str:
    from OCP.TCollection import TCollection_AsciiString
    from OCP.TDF import TDF_Tool

    out = TCollection_AsciiString()
    TDF_Tool.Entry_s(label, out)
    return out.ToCString()


def _loc_to_tuple(loc: Any) -> tuple[float, ...]:
    t = loc.Transformation()
    return tuple(t.Value(r, c) for r in (1, 2, 3) for c in (1, 2, 3, 4))


def _new_doc() -> Any:
    from OCP.TCollection import TCollection_ExtendedString
    from OCP.TDocStd import TDocStd_Document
    from OCP.XCAFApp import XCAFApp_Application

    app = XCAFApp_Application.GetApplication_s()
    doc = TDocStd_Document(TCollection_ExtendedString("XmlXCAF"))
    app.InitDocument(doc)
    return doc


def read_step(path: str | Path) -> StepModel:
    """读 STEP：装配树（名称、实例位姿）+ 合并形体。读不出形体时抛 CadError。"""
    require()
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPCAFControl import STEPCAFControl_Reader
    from OCP.TDF import TDF_Label
    from OCP.XCAFDoc import XCAFDoc_DocumentTool, XCAFDoc_ShapeTool
    from OCP.collections import Sequence_TDF_Label

    p = Path(path)
    if not p.is_file():
        raise CadError(DOC_NOT_FOUND, f"STEP 文件不存在：{p}")
    doc = _new_doc()
    rd = STEPCAFControl_Reader()
    rd.SetNameMode(True)
    rd.SetColorMode(False)
    if rd.ReadFile(str(p)) != IFSelect_RetDone:
        raise CadError(SPEC_INVALID, f"无法解析 STEP：{p.name}")
    if not rd.Transfer(doc):
        raise CadError(SPEC_INVALID, f"STEP 转换失败：{p.name}")
    st = XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())

    defs: dict[str, tuple[Any, list[StepNode]]] = {}  # 定义标签 → (形体, 子节点)：同一定义的实例共用

    def referred(label: Any) -> Any:
        if not XCAFDoc_ShapeTool.IsReference_s(label):
            return label
        ref = TDF_Label()
        XCAFDoc_ShapeTool.GetReferredShape_s(label, ref)
        return ref

    def node(ref: Any, inst_name: str, loc: tuple[float, ...]) -> StepNode:
        key = _entry(ref)
        if key not in defs:
            comps = Sequence_TDF_Label()
            if XCAFDoc_ShapeTool.IsAssembly_s(ref):
                XCAFDoc_ShapeTool.GetComponents_s(ref, comps)
            pairs = [(c, referred(c)) for c in (comps.Value(i) for i in range(1, comps.Length() + 1))]
            # 产品结构里的组件（NAUO）读入后都有实例名；还留着 XDE 自动名 “=>[标签号]” 的不是装配关系，
            # 而是一个零件的多个表示（Creo / Pro-E 导出的实体 + 基准曲线、曲面）。全是这种就按一个零件处理。
            auto = [_name_of(c) == f"=>[{_entry(r)}]" for c, r in pairs]
            if pairs and not all(auto):
                kids = [node(r, "" if a else _name_of(c), _loc_to_tuple(XCAFDoc_ShapeTool.GetLocation_s(c)))
                        for (c, r), a in zip(pairs, auto)]
                defs[key] = (None, kids)
            else:
                defs[key] = (XCAFDoc_ShapeTool.GetShape_s(ref), [])
        shape, kids = defs[key]
        part = _name_of(ref)
        return StepNode(inst_name or part, shape, loc, kids or [], part, key)  # 叶子各有各的空列表

    free = Sequence_TDF_Label()
    st.GetFreeShapes(free)
    roots = [node(referred(free.Value(i)), "", IDENTITY) for i in range(1, free.Length() + 1)]
    if not roots:
        raise CadError(SPEC_INVALID, f"STEP 中没有形体：{p.name}")
    shape = XCAFDoc_ShapeTool.GetOneShape_s(free)
    return StepModel(roots, shape)
